; 用已经通过自检的 Windows x64 发布目录构建单个中文安装程序。
#ifndef AppDir
  #error 请使用 /DAppDir=... 指定干净的发布目录
#endif
#define DesktopExe AppDir + "\Jiying.Native.exe"
#define Version GetFileVersion(DesktopExe)
#if Version != GetFileVersion(AppDir + "\engine\JiyingEngine.exe")
  #error 桌面与引擎版本不一致
#endif

[Setup]
AppId=Links2008.Jiying
AppName=即影
AppVersion={#Version}
AppPublisher=Links2008
AppPublisherURL=https://github.com/Links2008/Jiying
AppSupportURL=https://github.com/Links2008/Jiying/issues
AppUpdatesURL=https://github.com/Links2008/Jiying/releases/latest
AppMutex=Local\Jiying.NativeShell.Mutex
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.19041
DefaultDirName={localappdata}\Programs\Jiying\app
DisableDirPage=auto
DisableProgramGroupPage=yes
UsePreviousAppDir=yes
UninstallDisplayName=即影
UninstallDisplayIcon={app}\Jiying.Native.exe
UninstallFilesDir={app}\uninstall
SetupIconFile=..\..\mistdown\jiying.ico
VersionInfoVersion={#Version}
VersionInfoDescription=即影安装程序
VersionInfoProductName=即影
OutputBaseFilename=Jiying-{#Version}-win-x64
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
CloseApplications=no
RestartApplications=no

[Languages]
Name: "zhcn"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式"
Name: "startmenu"; Description: "添加到开始菜单"; GroupDescription: "快捷方式"

[Files]
; 只收集构建目录中的程序及运行库。升级与卸载不递归清理用户目录。
Source: "{#DesktopExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#AppDir}\Assets\*"; DestDir: "{app}\Assets"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#AppDir}\engine\*"; DestDir: "{app}\engine"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#AppDir}\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#AppDir}\第三方说明.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\..\交付说明.txt"; DestDir: "{app}"; DestName: "README.md"; Flags: ignoreversion
Source: "..\..\更新日志.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{userprograms}\即影"; Filename: "{app}\Jiying.Native.exe"; WorkingDir: "{app}"; AppUserModelID: "Jiying.Desktop.Repaired"; Tasks: startmenu
Name: "{userdesktop}\即影"; Filename: "{app}\Jiying.Native.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\Jiying.Native.exe"; WorkingDir: "{app}"; Description: "启动即影"; Flags: nowait postinstall skipifsilent
