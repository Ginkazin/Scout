"""Coletor de métricas de banco de dados (agente do tipo DATABASE).

Produz um dicionário no formato do DatabaseMetricCreate da API
(POST /agent/database-metrics). Só lê estatísticas: nenhuma consulta altera dados.
"""

import platform
import ssl
import time

import pg8000.native
import psutil

from config import DatabaseConfig

# Consulta em execução há mais que isso conta como lenta.
SLOW_QUERY_SECONDS = 30
CONNECT_TIMEOUT_SECONDS = 10

POSTGRES_PROCESS_NAMES = {"postgres", "postgres.exe"}

# Uma ida ao banco para tudo. Requer o papel pg_monitor: sem ele o PostgreSQL
# esconde estado/horário das sessões de outros usuários e as contagens saem menores.
POSTGRES_STATS_SQL = """
SELECT
    EXTRACT(EPOCH FROM now() - pg_postmaster_start_time())::bigint,
    (SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'),
    current_setting('max_connections')::int,
    (SELECT count(*) FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0),
    (SELECT count(*) FROM pg_stat_activity
      WHERE backend_type = 'client backend'
        AND state = 'active'
        AND pid <> pg_backend_pid()
        AND now() - query_start > make_interval(secs => :slow_seconds)),
    pg_database_size(current_database())
"""


def process_memory_bytes(process_names: set[str]) -> int | None:
    """Memória aproximada dos processos do banco nesta máquina.

    Somar o RSS contaria várias vezes a memória compartilhada (shared_buffers),
    então: no Windows soma a memória privada; no Linux soma (RSS - compartilhada)
    e acrescenta uma única vez o maior bloco compartilhado.
    """
    is_windows = platform.system() == "Windows"
    private_total = 0
    largest_shared = 0
    found = False

    for process in psutil.process_iter(["name"]):
        try:
            if (process.info["name"] or "").lower() not in process_names:
                continue
            memory = process.memory_info()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            # Processo encerrou ou pertence a outro usuário sem permissão de leitura.
            continue

        found = True
        if is_windows:
            private_total += getattr(memory, "private", memory.rss)
        else:
            shared = getattr(memory, "shared", 0)
            private_total += max(0, memory.rss - shared)
            largest_shared = max(largest_shared, shared)

    return private_total + largest_shared if found else None


class PostgresCollector:
    engine = "POSTGRESQL"

    def __init__(self, config: DatabaseConfig):
        self.config = config

    def _connect(self) -> pg8000.native.Connection:
        ssl_context = ssl.create_default_context() if self.config.ssl else None
        return pg8000.native.Connection(
            user=self.config.user,
            password=self.config.password,
            host=self.config.host,
            port=self.config.port,
            database=self.config.name,
            timeout=CONNECT_TIMEOUT_SECONDS,
            ssl_context=ssl_context,
            application_name="scout-agent",
        )

    def collect(self) -> dict:
        # Conexão nova por ciclo: não deixa sessão ociosa no banco do cliente
        # e se recupera sozinha após um reinício do banco.
        connection = self._connect()
        try:
            started = time.perf_counter()
            connection.run("SELECT 1")
            latency_ms = (time.perf_counter() - started) * 1000

            (uptime, active, max_connections, blocked, slow, size), = connection.run(
                POSTGRES_STATS_SQL, slow_seconds=SLOW_QUERY_SECONDS
            )
        finally:
            connection.close()

        return {
            "engine": self.engine,
            "uptime_seconds": max(0, int(uptime)),
            "latency_ms": round(latency_ms, 2),
            "active_connections": int(active),
            "max_connections": int(max_connections),
            "blocked_sessions": int(blocked),
            "slow_queries": int(slow),
            "database_size_bytes": int(size),
            # Banco remoto/gerenciado: não há processos locais para medir.
            "memory_used_bytes": (
                process_memory_bytes(POSTGRES_PROCESS_NAMES) if self.config.is_local else None
            ),
        }


def create_database_collector(config: DatabaseConfig):
    if config.engine == "POSTGRESQL":
        return PostgresCollector(config)
    raise ValueError(f"Banco não suportado: {config.engine}.")
