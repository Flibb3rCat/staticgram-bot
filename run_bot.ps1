# Автозапуск StaticGram-бота на локальном ПК.
# Держит ровно один процесс бота, пишет отдельный лог на каждый запуск
# и перезапускает его, если health-check перестал отвечать (завис event loop).
$ErrorActionPreference = 'SilentlyContinue'

$root   = Split-Path -Parent $MyInvocation.MyCommand.Path
$py     = Join-Path $root 'venv\Scripts\python.exe'
$logDir = Join-Path $root 'logs'
$loopLog = Join-Path $logDir 'loop.log'

New-Item -ItemType Directory -Force $logDir | Out-Null
Set-Location $root
$env:PYTHONUNBUFFERED = '1'

while ($true) {
    $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
    $out   = Join-Path $logDir ("bot_$stamp.out.log")
    $err   = Join-Path $logDir ("bot_$stamp.err.log")

    $p = Start-Process -FilePath $py -ArgumentList 'bot.py' `
        -WorkingDirectory $root -NoNewWindow -PassThru `
        -RedirectStandardOutput $out -RedirectStandardError $err

    $fails = 0
    while (-not $p.HasExited) {
        Start-Sleep -Seconds 15
        if ($p.HasExited) { break }

        $code = (& curl.exe -s -o NUL -w "%{http_code}" --max-time 6 http://127.0.0.1:8080/health 2>$null)
        if ($code -eq '200') {
            $fails = 0
        } else {
            $fails++
            Add-Content -Path $loopLog -Value ("=== $stamp health fail $fails (code=$code) ===")
            if ($fails -ge 4) {
                Add-Content -Path $loopLog -Value ("=== $stamp health dead, restart ===")
                & taskkill.exe /PID $p.Id /T /F | Out-Null
                Start-Sleep -Seconds 2
                break
            }
        }
    }

    $p.WaitForExit(15000) | Out-Null
    Add-Content -Path $loopLog -Value ("=== start $stamp exit=" + $p.ExitCode + " ===")

    # Оставляем только 40 последних логов.
    Get-ChildItem $logDir -Filter 'bot_*.log' |
        Sort-Object LastWriteTime -Descending |
        Select-Object -Skip 40 |
        Remove-Item -Force

    Start-Sleep -Seconds 5
}
