; 本机办公 Agent 的 Windows 安装包（版本 32，docs/安装到公司电脑.md）。
; 不直接运行：setup\windows\build.py 准备好要装的文件夹之后调用 Inno Setup（ISCC.exe）编译这个文件，要用 Inno Setup 6.3 以上。
; 这个文件要存成带 BOM 的 UTF-8，否则中文会乱。
;
; 做法：
;   · 装到当前用户名下（%LOCALAPPDATA%\Programs\CompanyAgent），不要管理员权限，不问装到哪儿；
;   · 开始菜单和桌面各放一个图标，指向自带的 pythonw.exe（python.org 签过名的原件），不另做一个启动程序；
;   · 安装包旁边有 site.json（本单位的模型地址）就带进去，没有就不带；
;   · 升级、卸载之前先请正在运行的程序退出；聊天记录和设置在 %LOCALAPPDATA%\CompanyAgent，升级和卸载都不动它。

#ifndef AppName
  #define AppName "CompanyAgent"
#endif
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef StageDir
  #define StageDir "..\..\build\win\stage"
#endif
#ifndef OutDir
  #define OutDir "..\..\dist"
#endif
#ifndef OutName
  #define OutName "CompanyAgent-Setup-" + AppVersion
#endif
; 快捷方式里的启动参数，和 build.py 的 LAUNCH 一致。-X utf8：读写文件默认按 UTF-8
#define Launch "-X utf8 -m agent --app"

[Setup]
; AppId 不能改：Windows 靠它认出"这是同一个程序的新版本"，改了就会装出两份
AppId={{5046CA9A-7E43-4C18-B778-486D2661D71A}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
VersionInfoVersion={#AppVersion}
VersionInfoDescription={#AppName} 安装程序
DefaultDirName={localappdata}\Programs\CompanyAgent
; 版本 33：安装位置可以选。第一次安装时出"选择安装位置"这一页（默认还是上面这个位置，不用管理员）；
; 以后升级不再问，装回上次选的地方。选了别的盘也只是程序放在那里，聊天记录和设置一直在 %LOCALAPPDATA%\CompanyAgent。
DisableDirPage=auto
UsePreviousAppDir=yes
AppendDefaultDirName=yes
DirExistsWarning=no
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir={#OutDir}
OutputBaseFilename={#OutName}
SetupIconFile=app.ico
UninstallDisplayIcon={app}\app.ico
UninstallDisplayName={#AppName}
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
LZMAUseSeparateProcess=yes
; 文件时间原样保留：预先编译好的 .pyc 里记着源文件的时间，时间一变 Python 就会在第一次启动时全部重编一遍
TimeStampsInUTC=yes
TimeStampRounding=0
; 正在运行的程序由下面 [Code] 里的 StopRunning 请它退出，不用 Windows 的"关闭应用程序"对话框
CloseApplications=no
RestartApplications=no
ShowLanguageDialog=no
SetupLogging=yes

[Languages]
Name: "zh"; MessagesFile: "ChineseSimplified.isl"

[InstallDelete]
; 升级：先删掉旧版本的程序和依赖（新版本里去掉的文件不会留下来）。app 文件夹里的 site.json 留着
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\app\agent"
Type: filesandordirs; Name: "{app}\app\ui"
Type: filesandordirs; Name: "{app}\app\skills"
Type: filesandordirs; Name: "{app}\app\docs"
Type: filesandordirs; Name: "{app}\app\chrome-extension"
Type: filesandordirs; Name: "{app}\app\examples"

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; 本单位的模型地址：和安装包放在同一个文件夹里的 site.json。没有就跳过（升级时保留上一次装进去的）
Source: "{src}\site.json"; DestDir: "{app}\app"; Flags: external skipifsourcedoesntexist ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\runtime\pythonw.exe"; Parameters: "{#Launch}"; WorkingDir: "{app}\app"; IconFilename: "{app}\app.ico"; Comment: "本机办公 Agent"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\runtime\pythonw.exe"; Parameters: "{#Launch}"; WorkingDir: "{app}\app"; IconFilename: "{app}\app.ico"; Comment: "本机办公 Agent"

[Run]
Filename: "{app}\runtime\pythonw.exe"; Parameters: "{#Launch}"; WorkingDir: "{app}\app"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; 运行时产生的东西（.pyc 等）一起删。数据目录（%LOCALAPPDATA%\CompanyAgent）不在这里，不删
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\app"
Type: dirifempty; Name: "{app}"

[Code]
// 请正在运行的程序退出（它会把自己的窗口和浏览器关好）。没有在运行、或者还没装过，什么都不做。
procedure StopRunning();
var
  rc: Integer;
  py: String;
begin
  py := ExpandConstant('{app}\runtime\pythonw.exe');
  if FileExists(py) and DirExists(ExpandConstant('{app}\app\agent')) then
    Exec(py, '-X utf8 -m agent --stop', ExpandConstant('{app}\app'), SW_HIDE, ewWaitUntilTerminated, rc);
end;

// ---- 安装位置（版本 33） ----
// 是不是以前装过这个程序的文件夹
function IsOurFolder(Dir: String): Boolean;
begin
  Result := DirExists(AddBackslash(Dir) + 'app\agent') or FileExists(AddBackslash(Dir) + 'runtime\pythonw.exe');
end;

function FolderIsEmpty(Dir: String): Boolean;
var
  rec: TFindRec;
begin
  Result := True;
  if FindFirst(AddBackslash(Dir) + '*', rec) then
  try
    repeat
      if (rec.Name <> '.') and (rec.Name <> '..') then
      begin
        Result := False;
        Break;
      end;
    until not FindNext(rec);
  finally
    FindClose(rec);
  end;
end;

// 这个位置写不写得进去（不用管理员权限）。试完不留东西
function CanWriteTo(Dir: String): Boolean;
var
  probe: String;
  made: Boolean;
begin
  made := not DirExists(Dir);
  Result := ForceDirectories(Dir);
  if Result then
  begin
    probe := AddBackslash(Dir) + 'ca-write-test.tmp';
    Result := SaveStringToFile(probe, 'x', False);
    if Result then
      DeleteFile(probe);
  end;
  if made then
    RemoveDir(Dir);
end;

// 在"选择安装位置"这一页点"下一步"：位置不合适就说清楚，留在这一页让用户重选。
// 升级时会清掉安装文件夹里的 app、runtime 等子文件夹，所以不能装进已经放着别的东西的文件夹。
function NextButtonClick(CurPageID: Integer): Boolean;
var
  target: String;
begin
  Result := True;
  if (CurPageID <> wpSelectDir) or WizardSilent() then
    Exit;
  target := WizardDirValue();
  if DirExists(target) and (not IsOurFolder(target)) and (not FolderIsEmpty(target)) then
  begin
    MsgBox('这个文件夹里已经有别的东西了。请选一个空文件夹，或者在后面加一层新的文件夹名（例如 \CompanyAgent）。', mbError, MB_OK);
    Result := False;
    Exit;
  end;
  if not CanWriteTo(target) then
  begin
    MsgBox('这个位置写不进去（多半需要管理员权限）。请换一个位置，例如 D 盘，或者用默认的位置。', mbError, MB_OK);
    Result := False;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopRunning();
  Result := '';
end;

function InitializeUninstall(): Boolean;
begin
  StopRunning();
  Result := True;
end;
