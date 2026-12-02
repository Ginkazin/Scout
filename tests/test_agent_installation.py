"""Ativação por código com transações reais no PostgreSQL de testes."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import DateTime, delete, func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.core.database as database_module
import app.repositories.agent_installation_repository as installation_module
from app.core.agent_installation_security import generate_installation_code, hash_installation_code
from app.core.agent_security import generate_agent_token, parse_agent_token, verify_agent_secret
from app.core.security import DUMMY_PASSWORD_HASH, create_access_token
from app.main import app
from app.models.agent import Agent, AgentStatus
from app.models.agent_installation import AgentInstallation
from app.models.customer import Customer
from app.models.server import Server
from app.models.user import User, UserRole
from app.repositories.agent_repository import AgentRepository
from app.services.agent_service import INSTALATION_CODE_TTL_SECONDS


@pytest_asyncio.fixture
async def installation_case(db_session, monkeypatch):
    # O engine vem da fixture protegida pelo guard DB_TEST_NAME == scout_test.
    # get_db mantém seu código real de commit/rollback; só a fábrica é trocada.
    engine = db_session.bind.engine
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(database_module, "SessionLocal", factory)
    assert database_module.get_db not in app.dependency_overrides
    owner_id, other_id, customer_id, server_id, agent_id = [uuid4() for _ in range(5)]
    old_token, old_hash = generate_agent_token(agent_id)
    code, code_hash = generate_installation_code()
    async with factory.begin() as session:
        session.add_all([
            User(id=user_id, name="Installation test", email=f"{user_id}@example.com",
                 password_hash=DUMMY_PASSWORD_HASH, role=UserRole.ADMIN)
            for user_id in (owner_id, other_id)
        ])
        await session.flush()
        session.add(Customer(id=customer_id, user_id=owner_id, name="Installation test"))
        await session.flush()
        session.add(Server(id=server_id, customer_id=customer_id, name="Installation test",
                           os_family="WINDOWS"))
        await session.flush()
        session.add(Agent(id=agent_id, server_id=server_id, token_hash=old_hash,
                          status=AgentStatus.ONLINE, last_seen_at=datetime.now(timezone.utc)))
        await session.flush()
        session.add(AgentInstallation(agent_id=agent_id, code_hash=code_hash,
                                      expires_at=datetime.now(timezone.utc) + timedelta(minutes=30)))
    try:
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                               base_url="http://test") as client:
            yield SimpleNamespace(
                client=client, factory=factory, agent_id=agent_id, server_id=server_id,
                owner_id=owner_id, other_id=other_id, code=code, code_hash=code_hash,
                old_token=old_token, old_hash=old_hash,
                headers={"Authorization": f"Bearer {create_access_token(owner_id)}"},
                issue_url=f"/agents/{agent_id}/installation-code",
            )
    finally:
        async with factory.begin() as session:
            await session.execute(delete(Customer).where(Customer.id == customer_id))
            await session.execute(delete(User).where(User.id.in_((owner_id, other_id))))


async def activate(case, code=None, os_family="WINDOWS"):
    return await case.client.post("/agent/activate", json={
        "installation_code": case.code if code is None else code,
        "os_family": os_family,
    })


async def snapshot(case):
    # Sempre outra sessão: verifica o estado confirmado, não o identity map do request.
    async with case.factory() as session:
        agent = await session.get(Agent, case.agent_id)
        installation = await session.scalar(select(AgentInstallation).where(
            AgentInstallation.agent_id == case.agent_id))
        return (agent.token_hash, agent.status, agent.last_seen_at,
                installation.code_hash, installation.expires_at, installation.consumed_at)


async def test_issue_replaces_code_returns_actual_expiration_and_preserves_live_agent(installation_case):
    case = installation_case
    before = await snapshot(case)
    async with case.factory() as session:
        started = await session.scalar(select(func.clock_timestamp()))
    response = await case.client.post(case.issue_url, headers=case.headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"agent_id", "installation_code", "expires_at"}
    assert body["agent_id"] == str(case.agent_id)
    after = await snapshot(case)
    assert after[:3] == before[:3]
    assert after[3] == hash_installation_code(body["installation_code"])
    assert after[3] != before[3] and after[5] is None
    assert datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")) == after[4]
    async with case.factory() as session:
        ended = await session.scalar(select(func.clock_timestamp()))
        count = await session.scalar(select(func.count()).select_from(AgentInstallation).where(
            AgentInstallation.agent_id == case.agent_id))
    ttl = timedelta(seconds=INSTALATION_CODE_TTL_SECONDS)
    assert started + ttl <= after[4] <= ended + ttl
    assert count == 1
    assert (await activate(case)).status_code == 401
    assert (await activate(case, code=body["installation_code"])).status_code == 200


@pytest.mark.parametrize("identity", ["missing", "invalid", "other-owner", "inactive", "agent-token"])
async def test_issue_requires_active_owner(installation_case, identity):
    case = installation_case
    before = await snapshot(case)
    headers = {}
    expected = 401
    if identity == "invalid":
        headers = {"Authorization": "Bearer invalid"}
    elif identity == "other-owner":
        headers = {"Authorization": f"Bearer {create_access_token(case.other_id)}"}
        expected = 404
    elif identity == "inactive":
        async with case.factory.begin() as session:
            await session.execute(update(User).where(User.id == case.owner_id).values(is_active=False))
        headers = case.headers
    elif identity == "agent-token":
        headers = {"Authorization": f"Bearer {case.old_token}"}
    response = await case.client.post(case.issue_url, headers=headers)
    assert response.status_code == expected
    assert await snapshot(case) == before


async def test_issue_unknown_agent_returns_404(installation_case):
    case = installation_case
    response = await case.client.post(f"/agents/{uuid4()}/installation-code", headers=case.headers)
    assert response.status_code == 404


async def test_activation_rotates_token_and_requires_new_heartbeat(installation_case):
    case = installation_case
    response = await activate(case)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"agent_id", "server_id", "agent_type", "server_os_family", "token"}
    assert body["agent_id"] == str(case.agent_id)
    assert body["server_id"] == str(case.server_id)
    assert body["agent_type"] == "INFRASTRUCTURE"
    assert body["server_os_family"] == "WINDOWS"
    state = await snapshot(case)
    token_id, secret = parse_agent_token(body["token"])
    assert token_id == case.agent_id and verify_agent_secret(secret, state[0])
    assert state[0] != case.old_hash and body["token"] != case.old_token
    assert state[1] == AgentStatus.PENDING and state[2] is None and state[5] is not None
    for token, expected in ((case.old_token, 401), (body["token"], 200)):
        heartbeat = await case.client.post("/agent/heartbeat", json={"version": "1.0.0"},
                                           headers={"Authorization": f"Bearer {token}"})
        assert heartbeat.status_code == expected
    assert (await snapshot(case))[1] == AgentStatus.ONLINE


async def test_consumed_code_cannot_rotate_token_again(installation_case):
    case = installation_case
    assert (await activate(case)).status_code == 200
    before = await snapshot(case)
    response = await activate(case)
    assert response.status_code == 401
    assert "token" not in response.json()
    assert await snapshot(case) == before


@pytest.mark.parametrize("offset_us, expected", [(-1, 401), (0, 401), (1, 200)])
async def test_expiration_boundary_uses_database_time(installation_case, monkeypatch, offset_us, expected):
    case = installation_case
    now = datetime(2026, 10, 12, 15, 0, tzinfo=timezone.utc)
    async with case.factory.begin() as session:
        await session.execute(update(AgentInstallation).where(AgentInstallation.agent_id == case.agent_id)
                              .values(expires_at=now + timedelta(microseconds=offset_us)))
    # Congela apenas o relógio SQL deste repositório; o UPDATE continua real no PostgreSQL.
    monkeypatch.setattr(installation_module, "func", SimpleNamespace(
        clock_timestamp=lambda: literal(now, type_=DateTime(timezone=True))))
    before = await snapshot(case)
    assert (await activate(case)).status_code == expected
    if expected == 401:
        assert await snapshot(case) == before
    else:
        assert (await snapshot(case))[5] == now


@pytest.mark.parametrize("os_family", ["LINUX", None])
async def test_incompatible_or_missing_server_os_rolls_back_consumption(installation_case, os_family):
    case = installation_case
    if os_family is None:
        async with case.factory.begin() as session:
            await session.execute(update(Server).where(Server.id == case.server_id).values(os_family=None))
    before = await snapshot(case)
    response = await activate(case, os_family=os_family or "WINDOWS")
    assert response.status_code == 409
    assert await snapshot(case) == before
    if os_family is None:
        async with case.factory.begin() as session:
            await session.execute(update(Server).where(Server.id == case.server_id).values(os_family="WINDOWS"))
    # O mesmo código deve funcionar depois de corrigir o sistema informado/cadastrado.
    assert (await activate(case)).status_code == 200


async def test_disabled_agent_cannot_issue_or_activate(installation_case):
    case = installation_case
    async with case.factory.begin() as session:
        await session.execute(update(Agent).where(Agent.id == case.agent_id).values(status=AgentStatus.DISABLED))
    before = await snapshot(case)
    assert (await case.client.post(case.issue_url, headers=case.headers)).status_code == 409
    assert (await activate(case)).status_code == 401
    assert await snapshot(case) == before


@pytest.mark.parametrize("invalid_kind", ["malformed", "unknown", "runtime-token"])
async def test_invalid_installation_credentials_do_not_change_agent(installation_case, invalid_kind):
    case = installation_case
    code = {"malformed": "invalid", "unknown": generate_installation_code()[0],
            "runtime-token": case.old_token}[invalid_kind]
    before = await snapshot(case)
    assert (await activate(case, code=code)).status_code == 401
    assert await snapshot(case) == before


async def test_failure_after_token_flush_rolls_back_token_and_consumption(installation_case, monkeypatch):
    case = installation_case
    before = await snapshot(case)
    original = AgentRepository.update

    async def fail_after_flush(self, agent):
        await original(self, agent)
        raise RuntimeError("Injected persistence failure")

    with monkeypatch.context() as patch:
        patch.setattr(AgentRepository, "update", fail_after_flush)
        assert (await activate(case)).status_code == 500
    assert await snapshot(case) == before
    assert (await activate(case)).status_code == 200


async def test_simultaneous_activations_commit_only_one_token(installation_case, monkeypatch):
    case = installation_case
    both_ready = asyncio.Event()
    arrivals = 0
    original = AgentRepository.get_by_id_for_update

    async def wait_before_lock(self, agent_id):
        nonlocal arrivals
        arrivals += 1
        if arrivals == 2:
            both_ready.set()
        await asyncio.wait_for(both_ready.wait(), timeout=10)
        return await original(self, agent_id)

    monkeypatch.setattr(AgentRepository, "get_by_id_for_update", wait_before_lock)
    tasks = [asyncio.create_task(activate(case)) for _ in range(2)]
    try:
        responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=20)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert arrivals == 2
    assert sorted(response.status_code for response in responses) == [200, 401]
    winner = next(response for response in responses if response.status_code == 200)
    loser = next(response for response in responses if response.status_code == 401)
    assert "token" not in loser.json()
    state = await snapshot(case)
    assert verify_agent_secret(parse_agent_token(winner.json()["token"])[1], state[0])
    assert state[1] == AgentStatus.PENDING and state[5] is not None
