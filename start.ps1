$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Port = 8766
$Url = "http://127.0.0.1:$Port"
$VenvDir = Join-Path $ProjectRoot ".venv"
$PythonExe = Join-Path $VenvDir "Scripts\python.exe"
$DepsStamp = Join-Path $VenvDir ".deps-installed"

Set-Location $ProjectRoot

$listener = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($listener) {
  Write-Host "[run] Wealth Freedom Guide is already running at $Url"
  Start-Process $Url
  return
}

if (!(Test-Path -LiteralPath $PythonExe)) {
  Write-Host "[setup] creating virtual environment..."
  python -m venv $VenvDir
}

if (!(Test-Path -LiteralPath $DepsStamp)) {
  Write-Host "[setup] installing Python dependencies..."
  & $PythonExe -m pip install --upgrade pip
  & $PythonExe -m pip install -r (Join-Path $ProjectRoot "backend\requirements.txt")
  New-Item -ItemType File -Path $DepsStamp -Force | Out-Null
}

Write-Host "[run] starting on $Url"
Start-Process $Url
& $PythonExe -m uvicorn backend.main:app --host 127.0.0.1 --port $Port
