# Runs ONE worker cycle (python -m insta_web worker --once) for Windows Task Scheduler and
# writes its output to logs\worker-<timestamp>-stdout.log / -stderr.log (logs\ is git-ignored).
# The worker's own log lines go to stderr; the cycle summary goes to stdout.
# Exit code = the worker's exit code (0 = cycle completed or another worker already running).
# Logs older than 30 days are removed.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$logs = Join-Path $root 'logs'
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$ts = Get-Date -Format 'yyyyMMdd-HHmmss'
$out = Join-Path $logs "worker-$ts-stdout.log"
$err = Join-Path $logs "worker-$ts-stderr.log"
$py = Join-Path $root '.venv\Scripts\python.exe'

$p = Start-Process -FilePath $py -ArgumentList @('-m', 'insta_web', 'worker', '--once') `
    -WorkingDirectory $root -RedirectStandardOutput $out -RedirectStandardError $err `
    -NoNewWindow -PassThru
$null = $p.Handle   # keep the handle so ExitCode is available after exit
$p.WaitForExit()
$code = $p.ExitCode

if ((Test-Path $err) -and (Get-Item $err).Length -eq 0) { Remove-Item $err }
Get-ChildItem -Path $logs -Filter 'worker-*.log' |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -ErrorAction SilentlyContinue
exit $code
