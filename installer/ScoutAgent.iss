; Instalador gráfico do Scout Agent (Inno Setup 6).
;
; Build (depois de gerar dist\ScoutAgent com o PyInstaller):
;   iscc /DApiUrl=https://api.seu-dominio.com installer\ScoutAgent.iss
;
; Esta camada só mostra telas e chama o ScoutAgent.exe; a lógica (ativação,
; DPAPI, permissões, serviço) está em agent\installer.py, coberta por testes.
; Segredos (código, senha do banco) vão por arquivo na pasta temporária
; privada do setup ({tmp}), nunca pela linha de comando.

#ifndef ApiUrl
  #error Informe a URL da API: iscc /DApiUrl=https://api.seu-dominio.com installer\ScoutAgent.iss
#endif

#define AppName "Scout Agent"
#define AppVersion "1.0.0"
#define AgentExe "ScoutAgent.exe"

[Setup]
AppId={{6F1D5B2E-3C47-4E8A-9B0D-5A2C8E7F4B13}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=Scout
DefaultDirName={autopf}\Scout Agent
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist\installer
OutputBaseFilename=ScoutAgentSetup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName={#AppName}
; O serviço é parado pelo próprio script (PrepareToInstall).
CloseApplications=no

[Languages]
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Files]
Source: "..\dist\ScoutAgent\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[UninstallRun]
Filename: "{app}\{#AgentExe}"; Parameters: "service-uninstall"; Flags: runhidden waituntilterminated; RunOnceId: "RemoveScoutAgentService"

[UninstallDelete]
; Configuração, token cifrado e logs.
Type: filesandordirs; Name: "{commonappdata}\Scout"

[Code]
var
  CodePage: TInputQueryWizardPage;
  DatabasePage: TInputQueryWizardPage;
  SslCheck: TNewCheckBox;
  AgentType: String;
  Activated: Boolean;
  DatabaseConfigured: Boolean;
  ServiceInstalled: Boolean;

procedure InitializeWizard;
begin
  { Páginas depois da cópia dos arquivos: a ativação usa o ScoutAgent.exe instalado. }
  CodePage := CreateInputQueryPage(wpInstalling,
    'Ativação', 'Informe o código de instalação',
    'No painel do Scout, abra o servidor, crie o agente e clique em "Gerar código de instalação". ' +
    'O código vale por 30 minutos e só pode ser usado uma vez.');
  CodePage.Add('Código de instalação:', True);

  DatabasePage := CreateInputQueryPage(CodePage.ID,
    'Banco de dados', 'Conexão do banco monitorado (PostgreSQL)',
    'Use um usuário só de monitoramento com o papel pg_monitor. ' +
    'A senha fica cifrada nesta máquina e nunca é enviada ao Scout.');
  DatabasePage.Add('Servidor do banco:', False);
  DatabasePage.Add('Porta:', False);
  DatabasePage.Add('Nome do banco:', False);
  DatabasePage.Add('Usuário:', False);
  DatabasePage.Add('Senha:', True);
  DatabasePage.Values[0] := '127.0.0.1';
  DatabasePage.Values[1] := '5432';

  SslCheck := TNewCheckBox.Create(DatabasePage);
  SslCheck.Parent := DatabasePage.Surface;
  SslCheck.Top := DatabasePage.Edits[4].Top + DatabasePage.Edits[4].Height + ScaleY(12);
  SslCheck.Width := DatabasePage.SurfaceWidth;
  SslCheck.Caption := 'Usar SSL (recomendado quando o banco está em outra máquina)';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  { Atualização: o serviço em execução trava os arquivos. net stop espera parar. }
  Exec(ExpandConstant('{sys}\net.exe'), 'stop ScoutAgent', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Result := '';
end;

function JsonEscape(Value: String): String;
begin
  Result := Value;
  StringChangeEx(Result, '\', '\\', True);
  StringChangeEx(Result, '"', '\"', True);
  StringChangeEx(Result, #13, '\r', True);
  StringChangeEx(Result, #10, '\n', True);
  StringChangeEx(Result, #9, '\t', True);
end;

function WriteSecretFile(FileName: String; Content: String): Boolean;
var
  Lines: TArrayOfString;
begin
  SetArrayLength(Lines, 1);
  Lines[0] := Content;
  Result := SaveStringsToUTF8File(FileName, Lines, False);
end;

{ Executa um subcomando do ScoutAgent.exe e lê o resultado (linha 1: OK/ERRO, linha 2: detalhe). }
function RunAgentTool(Params: String; var Detail: String): Boolean;
var
  ResultFile, Status: String;
  Lines: TArrayOfString;
  ResultCode: Integer;
begin
  Result := False;
  Detail := 'O ScoutAgent.exe não retornou resultado.';
  ResultFile := ExpandConstant('{tmp}\scout-result.txt');
  DeleteFile(ResultFile);

  if not Exec(ExpandConstant('{app}\{#AgentExe}'), Params + ' --result-file "' + ResultFile + '"',
              '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    Detail := 'Não foi possível executar o ScoutAgent.exe: ' + SysErrorMessage(ResultCode);
    Exit;
  end;

  if LoadStringsFromFile(ResultFile, Lines) and (GetArrayLength(Lines) >= 2) then
  begin
    Status := Lines[0];
    { Remove o BOM do UTF-8, se vier junto. }
    if (Length(Status) > 0) and (Ord(Status[1]) = $FEFF) then
      Delete(Status, 1, 1);
    Detail := Lines[1];
    Result := (Status = 'OK') and (ResultCode = 0);
  end;
  DeleteFile(ResultFile);
end;

function InstallService: Boolean;
var
  Detail: String;
begin
  Result := RunAgentTool('service-install', Detail);
  if Result then
    ServiceInstalled := True
  else
    MsgBox('Não foi possível instalar o serviço:' + #13#10 + Detail, mbError, MB_OK);
end;

function ActivateAgent: Boolean;
var
  Code, CodeFile, Detail: String;
begin
  Result := False;
  Code := Trim(CodePage.Values[0]);
  if Code = '' then
  begin
    MsgBox('Informe o código de instalação.', mbError, MB_OK);
    Exit;
  end;

  CodeFile := ExpandConstant('{tmp}\scout-code.txt');
  if not WriteSecretFile(CodeFile, Code) then
  begin
    MsgBox('Não foi possível preparar a ativação.', mbError, MB_OK);
    Exit;
  end;

  { O ScoutAgent.exe lê e apaga o arquivo do código. }
  Result := RunAgentTool('activate --api-url "{#ApiUrl}" --code-file "' + CodeFile + '"', Detail);
  DeleteFile(CodeFile);

  if not Result then
  begin
    MsgBox('A ativação falhou:' + #13#10 + Detail, mbError, MB_OK);
    Exit;
  end;

  AgentType := Detail;
  Activated := True;
  CodePage.Values[0] := '';

  { Agente de infraestrutura não precisa de banco: instala o serviço já. }
  if AgentType <> 'DATABASE' then
    Result := InstallService;
end;

function ConfigureDatabase: Boolean;
var
  InputFile, Json, Ssl, Detail: String;
begin
  if SslCheck.Checked then Ssl := 'true' else Ssl := 'false';
  Json := '{"engine":"POSTGRESQL"' +
    ',"host":"' + JsonEscape(Trim(DatabasePage.Values[0])) + '"' +
    ',"port":"' + JsonEscape(Trim(DatabasePage.Values[1])) + '"' +
    ',"name":"' + JsonEscape(Trim(DatabasePage.Values[2])) + '"' +
    ',"user":"' + JsonEscape(Trim(DatabasePage.Values[3])) + '"' +
    ',"password":"' + JsonEscape(DatabasePage.Values[4]) + '"' +
    ',"ssl":' + Ssl + '}';

  InputFile := ExpandConstant('{tmp}\scout-database.json');
  Result := WriteSecretFile(InputFile, Json);
  if Result then
    Result := RunAgentTool('configure-database --input-file "' + InputFile + '"', Detail);
  DeleteFile(InputFile);

  if not Result then
  begin
    MsgBox('Não foi possível usar este banco:' + #13#10 + Detail, mbError, MB_OK);
    Exit;
  end;

  DatabasePage.Values[4] := '';
  DatabaseConfigured := True;
  Result := InstallService;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  { Código já consumido: voltar e ativar de novo falharia. }
  if PageID = CodePage.ID then
    Result := Activated;
  if PageID = DatabasePage.ID then
    Result := (not Activated) or (AgentType <> 'DATABASE') or ServiceInstalled;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = CodePage.ID then
  begin
    { Já ativado e só o serviço falhou: tenta só o serviço de novo. }
    if not Activated then
      Result := ActivateAgent
    else if AgentType <> 'DATABASE' then
      Result := InstallService;
  end
  else if CurPageID = DatabasePage.ID then
  begin
    if not DatabaseConfigured then
      Result := ConfigureDatabase
    else
      Result := InstallService;
  end;
end;
