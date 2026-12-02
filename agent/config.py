import os
from dataclasses import dataclass, field
from pathlib import Path
import tomllib
from urllib.parse import urlsplit

import secret_protection


def read_bytes_file(path: Path, limit: int, description: str) -> bytes:
    try:
        with path.open("rb") as file:
            content = file.read(limit + 1)
    except OSError:
        raise ValueError(
            f"Não foi possível ler {description}."
        ) from None

    if len(content) > limit:
        raise ValueError(f"{description} excede o tamanho permitido.")

    return content


def read_text_file(path: Path, limit: int, description: str) -> str:
    content = read_bytes_file(path, limit, description)

    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(
            f"{description} precisa usar a codificação UTF-8."
        ) from None


def validate_api_url(value: str) -> str:
    api_url = value.strip().rstrip("/")

    if not api_url:
        raise ValueError("Configure o endereço da API.")

    if any(character.isspace() for character in api_url):
        raise ValueError("O endereço da API não pode conter espaços.")

    try:
        parsed = urlsplit(api_url)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError:
        raise ValueError("O endereço da API é inválido.") from None

    if (
        not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (port is not None and port == 0)
    ):
        raise ValueError("O endereço da API é inválido.")

    local_http = (
        parsed.scheme == "http"
        and hostname in {"localhost", "127.0.0.1", "::1"}
    )

    if parsed.scheme != "https" and not local_http:
        raise ValueError(
            "Use HTTPS para uma API remota. "
            "HTTP é permitido apenas em localhost."
        )

    return api_url


def validate_token(value: str) -> str:
    token = value.strip()

    if not token:
        raise ValueError("Configure o token do Agent.")

    if (
        len(token) > 4096
        or not token.isascii()
        or any(not 33 <= ord(character) <= 126 for character in token)
    ):
        raise ValueError("O token do Agent possui formato inválido.")

    return token


def read_config_file() -> tuple[Path, dict] | None:
    """Lê o TOML apontado por SCOUT_CONFIG_FILE; None no modo de desenvolvimento."""
    config_file = os.getenv("SCOUT_CONFIG_FILE")

    if config_file is None:
        return None

    if not config_file.strip():
        raise ValueError("SCOUT_CONFIG_FILE não pode estar vazio.")

    config_path = Path(config_file)

    if not config_path.is_absolute():
        raise ValueError(
            "SCOUT_CONFIG_FILE precisa ser um caminho absoluto."
        )

    content = read_text_file(
        config_path,
        limit=64 * 1024,
        description="o arquivo de configuração",
    )

    try:
        configuration = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        # Não inclui o conteúdo do arquivo na mensagem de erro.
        raise ValueError(
            "O arquivo de configuração possui TOML inválido."
        ) from None

    return config_path, configuration


def secret_protection_of(configuration: dict) -> str:
    # "none" (padrão, desenvolvimento/Linux por enquanto) ou "dpapi" (instalador Windows).
    protection = configuration.get("secret_protection", "none")

    if protection not in secret_protection.SUPPORTED_PROTECTIONS:
        raise ValueError(
            "secret_protection inválido. Valores aceitos: "
            + ", ".join(secret_protection.SUPPORTED_PROTECTIONS) + "."
        )

    return protection


def read_secret(path: Path, protection: str, description: str) -> str:
    if protection == "dpapi":
        # O blob DPAPI é maior que o texto; 16 KB sobra para segredos de até 4 KB.
        return secret_protection.unprotect(
            read_bytes_file(path, limit=16 * 1024, description=description)
        )

    return read_text_file(path, limit=4096, description=description)


def resolve_path(config_path: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else config_path.parent / path


def load_configuration() -> tuple[str, str]:
    loaded = read_config_file()

    if loaded is None:
        # Desenvolvimento: usa somente o ambiente do processo.
        api_url = os.getenv("SCOUT_API_URL", "")
        token = os.getenv("SCOUT_AGENT_TOKEN", "")

        return validate_api_url(api_url), validate_token(token)

    config_path, configuration = loaded

    api_url = configuration.get("api_url")
    token_file = configuration.get("token_file")

    if not isinstance(api_url, str):
        raise ValueError("Informe api_url como texto na configuração.")

    if not isinstance(token_file, str) or not token_file.strip():
        raise ValueError("Informe token_file na configuração.")

    token = read_secret(
        resolve_path(config_path, token_file),
        secret_protection_of(configuration),
        description="o arquivo do token",
    )

    return validate_api_url(api_url), validate_token(token)

SUPPORTED_DATABASE_ENGINES = ("POSTGRESQL",)
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


@dataclass(frozen=True)
class DatabaseConfig:
    engine: str
    host: str
    port: int
    name: str
    user: str
    # repr=False: a senha nunca aparece em log ou mensagem de erro.
    password: str = field(repr=False)
    ssl: bool

    @property
    def is_local(self) -> bool:
        # Banco na mesma máquina do agente: dá para medir a memória dos processos.
        return self.host in LOCAL_HOSTS


def load_database_configuration() -> DatabaseConfig:
    """Lê a seção [database] do TOML. A credencial fica só no servidor do cliente;
    nunca é enviada ao Scout."""
    loaded = read_config_file()

    if loaded is None:
        raise ValueError(
            "O monitoramento de banco exige SCOUT_CONFIG_FILE com a seção [database]."
        )

    config_path, configuration = loaded
    section = configuration.get("database")

    if not isinstance(section, dict):
        raise ValueError("Informe a seção [database] na configuração.")

    engine = section.get("engine")
    if engine not in SUPPORTED_DATABASE_ENGINES:
        raise ValueError(
            "database.engine não suportado. Valores aceitos: "
            + ", ".join(SUPPORTED_DATABASE_ENGINES) + "."
        )

    text_fields = {}
    for key in ("host", "name", "user", "password_file"):
        value = section.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Informe database.{key} como texto na configuração.")
        text_fields[key] = value.strip()

    port = section.get("port", 5432)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("database.port precisa ser um número entre 1 e 65535.")

    ssl = section.get("ssl", False)
    if not isinstance(ssl, bool):
        raise ValueError("database.ssl precisa ser true ou false.")

    # Só remove a quebra de linha final; espaços podem fazer parte da senha.
    password = read_secret(
        resolve_path(config_path, text_fields["password_file"]),
        secret_protection_of(configuration),
        description="o arquivo da senha do banco",
    ).rstrip("\r\n")

    if not password:
        raise ValueError("O arquivo da senha do banco está vazio.")

    return DatabaseConfig(
        engine=engine,
        host=text_fields["host"],
        port=port,
        name=text_fields["name"],
        user=text_fields["user"],
        password=password,
        ssl=ssl,
    )
