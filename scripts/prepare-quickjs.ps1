# 准备 Windows x64 精简版脚本运行时。两份文件均校验成功后才复制到媒体工具目录。
[CmdletBinding()]
param([Parameter(Mandatory)][string]$OutputDir)

$ErrorActionPreference = 'Stop'
$tools = (New-Item -ItemType Directory -Path $OutputDir -Force).FullName
$version = 'v0.19.0'
$files = @(
    @{
        Name = 'qjs.exe'
        Uri = "https://github.com/quickjs-ng/quickjs/releases/download/$version/qjs-windows-x86_64.exe"
        Hash = 'B1315B129FAAB4FD7FA466946289F33446917476E86CBB5AD523124318E6628C'
    },
    @{
        Name = 'QuickJS-ng-LICENSE.txt'
        Uri = "https://raw.githubusercontent.com/quickjs-ng/quickjs/$version/LICENSE"
        Hash = '96F73F9D2A16C21A36B418F06073BE26E7D6D5E7C1BC99756B21A4F2C74EF171'
    }
)
$scratch = Join-Path ([IO.Path]::GetTempPath()) ('jiying-qjs-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $scratch | Out-Null
try {
    foreach ($file in $files) {
        $source = Join-Path $tools $file.Name
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
            $source = Join-Path $scratch $file.Name
            & curl.exe --fail --silent --show-error --location --retry 2 --max-time 60 -o $source $file.Uri
            if ($LASTEXITCODE -ne 0) { throw "下载失败 $($file.Name)" }
        }
        if ((Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash -ne $file.Hash) {
            throw "SHA-256 校验失败 $($file.Name)，请检查文件来源或改用空目录。"
        }
    }
    foreach ($item in Get-ChildItem -LiteralPath $scratch -File) {
        [IO.File]::Copy($item.FullName, (Join-Path $tools $item.Name), $false)
    }
} finally {
    foreach ($file in $files) {
        $temporary = Join-Path $scratch $file.Name
        if (Test-Path -LiteralPath $temporary -PathType Leaf) { Remove-Item -LiteralPath $temporary }
    }
    [IO.Directory]::Delete($scratch)
}
