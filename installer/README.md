# Instalador Windows do Scout Agent

O `setup.exe` (Inno Setup) só mostra as telas; toda a lógica está nos subcomandos do
`ScoutAgent.exe` (`agent/installer.py`, coberta por `tests/test_agent_installer.py`).

## O que a instalação faz

1. Copia o programa para `C:\Program Files\Scout Agent`.
2. Pede o **código de instalação** e chama `ScoutAgent.exe activate`:
   - tranca `C:\ProgramData\Scout` (só SYSTEM e Administradores, sem herança);
   - troca o código pelo token em `POST /agent/activate`;
   - grava o token cifrado (DPAPI, escopo da máquina) e o `config.toml`.
3. Se o agente for **DATABASE**, pede a conexão do banco e chama `configure-database`,
   que testa a conexão antes de gravar a senha (também cifrada).
4. Chama `service-install`: cria o serviço `ScoutAgent` com a conta virtual
   `NT SERVICE\ScoutAgent`, início automático atrasado, reinício em falha, e dá a essa
   conta leitura da pasta de dados e escrita só em `logs\`.

Logs do serviço: `C:\ProgramData\Scout\logs\agent.log`.

## Build

Pré-requisito único: Inno Setup 6 (`winget install JRSoftware.InnoSetup`).

```powershell
uv run --group agent-build python -m PyInstaller --noconfirm --clean --onedir --console --name ScoutAgent --hidden-import win32timezone agent/main.py
& "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" /DApiUrl=https://api.seu-dominio.com installer\ScoutAgent.iss
```

Saída: `dist\installer\ScoutAgentSetup-1.0.0.exe`. A URL da API fica embutida no setup;
para testar com a API local use `/DApiUrl=http://127.0.0.1:8000`.

## Roteiro de teste manual (precisa de administrador)

1. Painel: cadastrar servidor Windows → criar agente → gerar código de instalação.
2. Rodar o setup, colar o código. Agente DATABASE: informar o banco.
3. Conferir:
   - `Get-Service ScoutAgent` → `Running`; no painel o agente fica `ONLINE`;
   - `sc.exe qc ScoutAgent` → conta `NT SERVICE\ScoutAgent`, `AUTO_START`;
   - `icacls C:\ProgramData\Scout` → SISTEMA, Administradores e `NT SERVICE\ScoutAgent`;
   - como usuário comum, `type C:\ProgramData\Scout\config.toml` → acesso negado;
   - `C:\ProgramData\Scout\logs\agent.log` com "Heartbeat aceito" e "Métricas ... enviadas".
4. Reiniciar a máquina → serviço sobe sozinho.
5. `Stop-Process -Name ScoutAgent -Force` → serviço volta em ~1 minuto.
6. Desinstalar por "Aplicativos instalados" → serviço e `C:\ProgramData\Scout` somem.
