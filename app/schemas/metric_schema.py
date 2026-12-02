import uuid
from pydantic import Field
from app.models.database_metric import DatabaseEngine
from app.schemas.base_schema import BaseSchema, BaseResponseSchema

#class MetricCreate é uma classe para criar métricas, herdando os campos da classe BaseSchema e adicionando campos específicos como cpu_usage, memory_usage, disk_usage, network_in_bytes, network_out_bytes, process_count, uptime_seconds e response_time_ms.
class MetricCreate(BaseSchema):
    cpu_usage: float = Field(ge=0, le=100)
    memory_usage: float = Field(ge=0, le=100)
    disk_usage: float = Field(ge=0, le=100)

    network_in_bytes: int = Field(ge=0)
    network_out_bytes: int = Field(ge=0)

    process_count: int = Field(ge=0)
    uptime_seconds: int = Field(ge=0)

    response_time_ms: int | None = Field(
        default=None,
        ge=0,
    )

#class MetricResponse é uma classe para representar a resposta de métricas, herdando os campos da classe BaseResponseSchema e adicionando campos específicos como server_id, cpu_usage, memory_usage, disk_usage, network_in_bytes, network_out_bytes, process_count, uptime_seconds e response_time_ms.
class MetricResponse(BaseResponseSchema):
    server_id: uuid.UUID

    cpu_usage: float
    memory_usage: float
    disk_usage: float

    network_in_bytes: int
    network_out_bytes: int

    process_count: int
    uptime_seconds: int

    response_time_ms: int | None

# class DatabaseMetricCreate é o que o agente DATABASE envia a cada coleta.
# O servidor vem do token do agente, nunca do corpo.
class DatabaseMetricCreate(BaseSchema):
    engine: DatabaseEngine

    uptime_seconds: int = Field(ge=0)
    latency_ms: float = Field(ge=0)

    active_connections: int = Field(ge=0)
    max_connections: int = Field(gt=0)

    blocked_sessions: int = Field(ge=0)
    slow_queries: int = Field(ge=0)

    database_size_bytes: int = Field(ge=0)
    memory_used_bytes: int | None = Field(default=None, ge=0)


# class DatabaseMetricResponse representa uma coleta de banco gravada.
class DatabaseMetricResponse(BaseResponseSchema):
    server_id: uuid.UUID
    engine: DatabaseEngine

    uptime_seconds: int
    latency_ms: float

    active_connections: int
    max_connections: int

    blocked_sessions: int
    slow_queries: int

    database_size_bytes: int
    memory_used_bytes: int | None
