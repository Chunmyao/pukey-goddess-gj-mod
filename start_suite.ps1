param(
    [int]$GamePort = 8767,
    [int]$SpectatorPort = 8780,
    [int]$GatewayPort = 8781,
    [int]$Players = 1,
    [string]$IpcDir = "",
    [switch]$Mock,
    [ValidateSet("duel", "search")]
    [string]$Scenario = "duel",
    [switch]$StrictIsolation,
    [string]$RecordJsonl = "",
    [switch]$NoBrowser,
    [switch]$NoGateway
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Py = Join-Path $Root "..\gamejack-protocol\.venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    $Py = "python"
}
$GatewayScript = Join-Path $Root "..\gamejack-protocol\mcp_http_gateway.py"
$ServerScript = Join-Path $Root "pukey_gj_server.py"
$SpectatorScript = Join-Path $Root "pukey_spectator_web.py"

$GameWsUri = "ws://127.0.0.1:$GamePort"
$SpecUrl = "http://127.0.0.1:$SpectatorPort"
$ThoughtUrl = "$SpecUrl/thought"
$DirUrl = "$SpecUrl/directives"
$TokenFile = Join-Path $Root "mcp_token.txt"
$LogFile = Join-Path $Root "mcp_gateway.log"

Write-Host "=== PUKEY GODDESS GameJack Suite ===" -ForegroundColor Cyan
Write-Host "Python      : $Py"
Write-Host "GameJack WS : $GameWsUri ($(if ($Mock) { "MOCK: $Scenario" } else { 'LIVE IPC' }), players=$Players)"
Write-Host "Spectator UI: $SpecUrl"
if (-not $NoGateway) {
    Write-Host "MCP Gateway : http://127.0.0.1:$GatewayPort/mcp"
    Write-Host "Token File  : $TokenFile"
}
Write-Host ""

$ServerArgs = @($ServerScript, "--host", "127.0.0.1", "--port", "$GamePort", "--players", "$Players")
if ($IpcDir) {
    $ServerArgs += @("--ipc-dir", $IpcDir)
}
if ($Mock) {
    $ServerArgs += @("--mock", "--scenario", $Scenario)
}
if ($StrictIsolation) {
    $ServerArgs += "--strict-isolation"
}

$SpecArgs = @(
    $SpectatorScript,
    "--uri", $GameWsUri,
    "--host", "127.0.0.1",
    "--port", "$SpectatorPort",
    "--mcp-url", "http://127.0.0.1:$GatewayPort/mcp",
    "--token-file", $TokenFile
)
if ($RecordJsonl) {
    $SpecArgs += @("--record-jsonl", $RecordJsonl)
}
if (-not $NoBrowser) {
    $SpecArgs += "--open-browser"
}

$ServerProc = $null
$SpecProc = $null

try {
    Write-Host "[1/3] Starting pukey_gj_server.py on port $GamePort..." -ForegroundColor Green
    $ServerProc = Start-Process -FilePath $Py -ArgumentList $ServerArgs -WorkingDirectory $Root -PassThru -WindowStyle Minimized
    Start-Sleep -Milliseconds 800

    if ($ServerProc.HasExited) {
        throw "pukey_gj_server.py exited immediately (exit code $($ServerProc.ExitCode)). Check if port $GamePort is already in use."
    }

    Write-Host "[2/3] Starting pukey_spectator_web.py on port $SpectatorPort..." -ForegroundColor Green
    $SpecProc = Start-Process -FilePath $Py -ArgumentList $SpecArgs -WorkingDirectory $Root -PassThru -WindowStyle Minimized
    Start-Sleep -Milliseconds 800

    if ($SpecProc.HasExited) {
        throw "pukey_spectator_web.py exited immediately (exit code $($SpecProc.ExitCode)). Check if port $SpectatorPort is already in use."
    }

    if ($NoGateway) {
        Write-Host "[3/3] -NoGateway set. Press Ctrl+C to stop server and spectator..." -ForegroundColor Yellow
        while (-not $ServerProc.HasExited -and -not $SpecProc.HasExited) {
            Start-Sleep -Milliseconds 500
        }
    } else {
        if (-not (Test-Path $GatewayScript)) {
            throw "mcp_http_gateway.py not found at $GatewayScript"
        }
        $GwArgs = @(
            $GatewayScript,
            "--host", "127.0.0.1",
            "--port", "$GatewayPort",
            "--uri", $GameWsUri,
            "--token-file", $TokenFile,
            "--log-file", $LogFile,
            "--spectator-thought-url", $ThoughtUrl,
            "--spectator-directives-url", $DirUrl
        )
        if ($RecordJsonl) {
            $GwArgs += @("--record-jsonl", $RecordJsonl)
        }
        Write-Host "[3/3] Starting MCP HTTP Gateway on port $GatewayPort (Ctrl+C to stop all)..." -ForegroundColor Green
        & $Py @GwArgs
    }
}
finally {
    Write-Host ""
    Write-Host "Stopping background processes..." -ForegroundColor Yellow
    if ($SpecProc -and -not $SpecProc.HasExited) {
        Stop-Process -Id $SpecProc.Id -Force -ErrorAction SilentlyContinue
    }
    if ($ServerProc -and -not $ServerProc.HasExited) {
        Stop-Process -Id $ServerProc.Id -Force -ErrorAction SilentlyContinue
    }
}
