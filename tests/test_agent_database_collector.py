"""Coletor de banco do agente (agent/collectors/database.py) e seção [database] da config."""

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

import collectors.database as db_module  # noqa: E402
import main as agent_main  # noqa: E402
import pg8000.native  # noqa: E402
from collectors.database import PostgresCollector, process_memory_bytes  # noqa: E402
from config import DatabaseConfig, load_database_configuration  # noqa: E402

from app.core import config as app_config  # noqa: E402
from app.schemas.metric_schema import DatabaseMetricCreate  # noqa: E402

# Mesmo banco protegido usado pelo conftest (DB_TEST_NAME precisa ser scout_test).
settings = app_config.TestSettings()
assert settings.DB_TEST_NAME == "scout_test"


def test_db_config(**overrides):
    values = dict(
        engine="POSTGRESQL", host=settings.DB_TEST_HOST, port=settings.DB_TEST_PORT,
        name=settings.DB_TEST_NAME, user=settings.DB_TEST_USER,
        password=settings.DB_TEST_PASSWORD.get_secret_value(), ssl=False,
    )
    values.update(overrides)
    return DatabaseConfig(**values)


test_db_config.__test__ = False  # helper, não é teste


def raw_connection():
    config = test_db_config()
    return pg8000.native.Connection(user=config.user, password=config.password,
                                    host=config.host, port=config.port, database=config.name)


# ---------- configuração local ----------

def write_config(tmp_path, monkeypatch, database_section: str, password: str | None = "s3nh@ segura\n"):
    if password is not None:
        (tmp_path / "db.password").write_text(password, encoding="utf-8")
    config = tmp_path / "config.toml"
    config.write_text(
        'api_url = "http://127.0.0.1:8000"\ntoken_file = "agent.token"\n' + database_section,
        encoding="utf-8",
    )
    monkeypatch.setenv("SCOUT_CONFIG_FILE", str(config))


VALID_SECTION = """
[database]
engine = "POSTGRESQL"
host = "127.0.0.1"
port = 5433
name = "erp"
user = "scout_monitor"
password_file = "db.password"
"""


def test_valid_database_section(tmp_path, monkeypatch):
    write_config(tmp_path, monkeypatch, VALID_SECTION)
    config = load_database_configuration()
    assert (config.engine, config.host, config.port, config.name, config.user) == (
        "POSTGRESQL", "127.0.0.1", 5433, "erp", "scout_monitor")
    # Caminho relativo ao TOML; só a quebra de linha final é removida.
    assert config.password == "s3nh@ segura"
    assert config.ssl is False and config.is_local is True
    # A senha nunca aparece em repr/log.
    assert "s3nh@" not in repr(config)


def test_port_defaults_to_5432(tmp_path, monkeypatch):
    write_config(tmp_path, monkeypatch, VALID_SECTION.replace("port = 5433\n", ""))
    assert load_database_configuration().port == 5432


@pytest.mark.parametrize("section,message", [
    ("", r"seção \[database\]"),
    (VALID_SECTION.replace('"POSTGRESQL"', '"MYSQL"'), "não suportado"),
    (VALID_SECTION.replace('"POSTGRESQL"', '"ORACLE"'), "não suportado"),
    (VALID_SECTION.replace("port = 5433", "port = 70000"), "database.port"),
    (VALID_SECTION.replace("port = 5433", 'port = "5432"'), "database.port"),
    (VALID_SECTION.replace('host = "127.0.0.1"', 'host = ""'), "database.host"),
    (VALID_SECTION.replace('user = "scout_monitor"\n', ""), "database.user"),
    (VALID_SECTION + "ssl = \"sim\"\n", "database.ssl"),
], ids=["missing-section", "mysql-not-yet", "unknown-engine", "port-range", "port-text",
        "empty-host", "missing-user", "ssl-text"])
def test_invalid_database_section(tmp_path, monkeypatch, section, message):
    write_config(tmp_path, monkeypatch, section)
    with pytest.raises(ValueError, match=message):
        load_database_configuration()


@pytest.mark.parametrize("password", [None, "", "\n"], ids=["missing-file", "empty", "only-newline"])
def test_password_file_problems(tmp_path, monkeypatch, password):
    write_config(tmp_path, monkeypatch, VALID_SECTION, password=password)
    with pytest.raises(ValueError, match="senha do banco"):
        load_database_configuration()


def test_requires_config_file(monkeypatch):
    monkeypatch.delenv("SCOUT_CONFIG_FILE", raising=False)
    with pytest.raises(ValueError, match="SCOUT_CONFIG_FILE"):
        load_database_configuration()


# ---------- coleta real no PostgreSQL de testes ----------

def test_real_collection_matches_api_contract():
    metrics = PostgresCollector(test_db_config()).collect()
    validated = DatabaseMetricCreate(**metrics)
    assert validated.engine.value == "POSTGRESQL"
    assert validated.uptime_seconds > 0
    assert validated.active_connections >= 1  # a própria conexão do coletor
    assert validated.max_connections > 0
    assert validated.database_size_bytes > 0


def test_collector_does_not_leave_idle_connection():
    PostgresCollector(test_db_config()).collect()
    connection = raw_connection()
    try:
        (left,), = connection.run(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name = 'scout-agent'")
    finally:
        connection.close()
    assert left == 0


def test_blocked_and_slow_sessions_are_counted(monkeypatch):
    """Uma sessão segura um lock; outra fica esperando por ele (bloqueada e 'lenta')."""
    monkeypatch.setattr(db_module, "SLOW_QUERY_SECONDS", 0)
    lock_key = 424242
    holder, waiter = raw_connection(), raw_connection()
    holder.run("SELECT pg_advisory_lock(:key)", key=lock_key)
    thread = threading.Thread(target=waiter.run, args=("SELECT pg_advisory_lock(:key)",),
                              kwargs={"key": lock_key}, daemon=True)
    thread.start()
    try:
        observer = raw_connection()
        try:
            for _ in range(50):  # espera a segunda sessão entrar na fila do lock
                (waiting,), = observer.run(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
                if waiting:
                    break
                time.sleep(0.1)
        finally:
            observer.close()
        assert waiting, "a sessão de espera não chegou a bloquear"

        metrics = PostgresCollector(test_db_config()).collect()
        assert metrics["blocked_sessions"] >= 1
        assert metrics["slow_queries"] >= 1
    finally:
        holder.run("SELECT pg_advisory_unlock(:key)", key=lock_key)
        thread.join(timeout=10)
        waiter.run("SELECT pg_advisory_unlock(:key)", key=lock_key)
        holder.close()
        waiter.close()


def test_remote_database_reports_no_memory(monkeypatch):
    collector = PostgresCollector(test_db_config())
    monkeypatch.setattr(DatabaseConfig, "is_local", property(lambda self: False))
    assert collector.collect()["memory_used_bytes"] is None


def test_unreachable_database_does_not_crash_agent():
    # Porta fechada: o agente registra e segue para o próximo ciclo.
    collector = PostgresCollector(test_db_config(host="127.0.0.1", port=1))
    assert agent_main.collect_database(collector) is None


def test_wrong_password_does_not_crash_or_leak(caplog):
    secret = "senha-errada-" + "x" * 8
    collector = PostgresCollector(test_db_config(password=secret))
    assert agent_main.collect_database(collector) is None
    assert secret not in caplog.text


# ---------- memória dos processos ----------

def fake_process(name, rss, shared=0, private=None, error=None):
    def memory_info():
        if error:
            raise error
        return SimpleNamespace(rss=rss, shared=shared, private=private if private is not None else rss)
    return SimpleNamespace(info={"name": name}, memory_info=memory_info)


def test_memory_linux_counts_shared_once(monkeypatch):
    monkeypatch.setattr(db_module.platform, "system", lambda: "Linux")
    processes = [
        fake_process("postgres", rss=300, shared=200),
        fake_process("postgres", rss=250, shared=200),
        fake_process("nginx", rss=9_999),
        fake_process("postgres", rss=1, error=db_module.psutil.AccessDenied()),
    ]
    monkeypatch.setattr(db_module.psutil, "process_iter", lambda attrs: processes)
    # (300-200) + (250-200) privados + 200 compartilhado uma vez.
    assert process_memory_bytes({"postgres"}) == 350


def test_memory_windows_sums_private(monkeypatch):
    monkeypatch.setattr(db_module.platform, "system", lambda: "Windows")
    processes = [fake_process("postgres.exe", rss=500, private=120),
                 fake_process("POSTGRES.EXE", rss=500, private=80)]
    monkeypatch.setattr(db_module.psutil, "process_iter", lambda attrs: processes)
    assert process_memory_bytes({"postgres.exe"}) == 200


def test_memory_none_when_no_process_visible(monkeypatch):
    monkeypatch.setattr(db_module.psutil, "process_iter", lambda attrs: [fake_process("nginx", rss=1)])
    assert process_memory_bytes({"postgres"}) is None
