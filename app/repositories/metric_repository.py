from uuid import UUID, uuid4

from sqlalchemy import insert, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent, AgentStatus, AgentType
from app.models.metric import Metric
from app.repositories.base_repository import BaseRepository
from app.schemas.metric_schema import MetricCreate


# Repositório para gravar e consultar métricas coletadas pelos agentes.
class MetricRepository(BaseRepository[Metric]):
    def __init__(self, db: AsyncSession):
        super().__init__(Metric, db)

    # Grava uma métrica para o servidor do agente, somente se o agente ainda for válido.
    async def create_for_agent(
        self,
        agent_id: UUID,
        token_hash: str,
        data: MetricCreate,
    ) -> Metric | None:
        """INSERT ... SELECT: o server_id vem da linha do agente, e o WHERE reconfere
        token, status e tipo no mesmo comando. Se o agente for desativado, apagado ou
        tiver o token trocado entre a autenticação e a escrita, nada é gravado."""
        values = data.model_dump()
        columns = ["id", "server_id", *values]

        source = select(
            literal(uuid4()),
            Agent.server_id,
            *(literal(value, type_=getattr(Metric, name).type) for name, value in values.items()),
        ).where(
            Agent.id == agent_id,
            Agent.token_hash == token_hash,
            Agent.agent_type == AgentType.INFRASTRUCTURE,
            Agent.status.in_(
                (
                    AgentStatus.PENDING,
                    AgentStatus.ONLINE,
                    AgentStatus.OFFLINE,
                )
            ),
        )

        statement = (
            insert(Metric)
            .from_select(columns, source)
            .returning(Metric)
        )

        result = await self.db.execute(statement)
        return result.scalar_one_or_none()
