"""Instalação Windows do agente: DPAPI, subcomandos do setup e parada limpa do loop."""

import json
import platform
import sys
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

import config as agent_config  # noqa: E402
import installer  # noqa: E402
import main as agent_main  # noqa: E402
import secret_protection  # noqa: E402

from app.core import config as app_config  # noqa: E402

pytestmark = pytest.mark.skipif(platform.system() != "Windows", reason="instalador é só Windows")

VALID_CODE = "scout_install_" + "a" * 43
TOKEN = "scout_00000000-0000-4000-8000-000000000000." + "b" * 43


# ---------------------------------------------------------------- API falsa

class FakeApi:
    def __init__(self):
        self.status, self.body, self.requests = 200, {}, []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                api.requests.append((self.path, json.loads(self.rfile.read(length))))
                payload = json.dumps(api.body).encode()
                self.send_response(api.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def api():
    fake = FakeApi()
    fake.body = {"agent_id": "x", "server_id": "y", "agent_type": "INFRASTRUCTURE",
                 "server_os_family": "WINDOWS", "token": TOKEN}
    yield fake
    fake.server.shutdown()


@pytest.fixture
def acl_calls():
    return []


@pytest.fixture
def setup_dirs(tmp_path):
    data_dir, temp = tmp_path / "ProgramData" / "Scout", tmp_path / "setup-tmp"
    temp.mkdir()
    return data_dir, temp


def code_file(temp: Path, code=VALID_CODE) -> Path:
    path = temp / "scout-code.txt"
    path.write_text(code + "\n", encoding="utf-8-sig")  # como o Inno grava
    return path


# ---------------------------------------------------------------- DPAPI

def test_dpapi_roundtrip_and_blob_hides_secret():
    blob = secret_protection.protect("senha çom acento")
    assert b"senha" not in blob
    assert secret_protection.unprotect(blob) == "senha çom acento"


def test_tampered_blob_is_rejected():
    blob = bytearray(secret_protection.protect("segredo"))
    blob[-5] ^= 0xFF
    with pytest.raises(ValueError, match="decifrar"):
        secret_protection.unprotect(bytes(blob))


def test_blob_from_other_program_is_rejected():
    import win32crypt

    # Mesma máquina, mas sem a entropia do Scout.
    foreign = win32crypt.CryptProtectData(b"segredo", None, None, None, None,
                                          secret_protection.CRYPTPROTECT_LOCAL_MACHINE)
    with pytest.raises(ValueError):
        secret_protection.unprotect(foreign)


def test_config_reads_dpapi_token(tmp_path, monkeypatch):
    (tmp_path / "agent.token").write_bytes(secret_protection.protect(TOKEN))
    (tmp_path / "config.toml").write_text(
        'api_url = "http://127.0.0.1:8000"\ntoken_file = "agent.token"\nsecret_protection = "dpapi"\n',
        encoding="utf-8")
    monkeypatch.setenv("SCOUT_CONFIG_FILE", str(tmp_path / "config.toml"))
    assert agent_config.load_configuration() == ("http://127.0.0.1:8000", TOKEN)


def test_config_rejects_unknown_protection(tmp_path, monkeypatch):
    (tmp_path / "agent.token").write_text(TOKEN)
    (tmp_path / "config.toml").write_text(
        'api_url = "http://127.0.0.1:8000"\ntoken_file = "agent.token"\nsecret_protection = "rot13"\n',
        encoding="utf-8")
    monkeypatch.setenv("SCOUT_CONFIG_FILE", str(tmp_path / "config.toml"))
    with pytest.raises(ValueError, match="secret_protection"):
        agent_config.load_configuration()


# ---------------------------------------------------------------- permissões

def test_service_sid_matches_windows():
    # Valor conferido com `sc showsid ScoutAgent`.
    assert installer.service_sid() == "S-1-5-80-722404991-2247847690-371225552-422149575-1380219073"


def test_acl_commands_use_language_independent_sids(tmp_path):
    lockdown = installer.lockdown_acl_command(tmp_path)
    assert "/inheritance:r" in lockdown
    assert "*S-1-5-18:(OI)(CI)F" in lockdown and "*S-1-5-32-544:(OI)(CI)F" in lockdown
    # Antes de o serviço existir, só SYSTEM e Administradores.
    assert not any("S-1-5-80" in part for part in lockdown)
    service = installer.service_acl_commands(tmp_path)
    assert service[0][-1].endswith(":(OI)(CI)RX")  # lê config e segredos
    assert service[1][1].endswith("logs") and service[1][-1].endswith(":(OI)(CI)M")


# ---------------------------------------------------------------- activate

def test_activate_writes_protected_token_and_config(api, setup_dirs, acl_calls, monkeypatch):
    data_dir, temp = setup_dirs
    source = code_file(temp)
    agent_type = installer.activate(api.url, source, data_dir, acl_runner=acl_calls.append)

    assert agent_type == "INFRASTRUCTURE"
    assert api.requests == [("/agent/activate", {"installation_code": VALID_CODE, "os_family": "WINDOWS"})]
    assert not source.exists()  # o código não fica no disco
    assert acl_calls == [installer.lockdown_acl_command(data_dir)]
    assert (data_dir / "logs").is_dir()

    token_bytes = (data_dir / "agent.token").read_bytes()
    assert TOKEN.encode() not in token_bytes
    config = tomllib.loads((data_dir / "config.toml").read_text(encoding="utf-8"))
    assert config == {"api_url": api.url, "token_file": "agent.token", "secret_protection": "dpapi"}

    # O agente (serviço) consegue ler o que o instalador gravou.
    monkeypatch.setenv("SCOUT_CONFIG_FILE", str(data_dir / "config.toml"))
    assert agent_config.load_configuration() == (api.url, TOKEN)


@pytest.mark.parametrize("status,message", [
    (401, "inválido, expirado ou já usado"),
    (409, "outro sistema"),
    (500, "HTTP 500"),
])
def test_activate_api_errors_leave_nothing_behind(api, setup_dirs, acl_calls, status, message):
    data_dir, temp = setup_dirs
    api.status, api.body = status, {"detail": "x"}
    source = code_file(temp)
    with pytest.raises(installer.InstallError, match=message):
        installer.activate(api.url, source, data_dir, acl_runner=acl_calls.append)
    assert not source.exists()
    # A pasta já foi preparada (antes de gastar o código), mas sem segredo nem config.
    assert acl_calls == [installer.lockdown_acl_command(data_dir)]
    assert sorted(p.name for p in data_dir.iterdir()) == ["logs"]


def test_activate_unreachable_api(setup_dirs, acl_calls):
    data_dir, temp = setup_dirs
    with pytest.raises(installer.InstallError, match="conectar"):
        installer.activate("http://127.0.0.1:1", code_file(temp), data_dir, acl_runner=acl_calls.append)


@pytest.mark.parametrize("code", ["", "abc", "scout_" + "a" * 50, "scout_install_" + "a" * 300])
def test_activate_rejects_bad_code_before_calling_api(api, setup_dirs, acl_calls, code):
    data_dir, temp = setup_dirs
    with pytest.raises(installer.InstallError, match="formato inválido"):
        installer.activate(api.url, code_file(temp, code), data_dir, acl_runner=acl_calls.append)
    assert api.requests == []


def test_activate_refuses_remote_http(setup_dirs, acl_calls):
    data_dir, temp = setup_dirs
    with pytest.raises(installer.InstallError, match="HTTPS"):
        installer.activate("http://api.exemplo.com", code_file(temp), data_dir, acl_runner=acl_calls.append)


@pytest.mark.parametrize("body", [{"agent_type": "INFRASTRUCTURE"}, {"token": TOKEN, "agent_type": "OUTRO"},
                                  {"token": "com espaço", "agent_type": "DATABASE"}])
def test_activate_rejects_unexpected_response(api, setup_dirs, acl_calls, body):
    data_dir, temp = setup_dirs
    api.body = body
    with pytest.raises(installer.InstallError):
        installer.activate(api.url, code_file(temp), data_dir, acl_runner=acl_calls.append)
    assert not (data_dir / "agent.token").exists()


# ---------------------------------------------------------------- configure-database

def database_input(temp: Path, **overrides) -> Path:
    data = {"engine": "POSTGRESQL", "host": "db.local", "port": "5432", "name": "erp",
            "user": "scout_monitor", "password": 'p@ss "çã" \\ fim', "ssl": True, **overrides}
    path = temp / "scout-database.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8-sig")
    return path


@pytest.fixture
def activated(api, setup_dirs, acl_calls):
    data_dir, temp = setup_dirs
    api.body["agent_type"] = "DATABASE"
    installer.activate(api.url, code_file(temp), data_dir, acl_runner=acl_calls.append)
    return data_dir, temp


def test_configure_database_tests_then_saves(activated, monkeypatch):
    data_dir, temp = activated
    tested = []
    source = database_input(temp)
    summary = installer.configure_database(source, data_dir, tester=lambda db, pw: tested.append((db, pw)))

    assert summary == "POSTGRESQL em db.local:5432/erp"
    assert not source.exists()
    assert tested[0][1] == 'p@ss "çã" \\ fim'
    assert b"p@ss" not in (data_dir / "database.password").read_bytes()

    monkeypatch.setenv("SCOUT_CONFIG_FILE", str(data_dir / "config.toml"))
    database = agent_config.load_database_configuration()
    assert (database.host, database.port, database.name, database.user, database.ssl) == (
        "db.local", 5432, "erp", "scout_monitor", True)
    assert database.password == 'p@ss "çã" \\ fim'
    assert agent_config.load_configuration()[1] == TOKEN  # token preservado


def test_failed_connection_saves_nothing(activated):
    data_dir, temp = activated

    def failing(db, pw):
        raise installer.InstallError("Não foi possível consultar o banco: senha inválida")

    before = (data_dir / "config.toml").read_text(encoding="utf-8")
    with pytest.raises(installer.InstallError, match="senha inválida"):
        installer.configure_database(database_input(temp), data_dir, tester=failing)
    assert not (data_dir / "database.password").exists()
    assert (data_dir / "config.toml").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("overrides,message", [
    ({"host": " "}, "servidor do banco"), ({"name": ""}, "nome do banco"), ({"user": None}, "usuário"),
    ({"port": "abc"}, "número"), ({"port": "70000"}, "entre 1 e 65535"), ({"password": ""}, "senha"),
    ({"engine": "MYSQL"}, "só PostgreSQL"),
])
def test_database_input_validation(activated, overrides, message):
    data_dir, temp = activated
    with pytest.raises(installer.InstallError, match=message):
        installer.configure_database(database_input(temp, **overrides), data_dir, tester=lambda *a: None)


def test_configure_database_requires_activation(setup_dirs):
    data_dir, temp = setup_dirs
    with pytest.raises(installer.InstallError, match="Ative o agente"):
        installer.configure_database(database_input(temp), data_dir, tester=lambda *a: None)


def test_real_connection_test_against_postgres():
    settings = app_config.TestSettings()
    database = {"engine": "POSTGRESQL", "host": settings.DB_TEST_HOST, "port": settings.DB_TEST_PORT,
                "name": settings.DB_TEST_NAME, "user": settings.DB_TEST_USER, "ssl": False}
    installer.test_database_connection(database, settings.DB_TEST_PASSWORD.get_secret_value())
    with pytest.raises(installer.InstallError, match="Não foi possível consultar o banco"):
        installer.test_database_connection(database, "senha-errada")


# ---------------------------------------------------------------- CLI e resultado para o Inno

def test_cli_result_file_ok(api, setup_dirs, monkeypatch):
    data_dir, temp = setup_dirs
    calls = []
    monkeypatch.setattr(installer, "run_command", calls.append)
    result = temp / "result.txt"
    code = installer.main(["activate", "--api-url", api.url, "--code-file", str(code_file(temp)),
                           "--data-dir", str(data_dir), "--result-file", str(result)])
    assert code == 0
    assert calls == [installer.lockdown_acl_command(data_dir)]  # icacls real não roda no teste
    assert result.read_bytes().startswith(b"\xef\xbb\xbf")  # BOM: o Inno lê como UTF-8
    assert result.read_text(encoding="utf-8-sig").splitlines() == ["OK", "INFRASTRUCTURE"]


def test_cli_result_file_error(api, setup_dirs):
    data_dir, temp = setup_dirs
    api.status = 401
    result = temp / "result.txt"
    code = installer.main(["activate", "--api-url", api.url, "--code-file", str(code_file(temp)),
                           "--data-dir", str(data_dir), "--result-file", str(result)])
    assert code == 1
    status, detail = result.read_text(encoding="utf-8-sig").splitlines()
    assert status == "ERRO" and "Gere um novo código" in detail


def test_service_install_requires_admin(monkeypatch, tmp_path):
    monkeypatch.setattr(installer, "is_admin", lambda: False)
    with pytest.raises(installer.InstallError, match="administrador"):
        installer.service_install(tmp_path)


# ---------------------------------------------------------------- loop do serviço

def test_agent_loop_stops_promptly_when_service_stops(monkeypatch):
    # API inacessível: o ciclo falha rápido e o loop fica esperando os 60 s.
    monkeypatch.delenv("SCOUT_CONFIG_FILE", raising=False)
    monkeypatch.setenv("SCOUT_API_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("SCOUT_AGENT_TOKEN", TOKEN)
    stop = threading.Event()
    result = {}
    worker = threading.Thread(target=lambda: result.setdefault("code", agent_main.run_agent(stop)))
    worker.start()
    time.sleep(1)
    started = time.monotonic()
    stop.set()
    worker.join(timeout=15)
    assert not worker.is_alive()
    assert result["code"] == 0
    assert time.monotonic() - started < 5  # não espera o ciclo de 60 s acabar


def test_unwritable_data_dir_fails_before_spending_code(api, setup_dirs, monkeypatch):
    """Regressão (achado na validação real): sem permissão de escrita, o código não
    pode ser consumido na API, senão o técnico precisa gerar outro."""
    data_dir, temp = setup_dirs

    def deny(path, data):
        raise PermissionError("acesso negado")

    monkeypatch.setattr(installer, "write_atomic", deny)
    with pytest.raises(installer.InstallError, match="administrador"):
        installer.activate(api.url, code_file(temp), data_dir, acl_runner=lambda command: None)
    assert api.requests == []
