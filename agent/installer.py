"""Subcomandos de instalação chamados pelo setup.exe (Inno Setup).

    ScoutAgent.exe activate --api-url URL --code-file F --result-file R
    ScoutAgent.exe configure-database --input-file F --result-file R
    ScoutAgent.exe service-install --result-file R
    ScoutAgent.exe service-uninstall

Segredos nunca chegam pela linha de comando (ficaria visível na lista de processos):
o setup grava o código/senha num arquivo da sua pasta temporária privada, e este
programa lê e apaga o arquivo na hora.

O resultado vai para --result-file (UTF-8 com BOM, que o Inno Setup lê):
    linha 1: OK ou ERRO
    linha 2: tipo do agente (OK) ou mensagem para mostrar ao usuário (ERRO)
"""

import argparse
import hashlib
import json
import os
import struct
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request

import secret_protection
from config import DatabaseConfig, SUPPORTED_DATABASE_ENGINES, validate_api_url, validate_token
from http_utils import build_safe_opener
from paths import (
    CONFIG_FILE_NAME,
    DATA_DIR,
    DATABASE_PASSWORD_FILE_NAME,
    LOG_DIR_NAME,
    SERVICE_DESCRIPTION,
    SERVICE_DISPLAY_NAME,
    SERVICE_NAME,
    TOKEN_FILE_NAME,
)

REQUEST_TIMEOUT_SECONDS = 15
INSTALLATION_CODE_PREFIX = "scout_install_"

# SIDs fixos: funcionam em Windows de qualquer idioma ("Administradores" no pt-BR).
SID_SYSTEM = "S-1-5-18"
SID_ADMINISTRATORS = "S-1-5-32-544"


class InstallError(Exception):
    """Erro com mensagem pronta para o técnico ler na tela do instalador."""


# ---------------------------------------------------------------- utilitários

def write_result(result_file: Path | None, ok: bool, detail: str) -> None:
    print(("OK: " if ok else "ERRO: ") + detail)
    if result_file is not None:
        result_file.write_text(("OK" if ok else "ERRO") + "\n" + detail + "\n", encoding="utf-8-sig")


def read_and_delete(path: Path, description: str, limit: int = 16 * 1024) -> str:
    try:
        with path.open("rb") as file:
            content = file.read(limit + 1)
    except OSError:
        raise InstallError(f"Não foi possível ler {description}.") from None
    finally:
        # O arquivo carrega segredo: apaga mesmo se a leitura falhar.
        try:
            path.unlink()
        except OSError:
            pass

    if len(content) > limit:
        raise InstallError(f"{description} excede o tamanho permitido.")

    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise InstallError(f"{description} precisa estar em UTF-8.") from None


def write_atomic(path: Path, data: bytes) -> None:
    # Grava em arquivo temporário na mesma pasta e troca: nunca fica meio escrito.
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def toml_string(value: str) -> str:
    # Escapes de string do JSON (\" \\ \n \uXXXX) são válidos em string básica TOML.
    return json.dumps(value, ensure_ascii=True)


def render_config(api_url: str, database: dict | None) -> str:
    lines = [
        "# Gerado pelo instalador do Scout Agent. Segredos ficam cifrados (DPAPI).",
        f"api_url = {toml_string(api_url)}",
        f"token_file = {toml_string(TOKEN_FILE_NAME)}",
        'secret_protection = "dpapi"',
    ]
    if database is not None:
        lines += [
            "",
            "[database]",
            f"engine = {toml_string(database['engine'])}",
            f"host = {toml_string(database['host'])}",
            f"port = {int(database['port'])}",
            f"name = {toml_string(database['name'])}",
            f"user = {toml_string(database['user'])}",
            f"password_file = {toml_string(DATABASE_PASSWORD_FILE_NAME)}",
            f"ssl = {'true' if database['ssl'] else 'false'}",
        ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- permissões

def service_sid(service_name: str = SERVICE_NAME) -> str:
    """SID da conta virtual NT SERVICE\\<nome>. É derivado só do nome (SHA-1 do nome
    em maiúsculas, UTF-16LE), então pode ser usado antes de o serviço existir."""
    digest = hashlib.sha1(service_name.upper().encode("utf-16-le")).digest()
    return "S-1-5-80-" + "-".join(str(part) for part in struct.unpack("<5I", digest))


def lockdown_acl_command(data_dir: Path) -> list[str]:
    # Remove o que veio herdado de ProgramData (que deixa Usuários lerem) e
    # deixa só SYSTEM e Administradores com controle total.
    return ["icacls", str(data_dir), "/inheritance:r", "/grant:r",
            f"*{SID_SYSTEM}:(OI)(CI)F", f"*{SID_ADMINISTRATORS}:(OI)(CI)F"]


def service_acl_commands(data_dir: Path) -> list[list[str]]:
    # Só funciona depois que o serviço existe (antes disso o Windows não
    # reconhece o SID da conta virtual).
    service = service_sid()
    return [
        # O serviço lê a configuração e os segredos...
        ["icacls", str(data_dir), "/grant:r", f"*{service}:(OI)(CI)RX"],
        # ...e só escreve nos logs.
        ["icacls", str(data_dir / LOG_DIR_NAME), "/grant:r", f"*{service}:(OI)(CI)M"],
    ]


def run_command(command: list[str]) -> None:
    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        raise InstallError(
            f"Falha ao aplicar permissões ({command[0]} retornou {completed.returncode})."
        )


def secure_data_dir(data_dir: Path, runner=None) -> None:
    # A pasta é protegida ANTES de qualquer segredo ser gravado nela.
    (data_dir / LOG_DIR_NAME).mkdir(parents=True, exist_ok=True)
    (runner or run_command)(lockdown_acl_command(data_dir))


# ---------------------------------------------------------------- activate

def request_activation(api_url: str, code: str) -> dict:
    payload = json.dumps({"installation_code": code, "os_family": "WINDOWS"}).encode("utf-8")
    request = Request(
        url=f"{api_url}/agent/activate",
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )

    try:
        with build_safe_opener().open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            body = response.read(64 * 1024)
    except HTTPError as exc:
        try:
            if exc.code == 401:
                raise InstallError(
                    "Código de instalação inválido, expirado ou já usado. "
                    "Gere um novo código no painel do Scout."
                ) from None
            if exc.code == 409:
                raise InstallError(
                    "Este código é de um servidor cadastrado com outro sistema "
                    "operacional. Confira o cadastro no painel do Scout."
                ) from None
            raise InstallError(f"A API do Scout recusou a ativação (HTTP {exc.code}).") from None
        finally:
            exc.close()
    except (URLError, TimeoutError, OSError):
        raise InstallError(
            "Não foi possível conectar à API do Scout. Confira a internet e o firewall "
            "desta máquina (saída HTTPS)."
        ) from None

    try:
        data = json.loads(body.decode("utf-8"))
        token = validate_token(data["token"])
        agent_type = data["agent_type"]
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        raise InstallError("A API do Scout respondeu em formato inesperado.") from None

    if agent_type not in ("INFRASTRUCTURE", "DATABASE"):
        raise InstallError("A API do Scout retornou um tipo de agente não suportado.")

    return {"token": token, "agent_type": agent_type}


def activate(api_url: str, code_file: Path, data_dir: Path, acl_runner=None) -> str:
    code = read_and_delete(code_file, "o código de instalação").strip()

    try:
        api_url = validate_api_url(api_url)
    except ValueError as exc:
        raise InstallError(str(exc)) from None

    if not code.startswith(INSTALLATION_CODE_PREFIX) or len(code) > 200:
        raise InstallError(
            "Código de instalação em formato inválido. Copie o código completo "
            "(começa com scout_install_)."
        )

    # Prepara e testa a pasta ANTES de gastar o código: ele é de uso único, e uma
    # falha de gravação depois da ativação obrigaria a gerar outro no painel.
    secure_data_dir(data_dir, runner=acl_runner)
    probe = data_dir / ".write-test"
    try:
        write_atomic(probe, secret_protection.protect("teste"))
        probe.unlink()
    except OSError:
        raise InstallError(
            f"Sem permissão para gravar em {data_dir}. Execute o instalador como administrador."
        ) from None

    activation = request_activation(api_url, code)

    write_atomic(data_dir / TOKEN_FILE_NAME, secret_protection.protect(activation["token"]))
    # Reinstalação: a configuração de banco antiga é descartada; o assistente pergunta de novo.
    write_atomic(data_dir / CONFIG_FILE_NAME, render_config(api_url, None).encode("utf-8"))

    return activation["agent_type"]


# ---------------------------------------------------------------- configure-database

def parse_database_input(raw: str) -> tuple[dict, str]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise InstallError("Dados do banco em formato inválido.") from None
    if not isinstance(data, dict):
        raise InstallError("Dados do banco em formato inválido.")

    engine = data.get("engine", "POSTGRESQL")
    if engine not in SUPPORTED_DATABASE_ENGINES:
        raise InstallError("Banco não suportado. Por enquanto só PostgreSQL.")

    fields = {}
    labels = {"host": "o servidor do banco", "name": "o nome do banco", "user": "o usuário"}
    for key, label in labels.items():
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise InstallError(f"Informe {label}.")
        fields[key] = value.strip()

    try:
        port = int(str(data.get("port", 5432)).strip())
    except ValueError:
        raise InstallError("A porta do banco precisa ser um número.") from None
    if not 1 <= port <= 65535:
        raise InstallError("A porta do banco precisa estar entre 1 e 65535.")

    password = data.get("password")
    if not isinstance(password, str) or not password:
        raise InstallError("Informe a senha do usuário de monitoramento.")

    ssl = data.get("ssl", False)
    if isinstance(ssl, str):
        ssl = ssl.strip().lower() in ("1", "true", "sim")
    database = {**fields, "engine": engine, "port": port, "ssl": bool(ssl)}
    return database, password


def test_database_connection(database: dict, password: str) -> None:
    from collectors.database import create_database_collector

    config = DatabaseConfig(
        engine=database["engine"], host=database["host"], port=database["port"],
        name=database["name"], user=database["user"], password=password, ssl=database["ssl"],
    )
    try:
        create_database_collector(config).collect()
    except Exception as exc:
        # A mensagem do driver não contém a senha.
        raise InstallError(f"Não foi possível consultar o banco: {exc}") from None


def configure_database(input_file: Path, data_dir: Path, tester=None) -> str:
    tester = tester or test_database_connection
    database, password = parse_database_input(read_and_delete(input_file, "os dados do banco"))

    config_path = data_dir / CONFIG_FILE_NAME
    try:
        current = tomllib.loads(config_path.read_text(encoding="utf-8"))
        api_url = current["api_url"]
    except (OSError, tomllib.TOMLDecodeError, KeyError):
        raise InstallError("Ative o agente antes de configurar o banco.") from None

    # Testa antes de gravar: o técnico corrige na mesma tela se algo estiver errado.
    tester(database, password)

    write_atomic(data_dir / DATABASE_PASSWORD_FILE_NAME, secret_protection.protect(password))
    write_atomic(config_path, render_config(api_url, database).encode("utf-8"))

    return f"{database['engine']} em {database['host']}:{database['port']}/{database['name']}"


# ---------------------------------------------------------------- serviço

def is_admin() -> bool:
    import ctypes

    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def installed_executable() -> Path:
    if not getattr(sys, "frozen", False):
        raise InstallError("Instale a partir do ScoutAgent.exe gerado pelo build.")
    return Path(sys.executable)


def service_install(data_dir: Path) -> str:
    import win32service
    import win32serviceutil

    if not is_admin():
        raise InstallError("Execute como administrador.")
    if not (data_dir / CONFIG_FILE_NAME).exists():
        raise InstallError("Ative o agente antes de instalar o serviço.")

    binary_path = f'"{installed_executable()}" service'
    account = f"NT SERVICE\\{SERVICE_NAME}"

    manager = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_ALL_ACCESS)
    try:
        try:
            service = win32service.OpenService(manager, SERVICE_NAME, win32service.SERVICE_ALL_ACCESS)
            # Reinstalação/atualização: para, reconfigura e sobe de novo.
            _stop_if_running(service)
            win32service.ChangeServiceConfig(
                service, win32service.SERVICE_WIN32_OWN_PROCESS,
                win32service.SERVICE_AUTO_START, win32service.SERVICE_ERROR_NORMAL,
                binary_path, None, 0, None, account, "", SERVICE_DISPLAY_NAME,
            )
        except win32service.error:
            service = win32service.CreateService(
                manager, SERVICE_NAME, SERVICE_DISPLAY_NAME, win32service.SERVICE_ALL_ACCESS,
                win32service.SERVICE_WIN32_OWN_PROCESS, win32service.SERVICE_AUTO_START,
                win32service.SERVICE_ERROR_NORMAL, binary_path, None, 0, None, account, None,
            )
        try:
            win32service.ChangeServiceConfig2(
                service, win32service.SERVICE_CONFIG_DESCRIPTION, SERVICE_DESCRIPTION)
            # Início automático atrasado: espera a rede subir após o boot.
            win32service.ChangeServiceConfig2(
                service, win32service.SERVICE_CONFIG_DELAYED_AUTO_START_INFO, True)
            # Reinicia 1 min após cada falha; zera a contagem depois de 1 dia.
            win32service.ChangeServiceConfig2(
                service, win32service.SERVICE_CONFIG_FAILURE_ACTIONS, {
                    "ResetPeriod": 86_400, "RebootMsg": None, "Command": None,
                    "Actions": [(win32service.SC_ACTION_RESTART, 60_000)] * 3,
                })
            win32service.ChangeServiceConfig2(
                service, win32service.SERVICE_CONFIG_FAILURE_ACTIONS_FLAG, True)
            # Agora a conta virtual existe: libera leitura da config e escrita nos logs.
            for command in service_acl_commands(data_dir):
                run_command(command)
            win32service.StartService(service, None)
        finally:
            win32service.CloseServiceHandle(service)
    finally:
        win32service.CloseServiceHandle(manager)

    try:
        win32serviceutil.WaitForServiceStatus(SERVICE_NAME, win32service.SERVICE_RUNNING, 30)
    except Exception:
        raise InstallError(
            "O serviço foi instalado mas não iniciou. Veja os logs em "
            f"{data_dir / LOG_DIR_NAME}."
        ) from None

    return "Serviço ScoutAgent instalado e em execução."


def _stop_if_running(service) -> None:
    import time

    import win32service

    status = win32service.QueryServiceStatus(service)[1]
    if status == win32service.SERVICE_STOPPED:
        return
    win32service.ControlService(service, win32service.SERVICE_CONTROL_STOP)
    for _ in range(60):
        if win32service.QueryServiceStatus(service)[1] == win32service.SERVICE_STOPPED:
            return
        time.sleep(0.5)
    raise InstallError("Não foi possível parar o serviço atual do Scout Agent.")


def service_uninstall() -> str:
    import win32service

    if not is_admin():
        raise InstallError("Execute como administrador.")

    manager = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_ALL_ACCESS)
    try:
        try:
            service = win32service.OpenService(manager, SERVICE_NAME, win32service.SERVICE_ALL_ACCESS)
        except win32service.error:
            return "Serviço não estava instalado."
        try:
            _stop_if_running(service)
            win32service.DeleteService(service)
        finally:
            win32service.CloseServiceHandle(service)
    finally:
        win32service.CloseServiceHandle(manager)

    return "Serviço ScoutAgent removido."


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ScoutAgent.exe", description="Instalação do Scout Agent.")
    sub = parser.add_subparsers(dest="command", required=True)

    activate_cmd = sub.add_parser("activate", help="Troca o código de instalação pelo token.")
    activate_cmd.add_argument("--api-url", required=True)
    activate_cmd.add_argument("--code-file", required=True, type=Path)

    database_cmd = sub.add_parser("configure-database", help="Testa e grava a conexão do banco.")
    database_cmd.add_argument("--input-file", required=True, type=Path)

    sub.add_parser("service-install", help="Instala e inicia o serviço do Windows.")
    sub.add_parser("service-uninstall", help="Para e remove o serviço do Windows.")

    for command in sub.choices.values():
        command.add_argument("--result-file", type=Path)
        command.add_argument("--data-dir", type=Path, default=DATA_DIR)
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)

    try:
        if args.command == "activate":
            detail = activate(args.api_url, args.code_file, args.data_dir)
        elif args.command == "configure-database":
            detail = configure_database(args.input_file, args.data_dir)
        elif args.command == "service-install":
            detail = service_install(args.data_dir)
        else:
            detail = service_uninstall()
    except InstallError as exc:
        write_result(args.result_file, False, str(exc))
        return 1
    except Exception as exc:  # nunca mostrar traceback cru no assistente
        write_result(args.result_file, False, f"Erro inesperado: {type(exc).__name__}: {exc}")
        return 1

    write_result(args.result_file, True, detail)
    return 0
