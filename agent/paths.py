"""Nomes e caminhos fixos da instalação Windows do agente."""

import os
from pathlib import Path

SERVICE_NAME = "ScoutAgent"
SERVICE_DISPLAY_NAME = "Scout Agent"
SERVICE_DESCRIPTION = "Envia heartbeat e métricas deste servidor para o Scout."

# Programa em Program Files (só administradores alteram); dados em ProgramData\Scout.
DATA_DIR = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Scout"
CONFIG_FILE_NAME = "config.toml"
TOKEN_FILE_NAME = "agent.token"
DATABASE_PASSWORD_FILE_NAME = "database.password"
LOG_DIR_NAME = "logs"
LOG_FILE_NAME = "agent.log"
