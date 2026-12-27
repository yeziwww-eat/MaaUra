$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$exe = Join-Path $root 'MaaUra.exe'
$icon = Join-Path $root '.runtime\tmp\maaura_build.ico'
$source = Join-Path $PSScriptRoot 'launcher\MaaUra.cs'
$original = $env:PYTHONPATH
if (!(Test-Path -LiteralPath $csc)) { throw "Compiler missing: $csc" }
try {
    $env:PYTHONPATH = "$root\src;$root\py_libs;$original"
    python -B -c 'import sys; from pathlib import Path; from maaura.desktop.dialogs import ensure_app_icon; ensure_app_icon(Path(sys.argv[1]))' $icon
    if ($LASTEXITCODE -ne 0) { throw 'Icon generation failed' }
    & $csc /nologo /codepage:65001 /target:winexe /optimize+ /reference:System.Windows.Forms.dll "/win32icon:$icon" "/out:$exe" $source
    if ($LASTEXITCODE -ne 0) { throw 'Compilation failed' }
    # 若工作区目录带 Low Mandatory Level（例如 DSH 沙箱工作区 ACL），继承到 .exe 会导致 Windows
    # 以 Low IL 启动子进程，进而被 UIPI 拒绝 Shell_NotifyIconW (error=5) 而静默闪退。
    & icacls $exe /setintegritylevel Medium | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Failed to set Medium integrity level on MaaUra.exe' }
    $size = (Get-Item -LiteralPath $exe).Length
    if ($size -lt 1024 -or $size -gt 20KB) { throw "Unexpected launcher size: $size" }
    Write-Output "Built MaaUra.exe ($size bytes)"
} finally {
    $env:PYTHONPATH = $original
    if ((Test-Path -LiteralPath $icon) -and ((Resolve-Path -LiteralPath $icon).Path -eq "$root\.runtime\tmp\maaura_build.ico")) {
        Remove-Item -LiteralPath $icon
    }
}
