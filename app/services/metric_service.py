from app.core.exceptions import ConflictError, UnauthorizedError
from app.models.agent import AgentType
from app.models.database_metric import DatabaseMetric
from app.models.metric import Metric
from app.repositories.metric_repository import MetricRepository
from app.schemas.metric_schema import DatabaseMetricCreate, MetricCreate
from app.services.agent_service import AgentService


class MetricService:
    def __init__(
        self,
        agent_service: AgentService,
        metric_repository: MetricRepository,
    ):
        # A autenticação do agente fica num lugar só (AgentService.authenticate).
        self.agent_service = agent_service
        self.metric_repository = metric_repository

    # Método para registrar uma métrica enviada por um agente de infraestrutura.
    async def ingest(self, token: str, data: MetricCreate) -> Metric:
        agent = await self.agent_service.authenticate(token)

        # A tabela metrics só modela infraestrutura (CPU, RAM, disco, rede).
        if agent.agent_type != AgentType.INFRASTRUCTURE:
            raise ConflictError("Este agente não envia métricas de infraestrutura.")

        metric = await self.metric_repository.create_for_agent(
            agent_id=agent.id,
            token_hash=agent.token_hash,
            data=data,
        )

        # Agente desativado/apagado/com token trocado depois da autenticação.
        if metric is None:
            raise UnauthorizedError("Credenciais de agente inválidas")

        return metric

    # Método para registrar uma métrica enviada por um agente de banco de dados.
    async def ingest_database(self, token: str, data: DatabaseMetricCreate) -> DatabaseMetric:
        agent = await self.agent_service.authenticate(token)

        # O servidor de banco só reporta saúde do banco (decisão de produto).
        if agent.agent_type != AgentType.DATABASE:
            raise ConflictError("Este agente não envia métricas de banco de dados.")

        metric = await self.metric_repository.create_database_metric_for_agent(
            agent_id=agent.id,
            token_hash=agent.token_hash,
            data=data,
        )

        if metric is None:
            raise UnauthorizedError("Credenciais de agente inválidas")

        return metric
