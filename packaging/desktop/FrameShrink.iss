[Setup]
AppId={code:PackageId}
AppName=帧度 FrameShrink
AppVersion={#AppVersion}
AppPublisher=FrameShrink
AppPublisherURL=https://github.com/BCSDL/FrameShrink
AppUpdatesURL=https://github.com/BCSDL/FrameShrink/releases
VersionInfoVersion={#AppVersion}.0
VersionInfoDescription=帧度 FrameShrink 离线安装程序
DefaultDirName={localappdata}\Programs\FrameShrink
DefaultGroupName=FrameShrink
PrivilegesRequired=lowest
SetupArchitecture=x64
ArchitecturesAllowed=x64os
MinVersion=10.0.19045
DisableDirPage=no
DisableProgramGroupPage=yes
DisableWelcomePage=no
UsePreviousAppDir=yes
UsePreviousTasks=yes
UninstallDisplayIcon={app}\FrameShrink.exe
UninstallDisplayName=帧度 FrameShrink
CreateUninstallRegKey=not Isolated
AppMutex=Local\FrameShrink.Installed
SetupMutex=Local\FrameShrink.Setup
CloseApplications=no
RestartApplications=no
WizardStyle=modern
ShowLanguageDialog=no
UsePreviousLanguage=no
SetupIconFile={#IconPath}
OutputDir={#OutDir}
OutputBaseFilename=FrameShrink-{#AppVersion}-Windows-Setup
Compression=lzma2/fast
SolidCompression=yes
DiskSpanning=no

[Languages]
Name: "zhCN"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Messages]
WelcomeLabel2=将为当前用户安装 [name/ver]，已包含 Python、Qt 和 FFmpeg，安装过程无需联网。%n%n升级前，请先完成任务或确认断点已保存，然后退出帧度。升级将保留原有偏好设置、任务记录和视频。%n%n单击“下一步”继续。

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; Flags: checkedonce

[Files]
Source: "{#Payload}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#Marker}"; DestDir: "{app}"; DestName: ".frameshrink-installed"; Flags: ignoreversion; AfterInstall: VerifyInstalled

[Icons]
Name: "{userprograms}\FrameShrink"; Filename: "{app}\FrameShrink.exe"; WorkingDir: "{app}"; Check: not Isolated
Name: "{userdesktop}\帧度 FrameShrink"; Filename: "{app}\FrameShrink.exe"; WorkingDir: "{app}"; Tasks: desktopicon; Check: not Isolated

[Run]
Filename: "{app}\FrameShrink.exe"; Description: "启动帧度"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent

[Code]
function Isolated: Boolean;
begin
  Result := ExpandConstant('{param:FRAMECHECK|0}') = '1';
end;

function PackageId(Param: String): String;
begin
  if Isolated then
    Result := 'FrameShrink.IsolatedCheck'
  else
    Result := 'FrameShrink.Desktop';
end;

procedure VerifyInstalled;
var
  Code: Integer;
begin
  if FileExists(ExpandConstant('{app}\_internal\bin\ffmpeg.exe')) then begin
    if not Exec(ExpandConstant('{app}\FrameShrink.exe'), '--verify-update', ExpandConstant('{app}'),
        SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) then
      RaiseException('帧度启动自检未通过，停止安装。');
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Here: String;
  Previous: AnsiString;
  OldVersion, NewVersion: Int64;
begin
  Result := '';
  Here := ExpandConstant('{app}');
  if CheckForMutexes('Local\FrameShrink.Installed') then begin
    Result := '帧度仍在运行。请完成任务并退出应用后重试。';
    Exit;
  end;
  if FileExists(Here + '\FrameShrink.exe') and
     not FileExists(Here + '\.frameshrink-installed') then begin
    Result := '该目录已有便携版或其他程序。请选择一个新文件夹，原来的文件将保留。';
    Exit;
  end;
  if LoadStringFromFile(Here + '\.frameshrink-installed', Previous) then
    if StrToVersion(Trim(String(Previous)), OldVersion) and
       StrToVersion('{#AppVersion}', NewVersion) and (ComparePackedVersion(OldVersion, NewVersion) > 0) then
      Result := '这里已经安装更新的帧度，请选择其他目录或下载新版本。';
end;
