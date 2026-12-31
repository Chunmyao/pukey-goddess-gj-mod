param(
    [ValidateRange(1, 65535)][int]$GamePort,
    [ValidateRange(1, 65535)][int]$SpectatorPort = 8780,
    [ValidateSet(1, 2)][int]$Players,
    [string]$IpcDir = "",
    [switch]$Mock,
    [ValidateSet("duel", "search")][string]$Scenario,
    [switch]$StrictIsolation,
    [switch]$AllowOmniscient,
    [ValidateSet("off", "restricted", "public")][string]$ExposeThoughts = "off",
    [string]$RecordJsonl = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$Py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
Push-Location $PSScriptRoot
try {
    if (-not (Test-Path $Py)) {
        & python -m venv .venv
        if ($LASTEXITCODE -ne 0) { throw "Python 3.10+ with venv is required." }
    }
    & $Py -c "import importlib.util as u, sys; sys.exit(1 if not u.find_spec('gamejack') else 0)"
    if ($LASTEXITCODE -ne 0) {
        & $Py -m pip install -r requirements.txt
        if ($LASTEXITCODE -ne 0) { throw "Could not install the pinned GameJack SDK." }
    }
    & $Py -c "from gamejack import PROTOCOL_VERSION; assert PROTOCOL_VERSION == '1.0'"
    if ($LASTEXITCODE -ne 0) { throw "Update the local SDK with .venv\Scripts\python.exe -m pip install -r requirements.txt" }

    $LaunchArgs = @("-X", "utf8", "pukey_spectator_web.py", "--with-server",
                    "--port", "$SpectatorPort", "--expose-thoughts", $ExposeThoughts)
    if ($PSBoundParameters.ContainsKey("GamePort")) { $LaunchArgs += @("--ws-port", "$GamePort") }
    if ($PSBoundParameters.ContainsKey("Players")) { $LaunchArgs += @("--players", "$Players") }
    if ($Scenario) { $LaunchArgs += @("--scenario", $Scenario) }
    if ($Mock -or $env:GJ_MOCK -eq "1") {
        $LaunchArgs += "--mock"
    } else {
        $LaunchArgs += "--auto-install"
    }
    if ($IpcDir) { $LaunchArgs += @("--ipc-dir", $IpcDir) }
    if ($StrictIsolation) { $LaunchArgs += "--strict-isolation" }
    if ($AllowOmniscient) { $LaunchArgs += "--allow-omniscient" }
    if ($RecordJsonl) { $LaunchArgs += @("--record-jsonl", $RecordJsonl) }
    if (-not $NoBrowser) { $LaunchArgs += "--open-browser" }

    & $Py @LaunchArgs
    if ($LASTEXITCODE -ne 0) { throw "GameJack exited with code $LASTEXITCODE." }
} finally {
    Pop-Location
}
