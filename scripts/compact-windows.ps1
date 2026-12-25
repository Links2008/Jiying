# 可选的本机磁盘压缩。只处理独立安装目录中随引擎提供的大型二进制文件。
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)][string]$AppDir,
    [switch]$Undo
)

$ErrorActionPreference = 'Stop'
$compact = Join-Path $env:SystemRoot 'System32/compact.exe'
$root = Get-Item -LiteralPath $AppDir
if (-not $root.PSIsContainer -or $root.PSProvider.Name -ne 'FileSystem' -or
    ([IO.DriveInfo]::new($root.PSDrive.Root)).DriveFormat -ne 'NTFS') {
    throw '此操作需要本地 NTFS 安装目录。'
}
foreach ($part in @('.', 'engine', 'engine/_internal')) {
    $folder = Get-Item -LiteralPath (Join-Path $root.FullName $part)
    if ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw '不处理目录链接。' }
}
foreach ($name in @('Jiying.Native.exe', 'engine/JiyingEngine.exe', 'engine/_internal/app/VERSION')) {
    if (-not (Test-Path -LiteralPath (Join-Path $root.FullName $name) -PathType Leaf)) {
        throw "请指定完整的即影程序目录，缺少 $name"
    }
}
$internal = Join-Path $root.FullName 'engine/_internal'
$files = @(Get-ChildItem -LiteralPath $internal -File -Recurse | Where-Object {
    $_.Extension -in '.dll', '.pyd', '.exe' -and $_.Length -ge 512KB -and
    -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)
})
if (-not $files.Count) { throw '找不到可处理的引擎组件。' }
$action = if ($Undo) { '还原二进制文件' } else { '压缩二进制文件' }
if (-not $PSCmdlet.ShouldProcess($internal, "$action $($files.Count) 个")) { return }
$options = if ($Undo) { @('/U', '/EXE') } else { @('/C', '/EXE:XPRESS8K') }
$paths = $files.FullName
$before = Get-FileHash -LiteralPath $paths -Algorithm SHA256
& $compact @options /Q @paths
$code = $LASTEXITCODE
$after = Get-FileHash -LiteralPath $paths -Algorithm SHA256
if (Compare-Object $before $after -Property Path, Hash) { throw '处理后文件校验失败，请从原始压缩包重新解压。' }
if ($code -ne 0) { throw "Windows 无法处理部分文件，退出码为 $code。文件内容校验通过。" }
Write-Output "$action 完成，已校验 $($files.Count) 个文件。"
