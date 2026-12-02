"""Métricas de banco: POST /agent/database-metrics e retenção."""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

import scripts.cleanup_old_metrics as cleanup_module
from app.core.agent_security import generate_agent_token
from app.core.exceptions import UnauthorizedError
from app.core.security import DUMMY_PASSWORD_HASH, create_access_token
from app.models.agent import Agent, AgentStatus, AgentType
from app.models.customer import Customer
from app.models.database_metric import DatabaseEngine, DatabaseMetric
from app.models.metric import Metric
from app.models.server import Server
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.user import User, UserRole
from app.repositories.agent_installation_repository import AgentInstallationRepository
from app.repositories.agent_repository import AgentRepository
from app.repositories.metric_repository import MetricRepository
from app.repositories.server_repository import ServerRepository
from app.schemas.metric_schema import DatabaseMetricCreate
from app.services.agent_service import AgentService
from app.services.metric_service import MetricService


VALID = {
    "engine": "POSTGRESQL",
    "uptime_seconds": 3_600,
    "latency_ms": 1.75,
    "active_connections": 12,
    "max_connections": 100,
    "blocked_sessions": 1,
    "slow_queries": 2,
    "database_size_bytes": 52_428_800,
    "memory_used_bytes": 268_435_456,
}

INFRA = {
    "cpu_usage": 1, "memory_usage": 1, "disk_usage": 1, "network_in_bytes": 0,
    "network_out_bytes": 0, "process_count": 1, "uptime_seconds": 1,
}


class Item:
    def __init__(self, user, server, agent, token):
        self.user, self.server, self.agent, self.token = user, server, agent, token


@pytest_asyncio.fixture
async def agent_factory(db_session, free_plan):
    async def create(agent_type=AgentType.DATABASE, status=AgentStatus.ONLINE):
        user = User(name="DB Metric", email=f"{uuid4().hex}@example.com",
                    password_hash=DUMMY_PASSWORD_HASH, role=UserRole.ADMIN)
        db_session.add(user)
        await db_session.flush()
        db_session.add(Subscription(user_id=user.id, plan_id=free_plan.id,
                                    status=SubscriptionStatus.ACTIVE))
        customer = Customer(user_id=user.id, name="Empresa DB")
        db_session.add(customer)
        await db_session.flush()
        server = Server(os_family="LINUX", customer_id=customer.id, name="Banco")
        db_session.add(server)
        await db_session.flush()
        agent_id = uuid4()
        token, token_hash = generate_agent_token(agent_id)
        agent = Agent(id=agent_id, server_id=server.id, agent_type=agent_type,
                      token_hash=token_hash, status=status)
        db_session.add(agent)
        await db_session.flush()
        return Item(user, server, agent, token)
    return create


@pytest_asyncio.fixture
async def db_agent(agent_factory):
    return await agent_factory()


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def send(client, token, payload=None):
    return await client.post("/agent/database-metrics", headers=bearer(token),
                             json=VALID if payload is None else payload)


async def count(db_session, model=DatabaseMetric, server_id=None):
    statement = select(func.count()).select_from(model)
    if server_id is not None:
        statement = statement.where(model.server_id == server_id)
    return await db_session.scalar(statement)


async def test_ingest_stores_database_metric(client, db_session, db_agent):
    response = await send(client, db_agent.token)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["server_id"] == str(db_agent.server.id)
    for field, value in VALID.items():
        assert body[field] == value
    stored = await db_session.get(DatabaseMetric, body["id"])
    assert stored.engine == DatabaseEngine.POSTGRESQL
    assert stored.database_size_bytes == 52_428_800
    # Não grava nada na tabela de infraestrutura.
    assert await count(db_session, Metric) == 0


@pytest.mark.parametrize("engine", ["POSTGRESQL", "MYSQL"])
async def test_both_engines_accepted(client, db_agent, engine):
    assert (await send(client, db_agent.token, {**VALID, "engine": engine})).status_code == 201


async def test_memory_is_optional(client, db_agent):
    payload = {k: v for k, v in VALID.items() if k != "memory_used_bytes"}
    response = await send(client, db_agent.token, payload)
    assert response.status_code == 201, response.text
    assert response.json()["memory_used_bytes"] is None


async def test_ingest_does_not_change_agent_status(client, db_session, agent_factory):
    item = await agent_factory(status=AgentStatus.PENDING)
    assert (await send(client, item.token)).status_code == 201
    await db_session.refresh(item.agent)
    assert item.agent.status == AgentStatus.PENDING
    assert item.agent.last_seen_at is None


@pytest.mark.parametrize("change", [
    {"engine": "ORACLE"}, {"engine": "postgresql"}, {"engine": None},
    {"uptime_seconds": -1}, {"latency_ms": -0.1}, {"active_connections": -1},
    {"max_connections": 0}, {"blocked_sessions": -1}, {"slow_queries": -1},
    {"database_size_bytes": -1}, {"memory_used_bytes": -1}, {"latency_ms": "rápido"},
    {"server_id": str(uuid4())}, {"agent_id": str(uuid4())}, {"id": str(uuid4())},
    {"created_at": "2030-01-01T00:00:00Z"}, {"password": "segredo"},
], ids=[
    "engine-unknown", "engine-lowercase", "engine-null", "uptime-negative",
    "latency-negative", "connections-negative", "max-zero", "blocked-negative",
    "slow-negative", "size-negative", "memory-negative", "latency-string",
    "server-injection", "agent-injection", "id-injection", "timestamp-injection",
    "credential-field",
])
async def test_invalid_payload_rejected(client, db_session, db_agent, change):
    response = await send(client, db_agent.token, {**VALID, **change})
    assert response.status_code == 422, response.text
    assert await count(db_session) == 0


@pytest.mark.parametrize("missing", sorted(VALID.keys() - {"memory_used_bytes"}))
async def test_required_fields(client, db_session, db_agent, missing):
    payload = {k: v for k, v in VALID.items() if k != missing}
    assert (await send(client, db_agent.token, payload)).status_code == 422
    assert await count(db_session) == 0


@pytest.mark.parametrize("case", ["missing", "malformed", "wrong-secret", "user-jwt"])
async def test_invalid_credentials(client, db_session, db_agent, case):
    headers = {
        "missing": {},
        "malformed": bearer("not-a-token"),
        "wrong-secret": bearer(generate_agent_token(db_agent.agent.id)[0]),
        "user-jwt": bearer(create_access_token(db_agent.user.id)),
    }[case]
    response = await client.post("/agent/database-metrics", headers=headers, json=VALID)
    assert response.status_code == 401
    assert await count(db_session) == 0


async def test_disabled_agent_rejected(client, db_session, agent_factory):
    item = await agent_factory(status=AgentStatus.DISABLED)
    assert (await send(client, item.token)).status_code == 401
    assert await count(db_session) == 0


async def test_agent_types_cannot_cross_routes(client, db_session, agent_factory):
    infra = await agent_factory(agent_type=AgentType.INFRASTRUCTURE)
    database = await agent_factory(agent_type=AgentType.DATABASE)
    assert (await send(client, infra.token)).status_code == 409
    response = await client.post("/agent/metrics", headers=bearer(database.token), json=INFRA)
    assert response.status_code == 409
    assert await count(db_session) == 0
    assert await count(db_session, Metric) == 0


@pytest.mark.parametrize("change", ["disable", "credential-change", "type-change"])
async def test_insert_rechecks_agent_after_authentication(db_session, db_agent, change):
    class ChangingRepository(MetricRepository):
        async def create_database_metric_for_agent(self, **kwargs):
            values = {
                "disable": {"status": AgentStatus.DISABLED},
                "credential-change": {"token_hash": generate_agent_token(db_agent.agent.id)[1]},
                "type-change": {"agent_type": AgentType.INFRASTRUCTURE},
            }[change]
            await db_session.execute(update(Agent).where(Agent.id == db_agent.agent.id).values(**values))
            return await super().create_database_metric_for_agent(**kwargs)

    service = MetricService(
        agent_service=AgentService(
            agent_repository=AgentRepository(db_session),
            server_repository=ServerRepository(db_session),
            installation_repository=AgentInstallationRepository(db_session),
        ),
        metric_repository=ChangingRepository(db_session),
    )
    with pytest.raises(UnauthorizedError):
        await service.ingest_database(db_agent.token, DatabaseMetricCreate(**VALID))
    assert await count(db_session) == 0


async def test_deleting_server_removes_database_metrics(client, db_session, db_agent):
    assert (await send(client, db_agent.token)).status_code == 201
    await db_session.delete(db_agent.server)
    await db_session.flush()
    assert await count(db_session) == 0


async def test_retention_cleanup_removes_old_metrics_of_both_kinds(db_session, agent_factory, monkeypatch):
    """O job de limpeza (antes sem teste) agora também apaga métricas de banco."""
    db_item = await agent_factory()
    infra_item = await agent_factory(agent_type=AgentType.INFRASTRUCTURE)
    now = datetime.now(timezone.utc)
    old, recent = now - timedelta(days=31), now - timedelta(days=29)  # retenção do free_plan: 30 dias
    db_values = {k: v for k, v in VALID.items() if k != "engine"}
    for created_at in (old, recent):
        db_session.add(DatabaseMetric(server_id=db_item.server.id, engine=DatabaseEngine.POSTGRESQL,
                                      created_at=created_at, **db_values))
        db_session.add(Metric(server_id=infra_item.server.id, created_at=created_at, **INFRA))
    await db_session.flush()

    @asynccontextmanager
    async def session_factory():
        yield db_session

    monkeypatch.setattr(cleanup_module, "SessionLocal", session_factory)
    await cleanup_module.cleanup_old_metrics()

    remaining_db = (await db_session.scalars(select(DatabaseMetric.created_at))).all()
    remaining_infra = (await db_session.scalars(select(Metric.created_at))).all()
    assert remaining_db == [recent]
    assert remaining_infra == [recent]
