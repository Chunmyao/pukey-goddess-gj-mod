$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$SrcMod = Join-Path $ScriptDir "ue4ss_mod\GameJackBridge"
$ModsDir = "C:\Program Files\Steam\steamapps\common\PUKEY_GODDESS_SHOT_TRICK\PUKEY_GODDESS_SHOT_TRICK\Binaries\Win64\ue4ss\Mods"
$DstMod = Join-Path $ModsDir "GameJackBridge"
$ModsTxt = Join-Path $ModsDir "mods.txt"

if (-not (Test-Path $ModsDir)) {
    throw "UE4SS Mods directory not found: $ModsDir"
}

New-Item -ItemType Directory -Force -Path (Join-Path $DstMod "scripts"), (Join-Path $DstMod "ipc") | Out-Null
Copy-Item -Path (Join-Path $SrcMod "scripts\*") -Destination (Join-Path $DstMod "scripts\") -Force

# Ensure GameJackBridge is enabled in mods.txt
$lines = Get-Content $ModsTxt -ErrorAction SilentlyContinue
if ($null -eq $lines) { $lines = @() }
$found = $false
$updated = foreach ($line in $lines) {
    if ($line -match '^\s*GameJackBridge\s*:') {
        $found = $true
        "GameJackBridge : 1"
    } else {
        $line
    }
}
if (-not $found) {
    $updated += "GameJackBridge : 1"
}
Set-Content -Path $ModsTxt -Value $updated -Encoding ASCII

Write-Output "Deployed GameJackBridge -> $DstMod"
Write-Output "Enabled GameJackBridge : 1 in $ModsTxt"
