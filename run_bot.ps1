# Автозапуск StaticGram-бота на локальном ПК.
# Держит ровно один процесс бота и перезапускает его при падении.
$ErrorActionPreference = 'SilentlyContinue'

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$py   = Join-Path $root 'venv\Scripts\python.exe'
$log  = Join-Path $root 'logs\bot.out.log'
$err  = Join-Path $root 'logs\bot.err.log'

New-Item -ItemType Directory -Force (Join-Path $root 'logs') | Out-Null
Set-Location $root

while ($true) {
    $start = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    Add-Content -Path $err -Value "=== start $start ==="
    & $py bot.py 1>> $log 2>> $err
    $code = $LASTEXITCODE
    $stop = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    Add-Content -Path $err -Value "=== exit $stop code=$code, restart in 5s ==="
    Start-Sleep -Seconds 5
}
