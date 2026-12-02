from http.client import HTTPException
import json
import logging
import platform
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request
from collectors.database import create_database_collector
from collectors.infrastructure import InfrastructureCollector
from config import load_configuration, load_database_configuration
from http_utils import build_safe_opener


AGENT_VERSION = "1.0.0"
HEARTBEAT_INTERVAL_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 10

logger = logging.getLogger("scout.agent")



def send_heartbeat(opener, api_url: str, token: str) -> bool:
    payload = json.dumps(
        {"version": AGENT_VERSION}
    ).encode("utf-8")

    request = Request(
        url=f"{api_url}/agent/heartbeat",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with opener.open(
            request,
            timeout=REQUEST_TIMEOUT_SECONDS,
        ) as response:
            if response.status != 200:
                logger.warning(
                    "Resposta inesperada no heartbeat: HTTP %s.",
                    response.status,
                )
                return False

    except HTTPError as exc:
        try:
            if exc.code == 401:
                logger.warning(
                    "Heartbeat recusado: confira o token e "
                    "se o Agent está habilitado."
                )
            else:
                logger.warning(
                    "Heartbeat recusado pela API: HTTP %s.",
                    exc.code,
                )
        finally:
            exc.close()

        return False

    except (URLError, TimeoutError, OSError, HTTPException):
        logger.warning(
            "Não foi possível comunicar com a API. "
            "Uma nova tentativa será feita no próximo ciclo."
        )
        return False

    logger.info("Heartbeat aceito pela API.")
    return True

def send_metrics(
    opener,
    api_url: str,
    token: str,
    metrics: dict,
    path: str = "/agent/metrics",
    summary: str = "Métricas enviadas.",
) -> bool:
    payload = json.dumps(metrics).encode("utf-8")

    request = Request(
        url=f"{api_url}{path}",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with opener.open(
            request,
            timeout=REQUEST_TIMEOUT_SECONDS,
        ) as response:
            if response.status != 201:
                logger.warning(
                    "Resposta inesperada no envio de métricas: HTTP %s.",
                    response.status,
                )
                return False

    except HTTPError as exc:
        try:
            if exc.code == 401:
                logger.warning(
                    "Métricas recusadas: confira o token e "
                    "se o Agent está habilitado."
                )
            elif exc.code == 409:
                logger.warning(
                    "Métricas recusadas: o tipo deste Agent não "
                    "corresponde a este tipo de métrica."
                )
            elif exc.code == 422:
                # Coleta fora do contrato da API (ex.: versão de agente desatualizada).
                logger.error("Métricas recusadas por formato inválido (HTTP 422).")
            else:
                logger.warning(
                    "Métricas recusadas pela API: HTTP %s.",
                    exc.code,
                )
        finally:
            exc.close()

        return False

    except (URLError, TimeoutError, OSError, HTTPException):
        logger.warning(
            "Não foi possível enviar as métricas. "
            "A coleta deste ciclo foi descartada."
        )
        return False

    logger.info("%s", summary)
    return True

def infrastructure_summary(metrics: dict) -> str:
    return (
        f"Métricas enviadas: CPU {metrics['cpu_usage']:.1f}%, "
        f"memória {metrics['memory_usage']:.1f}%, disco {metrics['disk_usage']:.1f}%."
    )

def database_summary(metrics: dict) -> str:
    return (
        f"Métricas do banco enviadas: latência {metrics['latency_ms']:.1f} ms, "
        f"conexões {metrics['active_connections']}/{metrics['max_connections']}, "
        f"bloqueadas {metrics['blocked_sessions']}, lentas {metrics['slow_queries']}."
    )

def collect_infrastructure(collector: InfrastructureCollector) -> dict | None:
    # Uma falha de leitura do sistema nunca pode derrubar o serviço do agente.
    try:
        return collector.collect()
    except Exception:
        logger.exception("Falha ao coletar métricas de infraestrutura.")
        return None

def collect_database(collector) -> dict | None:
    # Banco fora do ar, senha errada ou rede: registra e tenta no próximo ciclo.
    # A mensagem do driver não contém a senha.
    try:
        return collector.collect()
    except Exception as exc:
        logger.warning(
            "Não foi possível consultar o banco monitorado: %s: %s",
            type(exc).__name__,
            exc,
        )
        return None

def fetch_runtime_config(
    opener,
    api_url: str,
    token: str,
) -> dict | None:
    request = Request(
        url=f"{api_url}/agent/config",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
        method="GET",
    )

    try:
        with opener.open(
            request,
            timeout=REQUEST_TIMEOUT_SECONDS,
        ) as response:
            if response.status != 200:
                logger.warning(
                    "Resposta inesperada ao consultar configuração: HTTP %s.",
                    response.status,
                )
                return None

            max_response_bytes = 64 * 1024
            body = response.read(max_response_bytes + 1)

            if len(body) > max_response_bytes:
                logger.error("Resposta de configuração excedeu o tamanho permitido.")
                return None

            configuration = json.loads(body.decode("utf-8"))

    except HTTPError as exc:
        try:
            if exc.code == 401:
                logger.warning(
                    "Configuração recusada: confira o token "
                    "e se o Agent está habilitado."
                )
            elif exc.code == 409:
                logger.warning(
                    "Configuração incompleta. Confira o cadastro "
                    "do servidor no Scout."
                )
            else:
                logger.warning(
                    "Falha ao consultar configuração: HTTP %s.",
                    exc.code,
                )
        finally:
            exc.close()

        return None

    except (URLError, TimeoutError, OSError, HTTPException):
        logger.warning(
            "Não foi possível consultar a configuração. "
            "Nova tentativa no próximo ciclo."
        )
        return None

    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.error("A API retornou uma configuração com formato inválido.")
        return None

    if not isinstance(configuration, dict):
        logger.error("A configuração recebida deve ser um objeto JSON.")
        return None

    if configuration.get("agent_type") not in (
        "INFRASTRUCTURE",
        "DATABASE",
    ):
        logger.error("A API retornou um tipo de Agent não suportado.")
        return None

    if configuration.get("server_os_family") not in (
        "WINDOWS",
        "LINUX",
    ):
        logger.error("A API retornou um sistema operacional não suportado.")
        return None

    return configuration

def configure_logging(log_file: Path | None = None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]

    if log_file is not None:
        # Serviço não tem console: grava em arquivo com rotação (3 x 5 MB).
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers = [RotatingFileHandler(
            log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8",
        )]

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )


def run_agent(stop_event: threading.Event) -> int:
    """Loop principal. Termina quando stop_event é sinalizado (parada do serviço)."""
    try:
        api_url, token = load_configuration()
    except ValueError as exc:
        logger.error("%s", exc)
        return 1

    local_os = platform.system().upper()

    if local_os not in ("WINDOWS", "LINUX"):
        logger.error(
            "Sistema operacional não suportado: %s.",
            local_os,
        )
        return 1

    opener = build_safe_opener()
    previous_configuration = None
    infrastructure_collector = None
    database_collector = None
    database_config_error = False

    logger.info(
        "Scout Agent %s iniciado em %s.",
        AGENT_VERSION,
        local_os,
    )

    while not stop_event.is_set():
        cycle_start = time.monotonic()

        configuration = fetch_runtime_config(
            opener,
            api_url,
            token,
        )

        if configuration is not None:
            expected_os = configuration["server_os_family"]
            agent_type = configuration["agent_type"]

            if expected_os != local_os:
                logger.error(
                    "Sistema incompatível: cadastro=%s, máquina=%s. "
                    "Confira o token e o servidor selecionado no Scout.",
                    expected_os,
                    local_os,
                )
            else:
                configuration_key = (
                    agent_type,
                    expected_os,
                )

                if configuration_key != previous_configuration:
                    logger.info(
                        "Configuração validada: tipo=%s, sistema=%s.",
                        agent_type,
                        expected_os,
                    )
                    previous_configuration = configuration_key

                heartbeat_ok = send_heartbeat(opener, api_url, token)

                if agent_type == "INFRASTRUCTURE":
                    if infrastructure_collector is None:
                        # O primeiro ciclo só prepara a base (CPU e contadores
                        # de rede); a primeira coleta útil sai no ciclo seguinte.
                        infrastructure_collector = InfrastructureCollector()
                        logger.info("Coleta de métricas inicia no próximo ciclo.")
                    else:
                        # Coleta todo ciclo, mesmo se o envio falhar, para que
                        # a diferença de rede continue sendo de um intervalo só.
                        metrics = collect_infrastructure(infrastructure_collector)

                        if metrics is not None and heartbeat_ok:
                            send_metrics(
                                opener, api_url, token, metrics,
                                summary=infrastructure_summary(metrics),
                            )

                elif agent_type == "DATABASE":
                    if database_collector is None and not database_config_error:
                        try:
                            database_collector = create_database_collector(
                                load_database_configuration()
                            )
                            logger.info(
                                "Monitoramento de banco configurado: %s.",
                                database_collector.engine,
                            )
                        except ValueError as exc:
                            # Configuração local errada não se corrige sozinha:
                            # avisa uma vez e só tenta de novo ao reiniciar o serviço.
                            logger.error("%s", exc)
                            database_config_error = True

                    if database_collector is not None:
                        metrics = collect_database(database_collector)

                        if metrics is not None and heartbeat_ok:
                            send_metrics(
                                opener, api_url, token, metrics,
                                path="/agent/database-metrics",
                                summary=database_summary(metrics),
                            )

        elapsed = time.monotonic() - cycle_start
        remaining = max(
            0,
            HEARTBEAT_INTERVAL_SECONDS - elapsed,
        )

        # wait() acorda na hora se o serviço pedir parada.
        if stop_event.wait(remaining):
            break

    logger.info("Scout Agent encerrado.")
    return 0


def run_console() -> int:
    configure_logging()
    stop_event = threading.Event()

    try:
        return run_agent(stop_event)
    except KeyboardInterrupt:
        logger.info("Scout Agent encerrado.")
        return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv

    if not argv:
        # Sem argumentos: modo console (desenvolvimento).
        return run_console()

    if argv[0] == "service":
        # Chamado pelo Gerenciador de Serviços do Windows.
        from windows_service import run_service

        return run_service(run_agent, configure_logging)

    from installer import main as installer_main

    return installer_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())