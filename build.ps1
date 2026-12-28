param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$BuildArgs
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# 优先走 uv：无需手动建虚拟环境，依赖按 requirements.txt 自动拉取。
if (Get-Command uv -ErrorAction SilentlyContinue) {
    & uv run --with-requirements requirements.txt python scripts/build.py @BuildArgs
    exit $LASTEXITCODE
}

# 没有 uv 时回退到本地 venv + pip。
$VenvDir = if ($env:VENV_DIR) { $env:VENV_DIR } else { ".venv" }
$PythonBin = if ($env:PYTHON_BIN) { $env:PYTHON_BIN } else { "python" }

if (-not (Test-Path $VenvDir)) {
    Write-Host "[INFO] Creating virtual environment in $VenvDir..."
    & $PythonBin -m venv $VenvDir
}

$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
& $VenvPython -m pip install --quiet --upgrade pip
& $VenvPython -m pip install --quiet -r requirements.txt
& $VenvPython scripts\build.py @BuildArgs
