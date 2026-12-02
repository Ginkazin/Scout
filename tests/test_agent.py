"""Agent: contrato HTTP, credenciais e concorrência em PostgreSQL.

Os testes de concorrência usam sessões independentes e dados próprios commitados,
com limpeza explícita; os demais usam a transação isolada do conftest.
"""

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime, delete, func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_installation_security import hash_installation_code
from app.core.agent_security import generate_agent_token, parse_agent_token, verify_agent_secret
from app.core.exceptions import ConflictError, UnauthorizedError
from app.core.security import DUMMY_PASSWORD_HASH, create_access_token
from app.models.agent import Agent, AgentStatus
from app.models.agent_installation import AgentInstallation
from app.models.alert import Alert, AlertSeverity
from app.models.customer import Customer
from app.models.metric import Metric
from app.models.server import Server
from app.models.subscription import Subscription, SubscriptionStatus
from app.models.user import User, UserRole
from app.repositories.agent_installation_repository import AgentInstallationRepository
from app.repositories.agent_repository import AgentRepository
import app.repositories.agent_repository as agent_repository_module
from app.repositories.server_repository import ServerRepository
from app.schemas.agent_schema import AgentCreate, AgentHeartbeat
from app.services.agent_service import INSTALATION_CODE_TTL_SECONDS, AgentService


@pytest_asyncio.fixture
async def owner_factory(db_session, free_plan):
    async def create():
        user = User(name="Agent Teste", email=f"{uuid4().hex}@example.com",
                    password_hash=DUMMY_PASSWORD_HASH, role=UserRole.ADMIN)
        db_session.add(user)
        await db_session.flush()
        db_session.add(Subscription(user_id=user.id, plan_id=free_plan.id, status=SubscriptionStatus.ACTIVE))
        customer = Customer(user_id=user.id, name="Empresa Agent")
        db_session.add(customer)
        await db_session.flush()
        server = Server(os_family="LINUX", customer_id=customer.id, name="Servidor Agent")
        db_session.add(server)
        await db_session.flush()
        return user, server, {"Authorization": f"Bearer {create_access_token(user.id)}"}
    return create


@pytest_asyncio.fixture
async def owner(owner_factory):
    return await owner_factory()


async def activate_token(client, installation_code, os_family="LINUX"):
    """Troca o código de instalação pelo token, como o instalador fará."""
    response = await client.post("/agent/activate", json={
        "installation_code": installation_code, "os_family": os_family,
    })
    assert response.status_code == 200, response.text
    return response.json()["token"]


async def create_active_agent(client, server_id, headers, agent_type="INFRASTRUCTURE", os_family="LINUX"):
    response = await client.post(f"/servers/{server_id}/agent", headers=headers, json={"agent_type": agent_type})
    assert response.status_code == 201, response.text
    body = response.json()
    return body, await activate_token(client, body["installation_code"], os_family)


@pytest_asyncio.fixture
async def created_agent(client, db_session, owner):
    body, token = await create_active_agent(client, owner[1].id, owner[2])
    agent = await db_session.get(Agent, UUID(body["id"]))
    await db_session.refresh(agent)
    return agent, token


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def assert_no_secrets(response):
    for field in ("token", "token_hash", "installation_code", "code_hash"):
        assert field not in response.json()


async def heartbeat(client, token, **payload):
    return await client.post("/agent/heartbeat", headers=bearer(token),
                             json={"version": "2.0.0", **payload})


async def test_create_returns_installation_code_and_never_runtime_token(client, db_session, owner):
    started = await db_session.scalar(select(func.clock_timestamp()))
    response = await client.post(f"/servers/{owner[1].id}/agent", headers=owner[2], json={"agent_type": "INFRASTRUCTURE"})
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["server_id"] == str(owner[1].id)
    assert body["status"] == "PENDING"
    assert body["last_seen_at"] is None
    assert body["auto_update"] is False
    assert "token" not in body and "token_hash" not in body and "code_hash" not in body
    assert body["installation_code"].startswith("scout_install_")

    agent = await db_session.get(Agent, UUID(body["id"]))
    installation = await db_session.scalar(
        select(AgentInstallation).where(AgentInstallation.agent_id == agent.id))
    # Só hashes no banco; o código vale 30 min e ainda não foi usado.
    assert installation.code_hash == hash_installation_code(body["installation_code"])
    assert installation.consumed_at is None
    expires_at = datetime.fromisoformat(body["installation_code_expires_at"].replace("Z", "+00:00"))
    assert expires_at == installation.expires_at
    assert expires_at >= started + timedelta(seconds=INSTALATION_CODE_TTL_SECONDS)

    # O código não é credencial de runtime, e nenhum token autentica antes da ativação.
    assert (await heartbeat(client, body["installation_code"])).status_code == 401
    assert (await heartbeat(client, generate_agent_token(agent.id)[0])).status_code == 401

    token = await activate_token(client, body["installation_code"])
    agent_id, secret = parse_agent_token(token)
    assert str(agent_id) == body["id"]
    await db_session.refresh(agent)
    assert agent.token_hash == hashlib.sha256(secret.encode("ascii")).hexdigest()
    assert (await heartbeat(client, token)).status_code == 200


async def test_create_rolls_back_agent_when_code_issue_fails(client, db_session, owner, monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError("falha simulada ao emitir código")

    monkeypatch.setattr(AgentInstallationRepository, "replace_code", fail)
    savepoint = await db_session.begin_nested()
    with pytest.raises(RuntimeError):
        await AgentService(
            agent_repository=AgentRepository(db_session),
            server_repository=ServerRepository(db_session),
            installation_repository=AgentInstallationRepository(db_session),
        ).create(owner[1].id, owner[0], AgentCreate(agent_type="INFRASTRUCTURE"))
    # get_db faz rollback da transação inteira quando o service lança exceção.
    await savepoint.rollback()
    assert await db_session.scalar(
        select(func.count()).select_from(Agent).where(Agent.server_id == owner[1].id)) == 0


async def test_duplicate_creation_preserves_original_credential(client, db_session, owner, created_agent):
    agent, token = created_agent
    original_hash = agent.token_hash
    response = await client.post(f"/servers/{owner[1].id}/agent", headers=owner[2], json={"agent_type": "INFRASTRUCTURE"})
    assert response.status_code == 409
    assert_no_secrets(response)
    await db_session.refresh(agent)
    assert agent.token_hash == original_hash
    assert await db_session.scalar(select(func.count()).select_from(Agent).where(Agent.server_id == owner[1].id)) == 1
    assert (await heartbeat(client, token)).status_code == 200


async def test_agents_receive_independent_tokens(client, owner, owner_factory, created_agent):
    agent, token = created_agent
    _, server, headers = await owner_factory()
    _, other_token = await create_active_agent(client, server.id, headers)
    assert parse_agent_token(token)[1] != parse_agent_token(other_token)[1]
    # Um segredo de outro Agent não autentica com o ID do primeiro.
    mixed = f"scout_{agent.id}.{parse_agent_token(other_token)[1]}"
    assert (await heartbeat(client, mixed)).status_code == 401


@pytest.mark.parametrize("foreign", [False, True], ids=["missing", "other-owner"])
async def test_create_requires_owned_server(client, db_session, owner, owner_factory, foreign):
    _, other_server, _ = await owner_factory()
    target = other_server.id if foreign else uuid4()
    response = await client.post(f"/servers/{target}/agent", headers=owner[2], json={"agent_type": "INFRASTRUCTURE"})
    assert response.status_code == 404
    assert await db_session.scalar(select(func.count()).select_from(Agent)) == 0


@pytest.mark.parametrize("os_family", ["WINDOWS", "LINUX"])
@pytest.mark.parametrize("agent_type", ["INFRASTRUCTURE", "DATABASE"])
async def test_agent_creation_requires_classified_server(
    client, db_session, owner, os_family, agent_type
):
    _, server, headers = owner
    server.os_family = None
    await db_session.flush()
    path = f"/servers/{server.id}/agent"
    payload = {"agent_type": agent_type}
    rejected = await client.post(path, headers=headers, json=payload)
    assert rejected.status_code == 409, rejected.text
    assert await db_session.scalar(
        select(func.count()).select_from(Agent).where(Agent.server_id == server.id)
    ) == 0
    classified = await client.patch(
        f"/servers/{server.id}", headers=headers, json={"os_family": os_family}
    )
    assert classified.status_code == 200
    body, token = await create_active_agent(client, server.id, headers, agent_type, os_family)
    assert body["agent_type"] == agent_type
    assert (await heartbeat(client, token)).status_code == 200


async def test_unclassified_foreign_server_still_returns_404(client, db_session, owner, owner_factory):
    _, server, _ = await owner_factory()
    server.os_family = None
    await db_session.flush()
    response = await client.post(
        f"/servers/{server.id}/agent", headers=owner[2], json={"agent_type": "DATABASE"}
    )
    assert response.status_code == 404


async def test_get_owned_agent_without_exposing_token(client, owner, created_agent):
    agent, _ = created_agent
    response = await client.get(f"/agents/{agent.id}", headers=owner[2])
    assert response.status_code == 200
    assert response.json()["id"] == str(agent.id)
    assert response.json()["status"] == "PENDING"
    assert_no_secrets(response)


@pytest.mark.parametrize("operation", ["get", "disable", "enable"])
@pytest.mark.parametrize("foreign", [False, True], ids=["missing", "other-owner"])
async def test_management_ownership_returns_404(
    client, db_session, owner_factory, created_agent, operation, foreign
):
    agent, _ = created_agent
    _, _, other_headers = await owner_factory()
    target = agent.id if foreign else uuid4()
    path = f"/agents/{target}" + (f"/{operation}" if operation != "get" else "")
    response = await client.request("GET" if operation == "get" else "POST", path, headers=other_headers)
    assert response.status_code == 404
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.PENDING
    assert agent.last_seen_at is None


@pytest.mark.parametrize("state", [AgentStatus.PENDING, AgentStatus.ONLINE, AgentStatus.OFFLINE])
async def test_heartbeat_from_allowed_states_updates_only_target(
    client, db_session, owner_factory, created_agent, state
):
    agent, token = created_agent
    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    agent.status, agent.last_seen_at = state, old
    await db_session.flush()
    _, other_server, other_headers = await owner_factory()
    other_response = await client.post(f"/servers/{other_server.id}/agent", headers=other_headers, json={"agent_type": "INFRASTRUCTURE"})
    other = await db_session.get(Agent, UUID(other_response.json()["id"]))
    before = await db_session.scalar(select(func.clock_timestamp()))
    response = await heartbeat(client, token)
    after = await db_session.scalar(select(func.clock_timestamp()))
    assert response.status_code == 200, response.text
    assert_no_secrets(response)
    assert response.json()["status"] == "ONLINE"
    assert response.json()["version"] == "2.0.0"
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.ONLINE
    assert agent.version == "2.0.0"
    assert before <= agent.last_seen_at <= after
    assert agent.updated_at >= before
    await db_session.refresh(other)
    assert other.status == AgentStatus.PENDING
    assert other.last_seen_at is None


async def test_repeated_heartbeat_refreshes_timestamp(client, db_session, created_agent):
    agent, token = created_agent
    assert (await heartbeat(client, token)).status_code == 200
    await db_session.refresh(agent)
    first = agent.last_seen_at
    response = await heartbeat(client, token, version="2.1.0")
    assert response.status_code == 200
    await db_session.refresh(agent)
    assert agent.last_seen_at > first
    assert agent.version == "2.1.0"


@pytest.mark.parametrize("state", list(AgentStatus))
async def test_disable_is_idempotent_and_blocks_heartbeat(client, db_session, owner, created_agent, state):
    agent, token = created_agent
    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    agent.status, agent.last_seen_at = state, old
    await db_session.flush()
    for _ in range(2):
        response = await client.post(f"/agents/{agent.id}/disable", headers=owner[2])
        assert response.status_code == 200
        assert response.json()["status"] == "DISABLED"
        assert_no_secrets(response)
    rejected = await heartbeat(client, token)
    assert rejected.status_code == 401
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.DISABLED
    assert agent.last_seen_at == old
    assert agent.version == "1.0.0"


async def test_enable_waits_for_new_heartbeat_and_preserves_token(client, db_session, owner, created_agent):
    agent, token = created_agent
    await heartbeat(client, token)
    await db_session.refresh(agent)
    previous_seen, previous_hash = agent.last_seen_at, agent.token_hash
    assert (await client.post(f"/agents/{agent.id}/disable", headers=owner[2])).status_code == 200
    response = await client.post(f"/agents/{agent.id}/enable", headers=owner[2])
    assert response.status_code == 200
    assert response.json()["status"] == "PENDING"
    assert_no_secrets(response)
    await db_session.refresh(agent)
    assert agent.last_seen_at == previous_seen
    assert agent.token_hash == previous_hash
    assert (await heartbeat(client, token)).status_code == 200
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.ONLINE


@pytest.mark.parametrize("state", [AgentStatus.PENDING, AgentStatus.ONLINE, AgentStatus.OFFLINE])
async def test_enable_rejects_non_disabled_agent(client, db_session, owner, created_agent, state):
    agent, _ = created_agent
    agent.status = state
    await db_session.flush()
    response = await client.post(f"/agents/{agent.id}/enable", headers=owner[2])
    assert response.status_code == 409
    await db_session.refresh(agent)
    assert agent.status == state


@pytest.mark.parametrize("case", ["missing", "empty-bearer", "basic", "malformed", "wrong-secret", "unknown-id", "user-jwt"])
async def test_heartbeat_rejects_invalid_credentials(client, db_session, owner, created_agent, case):
    agent, token = created_agent
    headers = bearer(token)
    if case == "missing":
        headers = {}
    elif case == "empty-bearer":
        headers = {"Authorization": "Bearer"}
    elif case == "basic":
        headers = {"Authorization": f"Basic {token}"}
    elif case == "malformed":
        headers = bearer("not-an-agent-token")
    elif case == "wrong-secret":
        headers = bearer(generate_agent_token(agent.id)[0])
    elif case == "unknown-id":
        headers = bearer(generate_agent_token(uuid4())[0])
    elif case == "user-jwt":
        headers = owner[2]
    response = await client.post("/agent/heartbeat", headers=headers, json={"version": "2.0.0"})
    assert response.status_code == 401, response.text
    assert response.headers["www-authenticate"] == "Bearer"
    assert_no_secrets(response)
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.PENDING
    assert agent.last_seen_at is None


@pytest.mark.parametrize("payload", [{}, {"version": ""}, {"version": "   "}, {"version": "x" * 21},
    {"version": None}, {"version": "1.0", "status": "ONLINE"},
    {"version": "1.0", "server_id": str(uuid4())}, {"version": "1.0", "agent_id": str(uuid4())},
    {"version": "1.0", "last_seen_at": "2030-01-01T00:00:00Z"}],
    ids=["missing", "empty", "blank", "long", "null", "status-injection", "server-injection", "agent-injection", "timestamp-injection"])
async def test_heartbeat_validation_preserves_agent(client, db_session, created_agent, payload):
    agent, token = created_agent
    response = await client.post("/agent/heartbeat", headers=bearer(token), json=payload)
    assert response.status_code == 422, response.text
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.PENDING
    assert agent.last_seen_at is None


@pytest.mark.parametrize("operation", ["create", "get", "disable", "enable"])
@pytest.mark.parametrize("credential", ["missing", "agent-token"])
async def test_management_requires_user_jwt(client, owner, created_agent, operation, credential):
    agent, token = created_agent
    path = f"/servers/{owner[1].id}/agent" if operation == "create" else f"/agents/{agent.id}"
    if operation in ("disable", "enable"):
        path += f"/{operation}"
    response = await client.request("GET" if operation == "get" else "POST", path,
                                    headers={} if credential == "missing" else bearer(token),
                                    **({"json": {"agent_type": "INFRASTRUCTURE"}} if operation == "create" else {}))
    assert response.status_code == 401, response.text


@pytest.mark.parametrize("agent_type", ["INFRASTRUCTURE", "DATABASE"])
async def test_agent_type_is_persisted_and_preserved_through_lifecycle(
    client, db_session, owner, agent_type
):
    body, token = await create_active_agent(client, owner[1].id, owner[2], agent_type)
    assert body["agent_type"] == agent_type
    agent = await db_session.get(Agent, UUID(body["id"]))
    assert agent.agent_type.value == agent_type

    fetched = await client.get(f"/agents/{agent.id}", headers=owner[2])
    assert fetched.status_code == 200
    assert fetched.json()["agent_type"] == agent_type
    assert_no_secrets(fetched)
    beat = await heartbeat(client, token)
    assert beat.status_code == 200, beat.text
    assert beat.json()["agent_type"] == agent_type
    assert beat.json()["status"] == "ONLINE"

    # Tipo é configuração de criação, não uma informação que o heartbeat redefine.
    injected = await heartbeat(
        client, token,
        agent_type="DATABASE" if agent_type == "INFRASTRUCTURE" else "INFRASTRUCTURE",
    )
    assert injected.status_code == 422
    for action, expected in (("disable", "DISABLED"), ("enable", "PENDING")):
        response = await client.post(f"/agents/{agent.id}/{action}", headers=owner[2])
        assert response.status_code == 200
        assert response.json()["agent_type"] == agent_type
        assert response.json()["status"] == expected
    await db_session.refresh(agent)
    assert agent.agent_type.value == agent_type


@pytest.mark.parametrize("payload", [
    {}, {"agent_type": None}, {"agent_type": "INVALID"},
    {"agent_type": "INFRAESTRUTURE"}, {"agent_type": "infrastructure"},
    {"agent_type": "DATABASE", "server_id": str(uuid4())},
], ids=["missing", "null", "unknown", "misspelled", "lowercase", "server-injection"])
async def test_create_agent_rejects_invalid_type_payload(client, db_session, owner, payload):
    response = await client.post(f"/servers/{owner[1].id}/agent", headers=owner[2], json=payload)
    assert response.status_code == 422, response.text
    assert await db_session.scalar(
        select(func.count()).select_from(Agent).where(Agent.server_id == owner[1].id)
    ) == 0


async def test_create_agent_requires_body(client, db_session, owner):
    response = await client.post(f"/servers/{owner[1].id}/agent", headers=owner[2])
    assert response.status_code == 422
    assert await db_session.scalar(select(func.count()).select_from(Agent)) == 0


async def test_agent_types_on_separate_servers_are_independent(client, db_session, owner):
    user, first_server, headers = owner
    second_server = Server(os_family="LINUX", customer_id=first_server.customer_id, name="Servidor banco")
    db_session.add(second_server)
    await db_session.flush()
    agents = []
    for server, agent_type in ((first_server, "INFRASTRUCTURE"), (second_server, "DATABASE")):
        agents.append(await create_active_agent(client, server.id, headers, agent_type))
    (first, first_token), (second, second_token) = agents
    assert first["id"] != second["id"]
    assert first["installation_code"] != second["installation_code"]
    assert first_token != second_token
    assert (await heartbeat(client, first_token)).status_code == 200
    untouched = await client.get(f"/agents/{second['id']}", headers=headers)
    assert untouched.json()["status"] == "PENDING"
    assert (await heartbeat(client, second_token)).status_code == 200

    duplicate = await client.post(
        f"/servers/{first_server.id}/agent", headers=headers, json={"agent_type": "DATABASE"}
    )
    assert duplicate.status_code == 409
    assert await db_session.scalar(select(func.count()).select_from(Agent)) == 2


def test_token_generation_roundtrip_and_secret_hash():
    agent_id = uuid4()
    token, digest = generate_agent_token(agent_id)
    parsed_id, secret = parse_agent_token(token)
    assert parsed_id == agent_id
    assert len(secret) == 43
    assert len(digest) == 64
    assert digest == hashlib.sha256(secret.encode("ascii")).hexdigest()
    assert verify_agent_secret(secret, digest)
    _, other_secret = parse_agent_token(generate_agent_token(agent_id)[0])
    assert not verify_agent_secret(other_secret, digest)


@pytest.mark.parametrize("case", ["empty", "prefix", "separator", "uuid", "short", "long", "unicode", "space"])
def test_parser_rejects_malformed_tokens(case):
    token, _ = generate_agent_token(uuid4())
    if case == "empty": token = ""
    elif case == "prefix": token = "wrong_" + token[6:]
    elif case == "separator": token = token.replace(".", "_")
    elif case == "uuid": token = "scout_" + "z" * 36 + token[42:]
    elif case == "short": token = token[:-1]
    elif case == "long": token += "x"
    elif case == "unicode": token = token[:-1] + "é"
    elif case == "space": token = token[:-1] + " "
    with pytest.raises(ValueError):
        parse_agent_token(token)


@pytest.mark.parametrize("secret", ["", "a" * 42, "a" * 44, "é" * 43, " " * 43])
def test_verify_rejects_malformed_secret(secret):
    assert not verify_agent_secret(secret, "0" * 64)


@pytest.mark.parametrize("state", list(AgentStatus))
async def test_delete_owned_agent_from_any_state(
    client, db_session, owner, created_agent, state
):
    agent, token = created_agent
    agent.status = state
    await db_session.flush()
    agent_id = agent.id
    response = await client.delete(f"/agents/{agent_id}", headers=owner[2])
    assert response.status_code == 204, response.text
    assert response.content == b""
    assert await db_session.scalar(
        select(func.count()).select_from(Agent).where(Agent.id == agent_id)
    ) == 0
    assert (await client.get(f"/agents/{agent_id}", headers=owner[2])).status_code == 404
    assert (await heartbeat(client, token)).status_code == 401
    assert (await client.delete(f"/agents/{agent_id}", headers=owner[2])).status_code == 404


@pytest.mark.parametrize("foreign", [False, True], ids=["missing", "other-owner"])
async def test_delete_unowned_agent_preserves_registration(
    client, db_session, owner_factory, created_agent, foreign
):
    agent, token = created_agent
    _, _, other_headers = await owner_factory()
    target = agent.id if foreign else uuid4()
    response = await client.delete(f"/agents/{target}", headers=other_headers)
    assert response.status_code == 404
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.PENDING
    assert (await heartbeat(client, token)).status_code == 200


@pytest.mark.parametrize("credential", ["missing", "agent-token"])
async def test_delete_requires_user_jwt(client, db_session, created_agent, credential):
    agent, token = created_agent
    headers = {} if credential == "missing" else bearer(token)
    response = await client.delete(f"/agents/{agent.id}", headers=headers)
    assert response.status_code == 401
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.PENDING


async def test_delete_preserves_server_history_and_other_agent(
    client, db_session, owner, owner_factory, created_agent
):
    agent, _ = created_agent
    server = owner[1]
    metric = Metric(
        server_id=server.id, cpu_usage=10, memory_usage=20, disk_usage=30,
        network_in_bytes=123, network_out_bytes=456, process_count=1,
        uptime_seconds=100,
    )
    alert = Alert(
        server_id=server.id, severity=AlertSeverity.WARNING,
        metric_name="cpu_usage", metric_value=90, threshold=80, title="CPU elevada",
    )
    db_session.add_all([metric, alert])
    await db_session.flush()
    _, other_server, other_headers = await owner_factory()
    other_body, other_token = await create_active_agent(client, other_server.id, other_headers)
    other_id = UUID(other_body["id"])

    response = await client.delete(f"/agents/{agent.id}", headers=owner[2])
    assert response.status_code == 204
    # refresh consulta o banco, sem depender dos objetos ainda no identity map.
    for record in (server, metric, alert):
        await db_session.refresh(record)
    assert server.customer_id is not None
    assert metric.server_id == server.id and metric.network_in_bytes == 123
    assert alert.server_id == server.id and alert.metric_value == 90
    assert (await client.get(f"/agents/{other_id}", headers=other_headers)).status_code == 200
    assert (await heartbeat(client, other_token)).status_code == 200


async def test_recreate_agent_issues_new_credential_and_rejects_old_token(
    client, db_session, owner, created_agent
):
    old_agent, old_token = created_agent
    old_id, old_hash = old_agent.id, old_agent.token_hash
    assert (await client.delete(f"/agents/{old_id}", headers=owner[2])).status_code == 204
    body, token = await create_active_agent(client, owner[1].id, owner[2])
    assert body["id"] != str(old_id)
    assert token != old_token
    assert body["status"] == "PENDING"
    assert body["last_seen_at"] is None
    new_agent = await db_session.get(Agent, UUID(body["id"]))
    await db_session.refresh(new_agent)
    assert new_agent.token_hash != old_hash
    assert (await heartbeat(client, old_token)).status_code == 401
    assert (await heartbeat(client, token)).status_code == 200
    assert await db_session.scalar(
        select(func.count()).select_from(Agent).where(Agent.server_id == owner[1].id)
    ) == 1


@pytest_asyncio.fixture
async def offline_reference_time(db_session, monkeypatch):
    """Fixa só o relógio da consulta; o UPDATE continua executando no PostgreSQL.

    Sem isso, duas queries distintas nunca compartilham exatamente o mesmo
    statement_timestamp(), tornando o teste de igualdade sujeito à latência.
    """
    reference = await db_session.scalar(select(func.clock_timestamp()))
    monkeypatch.setattr(
        agent_repository_module,
        "func",
        SimpleNamespace(
            statement_timestamp=lambda: literal(reference, type_=DateTime(timezone=True)),
            clock_timestamp=func.clock_timestamp,
        ),
    )
    return reference


@pytest.mark.parametrize("timeout", [30, 180, 600])
@pytest.mark.parametrize("offset_us,expected", [
    (-1, AgentStatus.ONLINE),
    (0, AgentStatus.ONLINE),
    (1, AgentStatus.OFFLINE),
], ids=["before-limit", "exact-limit", "after-limit"])
async def test_offline_timeout_boundary(
    db_session, created_agent, offline_reference_time, timeout, offset_us, expected
):
    agent, _ = created_agent
    last_seen = offline_reference_time - timedelta(seconds=timeout, microseconds=offset_us)
    agent.status = AgentStatus.ONLINE
    agent.last_seen_at = last_seen
    await db_session.flush()

    changed = await AgentRepository(db_session).mark_stale_agents_offline(timeout)

    assert changed == (1 if expected == AgentStatus.OFFLINE else 0)
    await db_session.refresh(agent)
    assert agent.status == expected
    assert agent.last_seen_at == last_seen


@pytest.mark.parametrize("state", [AgentStatus.PENDING, AgentStatus.DISABLED, AgentStatus.OFFLINE])
async def test_offline_check_preserves_other_states(
    db_session, created_agent, offline_reference_time, state
):
    agent, _ = created_agent
    old = offline_reference_time - timedelta(days=1)
    agent.status, agent.last_seen_at = state, old
    await db_session.flush()
    await db_session.refresh(agent)
    previous_updated_at = agent.updated_at

    assert await AgentRepository(db_session).mark_stale_agents_offline(180) == 0

    await db_session.refresh(agent)
    assert agent.status == state
    assert agent.last_seen_at == old
    assert agent.updated_at == previous_updated_at


@pytest.mark.parametrize("state", list(AgentStatus))
async def test_offline_check_ignores_missing_last_seen(
    db_session, created_agent, offline_reference_time, state
):
    agent, _ = created_agent
    agent.status, agent.last_seen_at = state, None
    await db_session.flush()
    assert await AgentRepository(db_session).mark_stale_agents_offline(180) == 0
    await db_session.refresh(agent)
    assert agent.status == state
    assert agent.last_seen_at is None


async def test_offline_check_is_idempotent_and_counts_only_changes(
    client, db_session, owner_factory, created_agent, offline_reference_time
):
    stale, _ = created_agent
    stale.status = AgentStatus.ONLINE
    stale.last_seen_at = offline_reference_time - timedelta(seconds=181)
    _, server, headers = await owner_factory()
    response = await client.post(f"/servers/{server.id}/agent", headers=headers, json={"agent_type": "INFRASTRUCTURE"})
    assert response.status_code == 201
    recent = await db_session.get(Agent, UUID(response.json()["id"]))
    recent.status = AgentStatus.ONLINE
    recent.last_seen_at = offline_reference_time - timedelta(seconds=179)
    await db_session.flush()
    repository = AgentRepository(db_session)

    assert await repository.mark_stale_agents_offline(180) == 1
    assert await repository.mark_stale_agents_offline(180) == 0
    await db_session.refresh(stale)
    await db_session.refresh(recent)
    assert stale.status == AgentStatus.OFFLINE
    assert recent.status == AgentStatus.ONLINE


async def test_heartbeat_recovers_after_offline_timeout(
    client, db_session, created_agent, offline_reference_time
):
    agent, token = created_agent
    old = offline_reference_time - timedelta(seconds=181)
    agent.status, agent.last_seen_at = AgentStatus.ONLINE, old
    await db_session.flush()
    repository = AgentRepository(db_session)
    assert await repository.mark_stale_agents_offline(180) == 1
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.OFFLINE

    response = await heartbeat(client, token)
    assert response.status_code == 200, response.text
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.ONLINE
    assert agent.last_seen_at > old
    assert await repository.mark_stale_agents_offline(180) == 0


async def test_offline_repository_does_not_commit(
    db_session, created_agent, offline_reference_time
):
    agent, _ = created_agent
    agent.status = AgentStatus.ONLINE
    agent.last_seen_at = offline_reference_time - timedelta(seconds=181)
    await db_session.flush()
    savepoint = await db_session.begin_nested()
    try:
        assert await AgentRepository(db_session).mark_stale_agents_offline(180) == 1
        await db_session.refresh(agent)
        assert agent.status == AgentStatus.OFFLINE
    finally:
        await savepoint.rollback()
    await db_session.refresh(agent)
    assert agent.status == AgentStatus.ONLINE


@pytest_asyncio.fixture
async def committed_server(db_session):
    """Dados visíveis entre conexões, separados das fixtures sem commit externo."""
    engine = db_session.bind.engine
    user_id, customer_id, server_id = uuid4(), uuid4(), uuid4()
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(User(id=user_id, name="Concorrência Agent", email=f"{user_id}@example.com",
                         password_hash=DUMMY_PASSWORD_HASH, role=UserRole.ADMIN))
        await session.flush()
        session.add(Customer(id=customer_id, user_id=user_id, name="Concorrência"))
        await session.flush()
        session.add(Server(os_family="LINUX", id=server_id, customer_id=customer_id, name="Concorrência"))
        await session.commit()
    try:
        yield engine, user_id, server_id
    finally:
        async with AsyncSession(engine) as session:
            # Customer exclui seus Servers/Agents por cascata.
            await session.execute(delete(Customer).where(Customer.id == customer_id))
            await session.execute(delete(User).where(User.id == user_id))
            await session.commit()


async def test_concurrent_creation_allows_only_one_agent(committed_server):
    engine, user_id, server_id = committed_server
    both_checked = asyncio.Event()
    checked = 0

    class BarrierRepository(AgentRepository):
        async def get_by_server_id(self, target):
            nonlocal checked
            result = await super().get_by_server_id(target)
            assert result is None
            checked += 1
            if checked == 2:
                both_checked.set()
            await both_checked.wait()
            return result

    async def create():
        async with AsyncSession(engine, expire_on_commit=False) as session:
            service = AgentService(
                agent_repository=BarrierRepository(session),
                server_repository=ServerRepository(session),
                installation_repository=AgentInstallationRepository(session),
            )
            user = await session.get(User, user_id)
            try:
                agent, installation = await service.create(server_id, user, AgentCreate(agent_type="INFRASTRUCTURE"))
                await session.commit()
                return "created", agent.id, installation.installation_code
            except ConflictError:
                await session.rollback()
                return "conflict", None, None

    results = await asyncio.wait_for(asyncio.gather(create(), create()), timeout=15)
    assert sorted(result[0] for result in results) == ["conflict", "created"]
    async with AsyncSession(engine) as session:
        agents = (await session.scalars(select(Agent).where(Agent.server_id == server_id))).all()
        assert len(agents) == 1
        winner = next(result for result in results if result[0] == "created")
        assert agents[0].id == winner[1]
        # Só o vencedor tem código de instalação, e ele é o código entregue.
        installations = (await session.scalars(select(AgentInstallation))).all()
        assert [i.code_hash for i in installations if i.agent_id == winner[1]] == [
            hash_installation_code(winner[2])]


@pytest.mark.parametrize("change", ["disable", "credential-change", "delete"])
async def test_heartbeat_rechecks_database_after_authentication(committed_server, change):
    engine, user_id, server_id = committed_server
    agent_id = uuid4()
    token, digest = generate_agent_token(agent_id)
    async with AsyncSession(engine) as session:
        session.add(Agent(id=agent_id, server_id=server_id, token_hash=digest))
        await session.commit()

    authenticated, resume = asyncio.Event(), asyncio.Event()

    class PausedRepository(AgentRepository):
        async def record_heartbeat(self, **kwargs):
            authenticated.set()
            await resume.wait()
            return await super().record_heartbeat(**kwargs)

    async def send_heartbeat():
        async with AsyncSession(engine, expire_on_commit=False) as session:
            service = AgentService(
                agent_repository=PausedRepository(session),
                server_repository=ServerRepository(session),
                installation_repository=AgentInstallationRepository(session),
            )
            with pytest.raises(UnauthorizedError):
                await service.heartbeat(token, AgentHeartbeat(version="9.0.0"))
            await session.rollback()

    task = asyncio.create_task(send_heartbeat())
    try:
        await asyncio.wait_for(authenticated.wait(), timeout=10)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            if change == "disable":
                service = AgentService(
                    agent_repository=AgentRepository(session),
                    server_repository=ServerRepository(session),
                    installation_repository=AgentInstallationRepository(session),
                )
                await service.disable(agent_id, await session.get(User, user_id))
            elif change == "delete":
                service = AgentService(
                    agent_repository=AgentRepository(session),
                    server_repository=ServerRepository(session),
                    installation_repository=AgentInstallationRepository(session),
                )
                await service.delete(agent_id, await session.get(User, user_id))
            else:
                await session.execute(update(Agent).where(Agent.id == agent_id)
                                      .values(token_hash=generate_agent_token(agent_id)[1]))
            await session.commit()
        resume.set()
        await asyncio.wait_for(task, timeout=10)
    finally:
        resume.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async with AsyncSession(engine) as session:
        agent = await session.get(Agent, agent_id)
        if change == "delete":
            assert agent is None
            return
        assert agent.status == (AgentStatus.DISABLED if change == "disable" else AgentStatus.PENDING)
        assert agent.last_seen_at is None
        assert agent.version == "1.0.0"
