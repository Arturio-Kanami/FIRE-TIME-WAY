$ErrorActionPreference = "SilentlyContinue"

$Port = 8766
$listeners = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $Port -State Listen

if (!$listeners) {
  Write-Host "[stop] no server is listening on http://127.0.0.1:$Port"
  return
}

$pids = $listeners | Select-Object -ExpandProperty OwningProcess -Unique
foreach ($pidToStop in $pids) {
  Write-Host "[stop] stopping process $pidToStop"
  Stop-Process -Id $pidToStop -Force
}
