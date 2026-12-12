; ============================================================
;  亚马逊翻译 —— Windows 安装包（Inno Setup 6）
;
;  用法：
;     ISCC.exe amazontranslator.iss
;     ISCC.exe /DMyAppVer=2.9.0 /DMyAppVerNum=2.9.0.0 amazontranslator.iss   ← CI 用这个注入版本号
;
;  产物：..\dist_installer\AmazonTranslator-Setup-<版本>.exe
;  装到：%LOCALAPPDATA%\Programs\AmazonTranslator\（只装给当前用户，免管理员密码）
;
;  与 ModelLookup 的 modelookup.iss 同源做法（per-user 安装 + 中文界面 + 静默更新友好）。
; ============================================================

; 版本号默认值；CI 用 /D 覆盖，平时本机直接编也会有一份完整可用的包。
; 唯一版本出处仍是 amazon_translator/__init__.py 的 __version__，这里只是编译期注入。
#ifndef MyAppVer
  #define MyAppVer "2.12.19"
#endif
#ifndef MyAppVerNum
  #define MyAppVerNum "2.12.19.0"
#endif

#define AppName     "亚马逊翻译"
#define AppNameFull "亚马逊翻译"
#define AppVer      MyAppVer
#define AppVerNum   MyAppVerNum
#define AppPublisher "BAO"
#define ExeName     "AmazonTranslator.exe"
; CI 里 PyInstaller 的产物会被重命名成带版本号的这个名字（AmazonTranslator-v2.9.0.exe）
; ⚠ 用 + 连接而不是嵌 {#MyAppVer}：#define 里嵌的 {#...} 不会二次展开
#define ReleaseExe  "AmazonTranslator-v" + MyAppVer + ".exe"

[Setup]
AppId={{3D7C41A8-6E52-4B39-9C15-8A2F7B6D5E04}
AppName={#AppNameFull}
AppVersion={#AppVer}
AppVerName={#AppNameFull} v{#AppVer}
AppPublisher={#AppPublisher}
VersionInfoVersion={#AppVerNum}
VersionInfoDescription={#AppNameFull} 安装程序
VersionInfoProductName={#AppNameFull}
VersionInfoProductVersion={#AppVerNum}

; 只装给当前用户，不需要管理员密码（装到别的电脑上最省事）
DefaultDirName={localappdata}\Programs\AmazonTranslator
DefaultGroupName={#AppName}
PrivilegesRequired=lowest

DisableProgramGroupPage=yes
DisableDirPage=auto
AllowNoIcons=yes
CloseApplications=yes
RestartApplications=no

OutputDir=..\dist_installer
OutputBaseFilename=AmazonTranslator-Setup-{#MyAppVer}
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\{#ExeName}
UninstallDisplayName={#AppNameFull} v{#AppVer}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
MinVersion=10.0
; 安装包本身就是简体中文界面
ShowLanguageDialog=no

[Languages]
Name: "chinese"; MessagesFile: "compiler:Default.isl,ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: checkedonce

[Files]
; CI 和本机都构建到 dist\（同一个路径，两边行为一致）
; ⚠ DestName 不能省：release 资产名带版本号（AmazonTranslator-v2.9.0.exe），
;   而装到 {app} 里必须固定叫 AmazonTranslator.exe —— 进程名决定了
;   taskkill /IM AmazonTranslator.exe 能不能杀掉旧实例（自更新静默安装靠它）。
Source: "..\dist\{#ReleaseExe}"; DestDir: "{app}"; DestName: "{#ExeName}"; Flags: ignoreversion

[Icons]
Name: "{group}\亚马逊翻译"; Filename: "{app}\{#ExeName}"; Comment: "亚马逊标题翻译 + 三档关键词提取"
Name: "{group}\卸载 亚马逊翻译"; Filename: "{uninstallexe}"
Name: "{userdesktop}\亚马逊翻译"; Filename: "{app}\{#ExeName}"; Tasks: desktopicon

[Run]
; 装完直接拉起。注意 Parameters 里不要塞 cmd 命令（Inno 不认 \" 转义，
; 会报 Mismatched or misplaced quotes）——需要清理的环境变量在 [Code] 里做。
Filename: "{app}\{#ExeName}"; Description: "立即打开 亚马逊翻译"; \
    Flags: nowait postinstall

[UninstallRun]
Filename: "{cmd}"; Parameters: "/C taskkill /F /IM {#ExeName} >nul 2>&1"; Flags: runhidden; RunOnceId: "KillApp"

[Code]
// PyInstaller 6.22.x 引导器会校验父进程：若环境里残留 _PYI_* 变量，
// 新版 exe 会误判自己是 onefile 子进程，弹 Security validation failure 起不来。
// 自更新链用脏环境拉起 Setup 时会把这些变量传进来，必须在安装器里删光。
// 注意：本段内注释只能用 //，不能用 iss 其他段的 ; 。
// 另外：注释里别写双引号 —— ISPP 预处理整个文件时会把它当字符串定界符。

function SetEnvironmentVariable(lpName: string; lpValue: string): BOOL;
  external 'SetEnvironmentVariableW@kernel32.dll stdcall';

procedure ScrubPyiEnv();
begin
  SetEnvironmentVariable('_MEIPASS2', '');
  SetEnvironmentVariable('_PYI_ARCHIVE_FILE', '');
  SetEnvironmentVariable('_PYI_APPLICATION_HOME_DIR', '');
  SetEnvironmentVariable('_PYI_ONESHOT_PARENT_PID', '');
  SetEnvironmentVariable('_PYI_PARENT_PROCESS_LEVEL', '');
  SetEnvironmentVariable('_PYI_SPLASH_IPC', '');
  SetEnvironmentVariable('_PYI_MODULE_COFFEE', '');
end;

function InitializeSetup(): Boolean;
var
  Res: Integer;
begin
  Result := True;
  ScrubPyiEnv();
  // 装前先强杀旧实例：旧进程没退干净就覆盖 AmazonTranslator.exe 会文件占用，
  // 静默安装（/SILENT /SUPPRESSMSGBOXES）下报错被吞 → 安装悄悄什么都不装。
  // 软件端自更新流程里也有一层，这里是双保险，手动双击安装也吃这层。
  Exec(ExpandConstant('{cmd}'),
       '/C taskkill /F /IM {#ExeName} >nul 2>&1',
       '', SW_HIDE, ewWaitUntilTerminated, Res);
  Sleep(800);   // 等文件句柄释放干净
end;
