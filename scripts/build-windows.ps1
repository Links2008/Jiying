# 打包 Windows 自包含候选，工具路径由调用方提供。
[CmdletBinding()]
param(
    [string]$DotNet = 'dotnet',
    [string]$Python = 'python',
    [Parameter(Mandatory)][string]$MediaBin,
    [Parameter(Mandatory)][string]$OutputDir,
    [switch]$RunSmokeCheck
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$backend = Join-Path $repo 'video-subtitler'
$symbolSource = Join-Path $repo 'mistdown/native-shell'
$project = Join-Path $repo 'mistdown/native-shell/Jiying.Desktop/Jiying.Desktop.csproj'
$env:DOTNET_GENERATE_ASPNET_CERTIFICATE = 'false'
. (Join-Path $PSScriptRoot 'dotnet-sdk.ps1')
$DotNet = Resolve-JiyingDotNet $DotNet $repo
$Python = (Get-Command $Python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$version = (Get-Content -LiteralPath (Join-Path $backend 'app/VERSION') -Raw -Encoding UTF8).Trim()
$MediaBin = (Resolve-Path -LiteralPath $MediaBin).Path
$OutputDir = (New-Item -ItemType Directory -Path $OutputDir -Force).FullName
$publish = Join-Path $OutputDir 'app'
if (Test-Path -LiteralPath $publish) { throw '请使用新的输出目录，以免旧文件混入包内。' }
$env:JIYING_MEDIA_BIN = $MediaBin
$env:PYTHONUTF8 = '1'
$env:DOTNET_NOLOGO = '1'
$env:PYINSTALLER_CONFIG_DIR = Join-Path $OutputDir 'pyinstaller-cache'
$env:JIYING_SQLITE_DLL = (& $Python (Join-Path $repo 'scripts/prepare-sqlite.py') (Join-Path $OutputDir 'dependencies'))
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $env:JIYING_SQLITE_DLL -PathType Leaf)) {
    throw 'SQLite 依赖未通过校验。'
}

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program 执行失败，退出码 $LASTEXITCODE" }
}

Push-Location -LiteralPath $repo
try {
    Invoke-Checked $Python @('-m','PyInstaller',(Join-Path $backend 'JiyingEngine.spec'),'--noconfirm',
        '--distpath',(Join-Path $OutputDir 'frozen'),'--workpath',(Join-Path $OutputDir 'pyinstaller'))
    $engine = Join-Path $OutputDir 'frozen/JiyingEngine'
    $engineVersion = (Get-Content -LiteralPath (Join-Path $engine '_internal/app/VERSION') -Raw -Encoding UTF8).Trim()
    if ($engineVersion -ne $version) { throw '冻结引擎版本与源码不符。' }
    Invoke-Checked $DotNet @('publish',$project,'-c','Release','-r','win-x64','--self-contained','true',
        "-p:JiyingEngineDir=$engine",'-p:CopyOutputSymbolsToPublishDirectory=false','--nologo','-o',$publish)
} finally { Pop-Location }

$desktop = Join-Path $publish 'Jiying.Native.exe'
if ((Get-Item -LiteralPath $desktop).VersionInfo.FileVersion -ne $version) {
    throw '桌面程序版本与源码不符。'
}
$frozenEngine = Join-Path $publish 'engine/JiyingEngine.exe'
if (-not (Test-Path -LiteralPath $frozenEngine -PathType Leaf) -or
    (Get-Item -LiteralPath $frozenEngine).VersionInfo.FileVersion -ne $version) {
    throw '发布目录缺少配对引擎或引擎文件版本不符。'
}
# 校验冻结引擎必备 VC++ 运行库与外部媒体工具，避免在干净电脑上启动缺失 DLL。
$internalDir = Join-Path $publish 'engine/_internal'
foreach ($dll in @('vcruntime140.dll', 'vcruntime140_1.dll', 'msvcp140.dll')) {
    if (-not (Test-Path -LiteralPath (Join-Path $internalDir $dll) -PathType Leaf)) {
        throw "冻结引擎缺少运行库 $dll，请检查构建环境 VC++ 运行库或 PyInstaller 配置。"
    }
}
$mediaOutDir = Join-Path $internalDir 'bin'
foreach ($tool in @('ffmpeg.exe', 'ffprobe.exe', 'aria2c.exe')) {
    if (-not (Test-Path -LiteralPath (Join-Path $mediaOutDir $tool) -PathType Leaf)) {
        throw "冻结引擎缺少媒体工具 $tool。"
    }
}
if (-not (Test-Path -LiteralPath (Join-Path $mediaOutDir 'qjs.exe') -PathType Leaf) -and
    -not (Test-Path -LiteralPath (Join-Path $mediaOutDir 'deno.exe') -PathType Leaf)) {
    throw '冻结引擎缺少 JS 运行时（qjs.exe 或 deno.exe）。'
}
$quickJs = Join-Path $mediaOutDir 'qjs.exe'
if (Test-Path -LiteralPath $quickJs -PathType Leaf) {
    Invoke-Checked $Python @((Join-Path $repo 'scripts/prepare-quickjs-utf8.py'), $quickJs)
}
if ($env:JIYING_BUNDLE_CUDA -ne '1') {
    foreach ($name in @('runtime.json', 'download.json', 'NVIDIA-cublas-LICENSE.txt')) {
        if (-not (Test-Path -LiteralPath (Join-Path $mediaOutDir "cuda/$name") -PathType Leaf)) {
            throw "按需下载显卡组件所需的文件缺失 $name"
        }
    }
}
if ($RunSmokeCheck) {
    $smokeState = Join-Path $OutputDir 'smoke-state'
    Invoke-Checked $Python @((Join-Path $repo 'scripts/check-frozen-engine.py'), $frozenEngine, $smokeState)
}
foreach ($name in @('LICENSE', '第三方说明.md')) {
    Copy-Item -LiteralPath (Join-Path $repo $name) -Destination $publish
}
$debugFiles = @(Get-ChildItem -LiteralPath $publish -Recurse -File -Filter '*.pdb')
$symbols = (New-Item -ItemType Directory -Path (Join-Path $OutputDir 'symbols') -Force).FullName
foreach ($doc in Get-ChildItem -LiteralPath $publish -File -Filter 'Microsoft.Web.WebView2.*.xml') {
    Move-Item -LiteralPath $doc.FullName -Destination $symbols
}
if ($debugFiles.Count -gt 0) {
    foreach ($file in $debugFiles) {
        $relative = $file.FullName.Substring($publish.TrimEnd('\','/').Length + 1)
        $target = Join-Path $symbols $relative
        New-Item -ItemType Directory -Path (Split-Path $target -Parent) -Force | Out-Null
        Move-Item -LiteralPath $file.FullName -Destination $target
    }
}
foreach ($file in @(
    'Jiying.Core/bin/Release/net10.0/Jiying.Core.pdb',
    'Jiying.Desktop/bin/Release/net10.0-windows10.0.19041.0/win-x64/Jiying.Native.pdb'
)) {
    Copy-Item -LiteralPath (Join-Path $symbolSource $file) -Destination $symbols -Force
}
# 输出分模块包体体积汇总，便于发版与防膨胀巡检
$allFiles = @(Get-ChildItem -LiteralPath $publish -Recurse -File)
$totalMb = [math]::Round((($allFiles | Measure-Object Length -Sum).Sum / 1MB), 2)
$desktopMb = [math]::Round(((Get-Item -LiteralPath $desktop).Length / 1MB), 2)
$binDir = Join-Path $publish 'engine/_internal/bin'
$mediaMb = if (Test-Path -LiteralPath $binDir) {
    [math]::Round(((Get-ChildItem -LiteralPath $binDir -Recurse -File | Measure-Object Length -Sum).Sum / 1MB), 2)
} else { 0 }
$engineMb = [math]::Round(((Get-ChildItem -LiteralPath (Join-Path $publish 'engine') -Recurse -File | Measure-Object Length -Sum).Sum / 1MB), 2)
Write-Output "即影 $version Windows 包 $publish"
Write-Output ("体积汇总：总计 {0:N2} MiB（桌面 {1:N2} MiB / 引擎不含工具 {2:N2} MiB / 媒体工具 {3:N2} MiB，共 {4} 文件）" -f `
    $totalMb, $desktopMb, ($engineMb - $mediaMb), $mediaMb, $allFiles.Count)
