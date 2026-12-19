#!/usr/bin/env pwsh
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Port = if ($env:PORT) { $env:PORT } else { "8765" }
$UseAdb = $false
$Serial = ""
$ExtraArgs = [System.Collections.Generic.List[string]]::new()

for ($i = 0; $i -lt $args.Count; $i++) {
    $arg = [string]$args[$i]
    switch ($arg) {
        { $_ -in "-p", "--port", "-Port" } {
            if ($i + 1 -lt $args.Count) { $Port = [string]$args[++$i] }
        }
        { $_ -in "--adb", "-Adb" } {
            $UseAdb = $true
        }
        { $_ -in "-s", "--serial", "-Serial" } {
            $UseAdb = $true
            if ($i + 1 -lt $args.Count) { $Serial = [string]$args[++$i] }
        }
        default {
            $ExtraArgs.Add($arg)
        }
    }
}

$Candidates = [System.Collections.Generic.List[string]]::new()
if ($env:CONDA_PREFIX) { $Candidates.Add((Join-Path $env:CONDA_PREFIX "python.exe")) }
foreach ($cmd in @("python", "python3")) {
    $found = Get-Command $cmd -ErrorAction SilentlyContinue
    if ($found -and $found.Source -notmatch "WindowsApps\\python") {
        $Candidates.Add($found.Source)
    }
}
foreach ($root in @("$env:USERPROFILE\miniconda3", "$env:USERPROFILE\anaconda3")) {
    $p = Join-Path $root "python.exe"
    if (Test-Path $p) { $Candidates.Add($p) }
}

$PythonBin = $null
foreach ($cand in ($Candidates | Select-Object -Unique)) {
    if ($cand -and (Test-Path $cand)) {
        & $cand -c "import aiohttp" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $PythonBin = $cand
            break
        }
    }
}

if (-not $PythonBin) {
    Write-Error "Python with 'aiohttp' not found. Install dependencies with: pip install -r requirements.txt"
    exit 1
}

$ServerPy = Join-Path $ScriptDir "server.py"

if ($UseAdb) {
    $AdbArgs = if ($Serial) { @("-s", $Serial) } else { @() }
    & adb @AdbArgs get-state *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Error "No authorized ADB device found. Run 'adb devices' to check."
        exit 1
    }

    & adb @AdbArgs reverse "tcp:$Port" "tcp:$Port"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    $OpenJob = Start-Job -ScriptBlock {
        param($PortNum, $SerialNum)
        $adbBase = if ($SerialNum) { @("-s", $SerialNum) } else { @() }
        for ($n = 0; $n -lt 30; $n++) {
            try {
                $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$PortNum/api/status" -UseBasicParsing -TimeoutSec 1
                if ($resp.StatusCode -eq 200) {
                    & adb @adbBase shell am start -a android.intent.action.VIEW -d "http://127.0.0.1:$PortNum" *> $null
                    break
                }
            } catch {}
            Start-Sleep -Milliseconds 200
        }
    } -ArgumentList $Port, $Serial

    try {
        & $PythonBin $ServerPy --host 127.0.0.1 --port $Port --no-qr @ExtraArgs
    } finally {
        Remove-Job -Job $OpenJob -Force -ErrorAction SilentlyContinue
        & adb @AdbArgs reverse --remove "tcp:$Port" *> $null
    }
} else {
    & $PythonBin $ServerPy --host 0.0.0.0 --port $Port @ExtraArgs
}
