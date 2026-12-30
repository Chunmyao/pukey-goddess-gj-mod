param(
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"
$modDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

if ($PythonExe -eq "") {
    $venvPy = Join-Path $modDir ".venv\Scripts\python.exe"
    if (Test-Path $venvPy) {
        $PythonExe = (Resolve-Path $venvPy).Path
    } else {
        $pyCmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $pyCmd) { throw "Python executable not found." }
        $PythonExe = $pyCmd.Source
    }
}

Write-Host "Using Python: $PythonExe" -ForegroundColor Cyan
Push-Location $modDir
try {
    & $PythonExe -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --console `
        --name "PukeyGoddess-AI-Windows" `
        --add-data "ue4ss_mod/GameJackBridge/scripts;ue4ss_mod/GameJackBridge/scripts" `
        --collect-data "gamejack" `
        --hidden-import "websockets.asyncio.client" `
        --hidden-import "pukey_gj_server" `
        --hidden-import "builtin_ai_driver" `
        --hidden-import "mod_manager" `
        "pukey_spectator_web.py"
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }
    $exePath = Join-Path $modDir "dist\PukeyGoddess-AI-Windows.exe"
    $sizeMb = [Math]::Round((Get-Item $exePath).Length / 1MB, 2)
    Write-Host "Built $exePath ($sizeMb MB)" -ForegroundColor Green
} finally {
    Pop-Location
}
