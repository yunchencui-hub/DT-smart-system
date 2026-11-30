# Robin's data collector: starts the broker and the laptop program, and restarts them if they stop.
#
#   Double-click start_robin.cmd (or let Windows start it at login, see docs/06 section 2).
#   Leave the window open (minimise it). Close it or press Ctrl+C to stop collecting.
#
# Every start, stop and restart is also written to backend\data\logbook\<device>\logbook.txt by the program itself.
$ErrorActionPreference = "Continue"
$repo     = Split-Path -Parent $MyInvocation.MyCommand.Path
$backend  = Join-Path $repo "backend"
$python   = Join-Path $backend ".venv\Scripts\python.exe"
$brokerCf = Join-Path $repo "broker\mosquitto.conf"
$mosq     = (Get-Command mosquitto -ErrorAction SilentlyContinue).Source
if (-not $mosq) { $mosq = "C:\Program Files\Mosquitto\mosquitto.exe" }
$host.UI.RawUI.WindowTitle = "Robin data collector (leave open)"

function Say($text) { Write-Host ("{0}  {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $text) }

if (-not (Test-Path $python)) { Say "No Python venv at $python (see docs/05 B)."; Read-Host "Press Enter"; exit 1 }

while ($true) {
    # 1. The broker (post office). Started once; if it ever dies, the next round starts it again.
    if (-not (Get-Process mosquitto -ErrorAction SilentlyContinue)) {
        Say "starting Mosquitto"
        Start-Process -FilePath $mosq -ArgumentList "-c `"$brokerCf`"" `
            -WorkingDirectory (Join-Path $repo "broker") -WindowStyle Minimized
        Start-Sleep -Seconds 2
    }
    # 2. The laptop program: ingest (database + logbook) and brain (reminders, alerts) together.
    #    Never two at once: a second copy would store every reading twice.
    $running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -match "-m robin (run|ingest)" }
    if ($running) {
        Say "Robin's program is already running (PID $($running[0].ProcessId)). Waiting for it to stop..."
        Wait-Process -Id $running[0].ProcessId -ErrorAction SilentlyContinue
        continue
    }
    Say "starting python -m robin run"
    Push-Location $backend
    & $python -m robin run
    $code = $LASTEXITCODE
    Pop-Location
    Say "Robin's program stopped (exit code $code). Restarting in 10 s. Close this window to stop collecting."
    Start-Sleep -Seconds 10
}
