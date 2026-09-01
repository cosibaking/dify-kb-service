# dify-kb-service 运维脚本的 Windows 入口（PowerShell 5.1 / 7+）。
#
# 真正的实现全在 scripts\kb.py（纯标准库，跨平台），这里只负责"找到能用的 Python 3"
# 并把参数原样转发，从而保证三个操作系统共享同一份逻辑。
#
#   .\scripts\kb.ps1 check
#   .\scripts\kb.ps1 deploy
#
# 首次执行若被脚本策略拦住：
#   Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force

[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [object[]]$Arguments
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$target = Join-Path $scriptDir 'kb.py'

function Find-KbPython {
    if ($env:KB_PYTHON -and (Get-Command $env:KB_PYTHON -ErrorAction SilentlyContinue)) {
        return $env:KB_PYTHON
    }
    if ($env:VIRTUAL_ENV) {
        $p = Join-Path $env:VIRTUAL_ENV 'Scripts\python.exe'
        if (Test-Path -LiteralPath $p) { return $p }
    }
    if ($env:CONDA_PREFIX) {
        $p = Join-Path $env:CONDA_PREFIX 'python.exe'
        if (Test-Path -LiteralPath $p) { return $p }
    }
    # Windows 上 py 启动器最可靠；python3 常常是微软商店的占位程序
    $candidates = @()
    if (Get-Command py -ErrorAction SilentlyContinue) { $candidates += 'py' }
    if (Get-Command python -ErrorAction SilentlyContinue) { $candidates += 'python' }
    foreach ($c in $candidates) {
        $probe = @()
        if ($c -eq 'py') { $probe = @('-3') }
        $null = & $c @probe -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>$null
        if ($LASTEXITCODE -eq 0) { return $c }
    }
    return $null
}

$rc = 127

if (-not (Test-Path -LiteralPath $target)) {
    Write-Host "[FAIL] 找不到 $target" -ForegroundColor Red
    exit $rc
}

$python = Find-KbPython
if (-not $python) {
    Write-Host '[FAIL] 未找到 Python 3.9+ 解释器。' -ForegroundColor Red
    Write-Host '       winget install Python.Python.3.12' -ForegroundColor Yellow
    Write-Host '       装完重开一次终端（让 PATH 生效）再试。' -ForegroundColor Yellow
    exit $rc
}

# 脚本输出含中文：统一切到 UTF-8，避免在 GBK 控制台上变成乱码。
$prevEncoding = $null
try {
    $prevEncoding = [Console]::OutputEncoding
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} catch {
    $prevEncoding = $null
}
$env:PYTHONUTF8 = '1'
$OutputEncoding = [System.Text.Encoding]::UTF8

$launch = @()
if ($python -eq 'py') { $launch += '-3' }
$launch += $target

try {
    if ($Arguments) {
        & $python @launch @Arguments
    } else {
        & $python @launch
    }
    $rc = $LASTEXITCODE
} finally {
    if ($null -ne $prevEncoding) {
        try { [Console]::OutputEncoding = $prevEncoding } catch { $null = $true }
    }
}

exit $rc
