"""Proteção de segredos no disco do servidor do cliente (token e senha do banco).

No Windows usa DPAPI no escopo da MÁQUINA: o instalador (administrador) cifra e o
serviço (conta NT SERVICE\\ScoutAgent) decifra. O escopo de usuário não serve,
porque são contas diferentes. Quem impede outros usuários locais de ler o arquivo
é a ACL da pasta de dados; o DPAPI garante que uma cópia do arquivo (backup,
cópia para outra máquina) não sirva para nada fora desta máquina.
"""

import platform

# Valor fixo do Scout: um blob DPAPI de outro programa não é aceito por engano.
ENTROPY = b"Scout Agent secret v1"

CRYPTPROTECT_UI_FORBIDDEN = 0x01
CRYPTPROTECT_LOCAL_MACHINE = 0x04

SUPPORTED_PROTECTIONS = ("none", "dpapi")


def _win32crypt():
    if platform.system() != "Windows":
        raise ValueError("A proteção DPAPI só está disponível no Windows.")
    import win32crypt  # pywin32; importado só no Windows

    return win32crypt


def protect(secret: str) -> bytes:
    return _win32crypt().CryptProtectData(
        secret.encode("utf-8"),
        "Scout Agent",
        ENTROPY,
        None,
        None,
        CRYPTPROTECT_LOCAL_MACHINE | CRYPTPROTECT_UI_FORBIDDEN,
    )


def unprotect(blob: bytes) -> str:
    try:
        _description, data = _win32crypt().CryptUnprotectData(
            blob,
            ENTROPY,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
        )
    except Exception:
        # Arquivo corrompido, de outra máquina ou de outro programa.
        raise ValueError(
            "Não foi possível decifrar o segredo. Reinstale o agente nesta máquina."
        ) from None

    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("O segredo decifrado possui formato inválido.") from None
