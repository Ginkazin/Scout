"""Ingestão de métricas: POST /agent/metrics autenticado pelo token do agente."""

from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

from app.core.agent_installation_security import generate_installation_code
from app.core.agent_security import generate_agent_token
from app.core.exceptions import UnauthorizedError
from app.core.security import DUMMY_PASSWORD_HASH, create_access_token
from app.models.agent import Agent, AgentStatus, AgentType
from app.models.customer import Customer
from app.models.metric import Metric
from app.models.server import Server
from app.models.user import User, UserRole
from app.repositories.agent_installation_repository import AgentInstallationRepository
from app.repositories.agent_repository import AgentRepository
from app.repositories.metric_repository import MetricRepository
from app.repositories.server_repository import ServerRepository
from app.schemas.metric_schema import MetricCreate
from app.services.agent_service import AgentService
from app.services.metric_service import MetricService


VALID_METRIC = {
    "cpu_usage": 12.5,
    "memory_usage": 48.0,
    "disk_usage": 71.25,
    "network_in_bytes": 1_234_567,
    "network_out_bytes": 7_654_321,
    "process_count": 142,
    "uptime_seconds": 86_400,
    "response_time_ms": 35,
}


@pytest_asyncio.fixture
async def agent_factory(db_session):
    """Cria usuário → cliente → servidor → agente e devolve o token em texto puro."""
    async def create(agent_type=AgentType.INFRASTRUCTURE, status=AgentStatus.ONLINE):
        user = User(name="Metric Teste", email=f"{uuid4().hex}@example.com",
                    password_hash=DUMMY_PASSWORD_HASH, role=UserRole.ADMIN)
        db_session.add(user)
        await db_session.flush()
        customer = Customer(user_id=user.id, name="Empresa Metric")
        db_session.add(customer)
        await db_session.flush()
        server = Server(os_family="LINUX", customer_id=customer.id, name="Servidor Metric")
        db_session.add(server)
        await db_session.flush()
        agent_id = uuid4()
        token, token_hash = generate_agent_token(agent_id)
        agent = Agent(id=agent_id, server_id=server.id, agent_type=agent_type,
                      token_hash=token_hash, status=status)
        db_session.add(agent)
        await db_session.flush()
        return SimpleAgent(user, server, agent, token)
    return create


class SimpleAgent:
    def __init__(self, user, server, agent, token):
        self.user, self.server, self.agent, self.token = user, server, agent, token


@pytest_asyncio.fixture
async def infra(agent_factory):
    return await agent_factory()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def send(client, token, payload=None):
    return await client.post("/agent/metrics", headers=bearer(token),
                             json=VALID_METRIC if payload is None else payload)


async def count_metrics(db_session, server_id=None):
    statement = select(func.count()).select_from(Metric)
    if server_id is not None:
        statement = statement.where(Metric.server_id == server_id)
    return await db_session.scalar(statement)


async def test_ingest_stores_metric_for_agent_server(client, db_session, infra):
    started = await db_session.scalar(select(func.now()))
    response = await send(client, infra.token)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["server_id"] == str(infra.server.id)
    for field, value in VALID_METRIC.items():
        assert body[field] == value
    assert "token" not in body and "agent_id" not in body

    stored = await db_session.get(Metric, body["id"])
    assert stored.server_id == infra.server.id
    assert stored.cpu_usage == 12.5 and stored.network_out_bytes == 7_654_321
    assert stored.created_at >= started
    assert await count_metrics(db_session) == 1


async def test_ingest_does_not_change_agent_status(client, db_session, agent_factory):
    # Status é responsabilidade do heartbeat; métrica não marca ONLINE nem last_seen_at.
    pending = await agent_factory(status=AgentStatus.PENDING)
    assert (await send(client, pending.token)).status_code == 201
    await db_session.refresh(pending.agent)
    assert pending.agent.status == AgentStatus.PENDING
    assert pending.agent.last_seen_at is None


@pytest.mark.parametrize("status", [AgentStatus.PENDING, AgentStatus.ONLINE, AgentStatus.OFFLINE])
async def test_ingest_accepts_authenticated_states(client, db_session, agent_factory, status):
    item = await agent_factory(status=status)
    assert (await send(client, item.token)).status_code == 201
    assert await count_metrics(db_session, item.server.id) == 1


async def test_response_time_is_optional(client, db_session, infra):
    payload = {k: v for k, v in VALID_METRIC.items() if k != "response_time_ms"}
    response = await send(client, infra.token, payload)
    assert response.status_code == 201, response.text
    assert response.json()["response_time_ms"] is None


@pytest.mark.parametrize("value", [0, 100, 0.0, 100.0])
async def test_percent_boundaries_are_accepted(client, infra, value):
    payload = {**VALID_METRIC, "cpu_usage": value, "memory_usage": value, "disk_usage": value}
    assert (await send(client, infra.token, payload)).status_code == 201


@pytest.mark.parametrize("change", [
    {"cpu_usage": 100.01}, {"cpu_usage": -0.01}, {"memory_usage": 101},
    {"disk_usage": -1}, {"network_in_bytes": -1}, {"network_out_bytes": -1},
    {"process_count": -1}, {"uptime_seconds": -1}, {"response_time_ms": -1},
    {"cpu_usage": "alto"}, {"cpu_usage": None}, {"process_count": 1.5},
    {"server_id": str(uuid4())}, {"agent_id": str(uuid4())},
    {"created_at": "2030-01-01T00:00:00Z"}, {"id": str(uuid4())},
], ids=[
    "cpu-above", "cpu-below", "memory-above", "disk-below", "net-in-negative",
    "net-out-negative", "process-negative", "uptime-negative", "response-negative",
    "cpu-string", "cpu-null", "process-float", "server-injection", "agent-injection",
    "timestamp-injection", "id-injection",
])
async def test_invalid_payload_is_rejected_without_storing(client, db_session, infra, change):
    response = await send(client, infra.token, {**VALID_METRIC, **change})
    assert response.status_code == 422, response.text
    assert await count_metrics(db_session) == 0


@pytest.mark.parametrize("missing", list(VALID_METRIC.keys() - {"response_time_ms"}))
async def test_required_fields(client, db_session, infra, missing):
    payload = {k: v for k, v in VALID_METRIC.items() if k != missing}
    assert (await send(client, infra.token, payload)).status_code == 422
    assert await count_metrics(db_session) == 0


@pytest.mark.parametrize("case", [
    "missing", "malformed", "wrong-secret", "unknown-id", "user-jwt", "installation-code",
])
async def test_invalid_credentials_are_rejected(client, db_session, infra, case):
    headers = bearer(infra.token)
    if case == "missing":
        headers = {}
    elif case == "malformed":
        headers = bearer("not-an-agent-token")
    elif case == "wrong-secret":
        headers = bearer(generate_agent_token(infra.agent.id)[0])
    elif case == "unknown-id":
        headers = bearer(generate_agent_token(uuid4())[0])
    elif case == "user-jwt":
        headers = bearer(create_access_token(infra.user.id))
    elif case == "installation-code":
        headers = bearer(generate_installation_code()[0])
    response = await client.post("/agent/metrics", headers=headers, json=VALID_METRIC)
    assert response.status_code == 401, response.text
    assert response.headers["www-authenticate"] == "Bearer"
    assert await count_metrics(db_session) == 0


async def test_disabled_agent_cannot_send(client, db_session, infra):
    infra.agent.status = AgentStatus.DISABLED
    await db_session.flush()
    assert (await send(client, infra.token)).status_code == 401
    assert await count_metrics(db_session) == 0


async def test_deleted_agent_token_stops_working(client, db_session, infra):
    await db_session.delete(infra.agent)
    await db_session.flush()
    assert (await send(client, infra.token)).status_code == 401
    assert await count_metrics(db_session) == 0


async def test_database_agent_is_rejected_until_db_metrics_exist(client, db_session, agent_factory):
    item = await agent_factory(agent_type=AgentType.DATABASE)
    response = await send(client, item.token)
    assert response.status_code == 409, response.text
    assert await count_metrics(db_session) == 0


async def test_each_agent_writes_only_to_its_own_server(client, db_session, agent_factory):
    first, second = await agent_factory(), await agent_factory()
    for _ in range(2):
        assert (await send(client, first.token)).status_code == 201
    assert (await send(client, second.token)).status_code == 201
    assert await count_metrics(db_session, first.server.id) == 2
    assert await count_metrics(db_session, second.server.id) == 1


@pytest.mark.parametrize("change", ["disable", "credential-change", "type-change"])
async def test_insert_rechecks_agent_after_authentication(db_session, infra, change):
    """Simula a mudança acontecendo entre authenticate() e o INSERT."""
    class ChangingRepository(MetricRepository):
        async def create_for_agent(self, **kwargs):
            values = {
                "disable": {"status": AgentStatus.DISABLED},
                "credential-change": {"token_hash": generate_agent_token(infra.agent.id)[1]},
                "type-change": {"agent_type": AgentType.DATABASE},
            }[change]
            await db_session.execute(update(Agent).where(Agent.id == infra.agent.id).values(**values))
            return await super().create_for_agent(**kwargs)

    agent_service = AgentService(
        agent_repository=AgentRepository(db_session),
        server_repository=ServerRepository(db_session),
        installation_repository=AgentInstallationRepository(db_session),
    )
    service = MetricService(agent_service=agent_service,
                            metric_repository=ChangingRepository(db_session))
    with pytest.raises(UnauthorizedError):
        await service.ingest(infra.token, MetricCreate(**VALID_METRIC))
    assert await count_metrics(db_session) == 0


async def test_repository_does_not_commit(db_session, infra):
    savepoint = await db_session.begin_nested()
    try:
        metric = await MetricRepository(db_session).create_for_agent(
            agent_id=infra.agent.id, token_hash=infra.agent.token_hash,
            data=MetricCreate(**VALID_METRIC),
        )
        assert metric is not None
        assert await count_metrics(db_session) == 1
    finally:
        await savepoint.rollback()
    assert await count_metrics(db_session) == 0
