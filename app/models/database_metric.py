import enum
import uuid
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, Enum, Float, ForeignKey, Index, Integer
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import BaseModel

if TYPE_CHECKING:
    from app.models.server import Server


# class DatabaseEngine define os bancos que o agente do tipo DATABASE sabe monitorar.
class DatabaseEngine(str, enum.Enum):
    POSTGRESQL = "POSTGRESQL"
    MYSQL = "MYSQL"


# class DatabaseMetric representa as coletas do agente DATABASE: saúde do banco,
# não da máquina (CPU/disco da máquina ficam em metrics, do agente INFRASTRUCTURE).
class DatabaseMetric(BaseModel):
    __tablename__ = "database_metrics"
    __table_args__ = (
        Index("ix_database_metrics_server_created_at", "server_id", "created_at"),
        CheckConstraint("uptime_seconds >= 0", name="ck_database_metrics_uptime_positive"),
        CheckConstraint("latency_ms >= 0", name="ck_database_metrics_latency_positive"),
        CheckConstraint("active_connections >= 0", name="ck_database_metrics_active_connections_positive"),
        CheckConstraint("max_connections > 0", name="ck_database_metrics_max_connections_positive"),
        CheckConstraint("blocked_sessions >= 0", name="ck_database_metrics_blocked_positive"),
        CheckConstraint("slow_queries >= 0", name="ck_database_metrics_slow_queries_positive"),
        CheckConstraint("database_size_bytes >= 0", name="ck_database_metrics_size_positive"),
        CheckConstraint("memory_used_bytes IS NULL OR memory_used_bytes >= 0", name="ck_database_metrics_memory_positive"),
    )

    server_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("servers.id", ondelete="CASCADE"),
        nullable=False,
    )

    engine: Mapped[DatabaseEngine] = mapped_column(
        Enum(DatabaseEngine, name="database_engine"),
        nullable=False,
    )

    # Há quanto tempo o serviço do banco está no ar (não a máquina).
    uptime_seconds: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Tempo de ida e volta de um SELECT 1.
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False)
    # Conexões de clientes abertas e o limite configurado no banco.
    active_connections: Mapped[int] = mapped_column(Integer, nullable=False)
    max_connections: Mapped[int] = mapped_column(Integer, nullable=False)
    # Sessões esperando um lock de outra sessão.
    blocked_sessions: Mapped[int] = mapped_column(Integer, nullable=False)
    # Consultas em execução há mais tempo que o limite do agente.
    slow_queries: Mapped[int] = mapped_column(Integer, nullable=False)
    # Tamanho do banco monitorado.
    database_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Memória dos processos do banco na máquina; nulo quando não dá para medir
    # (ex.: banco gerenciado em nuvem, sem acesso aos processos).
    memory_used_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    server: Mapped["Server"] = relationship(
        back_populates="database_metrics",
        lazy="raise",
    )
