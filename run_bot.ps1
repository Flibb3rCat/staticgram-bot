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

function Test-Health {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8080/health' -TimeoutSec 6
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}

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

        $ok = Test-Health
        if (-not $ok) {
            # Повторная проверка через 2 секунды: одиночный сбой сети
            # не должен считаться зависанием.
            Start-Sleep -Seconds 2
            $ok = Test-Health
        }
        if ($ok) {
            $fails = 0
        } else {
            $fails++
            Add-Content -Path $loopLog -Value ("=== $stamp health fail $fails ===")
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
