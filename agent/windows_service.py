"""Hospeda o loop do agente como Windows Service (ScoutAgent.exe service)."""

import os
import threading

import servicemanager
import win32service
import win32serviceutil

from paths import (
    CONFIG_FILE_NAME,
    DATA_DIR,
    LOG_DIR_NAME,
    LOG_FILE_NAME,
    SERVICE_DISPLAY_NAME,
    SERVICE_NAME,
)

# Preenchidos por run_service: o main.py injeta suas funções para não haver
# importação circular (no .exe o main.py roda como __main__).
_run_agent = None
_configure_logging = None


class ScoutAgentService(win32serviceutil.ServiceFramework):
    _svc_name_ = SERVICE_NAME
    _svc_display_name_ = SERVICE_DISPLAY_NAME

    def __init__(self, args):
        super().__init__(args)
        self.stop_event = threading.Event()

    def SvcStop(self):
        # O ciclo em andamento termina (no máximo o timeout HTTP de 10 s) e o loop sai.
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=30_000)
        self.stop_event.set()

    def SvcDoRun(self):
        os.environ["SCOUT_CONFIG_FILE"] = str(DATA_DIR / CONFIG_FILE_NAME)
        _configure_logging(DATA_DIR / LOG_DIR_NAME / LOG_FILE_NAME)
        servicemanager.LogInfoMsg(f"{SERVICE_DISPLAY_NAME} iniciado.")

        exit_code = _run_agent(self.stop_event)

        if exit_code != 0:
            # Configuração inválida não se resolve reiniciando: registra no
            # Visualizador de Eventos e no log do agente.
            servicemanager.LogErrorMsg(
                f"{SERVICE_DISPLAY_NAME} parou por erro de configuração. "
                f"Veja {DATA_DIR / LOG_DIR_NAME / LOG_FILE_NAME}."
            )


def run_service(run_agent, configure_logging) -> int:
    global _run_agent, _configure_logging
    _run_agent, _configure_logging = run_agent, configure_logging

    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(ScoutAgentService)
    servicemanager.StartServiceCtrlDispatcher()
    return 0
