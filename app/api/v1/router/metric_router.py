from fastapi import APIRouter, Depends, HTTPException, status

from app.api.dependencies import get_agent_token, get_metric_service
from app.core.exceptions import ConflictError, UnauthorizedError
from app.schemas.metric_schema import DatabaseMetricCreate, DatabaseMetricResponse, MetricCreate, MetricResponse
from app.services.metric_service import MetricService


router = APIRouter(tags=["metrics"])

# Rota usada pelo agente para enviar uma coleta. O servidor é deduzido do token,
# nunca do corpo da requisição.
@router.post(
    "/agent/metrics",
    response_model=MetricResponse,
    status_code=status.HTTP_201_CREATED,
)
async def ingest_metric(
    data: MetricCreate,
    token: str = Depends(get_agent_token),
    service: MetricService = Depends(get_metric_service),
):
    try:
        return await service.ingest(token=token, data=data)
    except UnauthorizedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

# Rota usada pelo agente DATABASE para enviar a saúde do banco monitorado.
@router.post(
    "/agent/database-metrics",
    response_model=DatabaseMetricResponse,
    status_code=status.HTTP_201_CREATED,
)
async def ingest_database_metric(
    data: DatabaseMetricCreate,
    token: str = Depends(get_agent_token),
    service: MetricService = Depends(get_metric_service),
):
    try:
        return await service.ingest_database(token=token, data=data)
    except UnauthorizedError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except ConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
