param(
    [string]$BackendHost = "127.0.0.1",
    [int]$BackendPort = 8000,
    [string]$CoreConfig = "core_agent.json",
    [string]$CoreLogDir = "",
    [switch]$SkipCore,
    [switch]$CoreTestMode,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
$Processes = @()

if ($env:LDP_BACKEND_HOST -and -not $PSBoundParameters.ContainsKey("BackendHost")) {
    $BackendHost = $env:LDP_BACKEND_HOST
}
if ($env:LDP_BACKEND_PORT -and -not $PSBoundParameters.ContainsKey("BackendPort")) {
    $BackendPort = [int]$env:LDP_BACKEND_PORT
}
if ($env:LDP_CORE_CONFIG -and -not $PSBoundParameters.ContainsKey("CoreConfig")) {
    $CoreConfig = $env:LDP_CORE_CONFIG
}
if ($env:LDP_CORE_LOG_DIR -and -not $PSBoundParameters.ContainsKey("CoreLogDir")) {
    $CoreLogDir = $env:LDP_CORE_LOG_DIR
}
if ($env:LDP_SKIP_CORE -eq "1") {
    $SkipCore = $true
}
if ($env:LDP_CORE_TEST_MODE -eq "1") {
    $CoreTestMode = $true
}
if ($env:LDP_DRY_RUN -eq "1") {
    $DryRun = $true
}

function Resolve-Python {
    if ($env:PYTHON_BIN) {
        if (Test-Path $env:PYTHON_BIN) {
            return $env:PYTHON_BIN
        }
        throw "PYTHON_BIN is set but does not exist: $env:PYTHON_BIN"
    }

    $venvPython = Join-Path $RootDir ".venv\Scripts\python.exe"
    if (Test-Path $venvPython) {
        return $venvPython
    }

    if (Get-Command python -ErrorAction SilentlyContinue) {
        return "python"
    }

    if ($DryRun) {
        return "python"
    }

    throw "Python not found. Install Python 3.11, 3.12, or 3.13, or set PYTHON_BIN."
}

function Resolve-Npm {
    if ($env:NPM_BIN) {
        if (Test-Path $env:NPM_BIN) {
            return $env:NPM_BIN
        }
        throw "NPM_BIN is set but does not exist: $env:NPM_BIN"
    }

    if (Get-Command npm.cmd -ErrorAction SilentlyContinue) {
        return "npm.cmd"
    }

    if (Get-Command npm -ErrorAction SilentlyContinue) {
        return "npm"
    }

    if ($DryRun) {
        return "npm.cmd"
    }

    throw "npm not found. Install Node.js 20.19+ or 22.12+, or set NPM_BIN."
}

function Join-Command {
    param([string[]]$Command)
    return ($Command -join " ")
}

function Quote-Argument {
    param([string]$Value)
    if ($Value -notmatch '[\s"]') {
        return $Value
    }
    return '"' + ($Value -replace '"', '\"') + '"'
}

function Start-LdpProcess {
    param(
        [string]$Label,
        [string[]]$Command
    )

    if ($DryRun) {
        Write-Host "[dry-run] ${Label}: $(Join-Command $Command)"
        return
    }

    $filePath = $Command[0]
    $argumentText = ""
    if ($Command.Count -gt 1) {
        $argumentText = (($Command | Select-Object -Skip 1) | ForEach-Object { Quote-Argument $_ }) -join " "
    }

    $process = Start-Process `
        -FilePath $filePath `
        -ArgumentList $argumentText `
        -WorkingDirectory $RootDir `
        -NoNewWindow `
        -PassThru

    $script:Processes += $process
    Write-Host "$Label started (pid $($process.Id))"
}

function Resolve-ConfigPath {
    param([string]$Path)

    if ([System.IO.Path]::IsPathRooted($Path)) {
        return $Path
    }

    return Join-Path $RootDir $Path
}

function Get-ProcessDescendants {
    param([int]$ProcessId)

    $children = Get-CimInstance Win32_Process -Filter "ParentProcessId = $ProcessId" -ErrorAction SilentlyContinue
    foreach ($child in $children) {
        [int]$child.ProcessId
        Get-ProcessDescendants -ProcessId ([int]$child.ProcessId)
    }
}

function Stop-ProcessTree {
    param([int]$ProcessId)

    $descendants = @(Get-ProcessDescendants -ProcessId $ProcessId)
    Stop-Process -Id $ProcessId -Force -ErrorAction SilentlyContinue
    foreach ($childId in $descendants) {
        Stop-Process -Id $childId -Force -ErrorAction SilentlyContinue
    }
}

function Test-PortInUse {
    param([int]$Port)

    $connections = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    return $null -ne $connections
}

function Assert-FreePort {
    param(
        [string]$Label,
        [int]$Port
    )

    if (Test-PortInUse -Port $Port) {
        Write-Host "$Label port $Port is already in use." -ForegroundColor Red
        Write-Host "Stop the old LDPlayer2 process first, then run this script again." -ForegroundColor Red
        Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
            Select-Object LocalAddress, LocalPort, OwningProcess |
            Format-Table -AutoSize
        throw "$Label port $Port is already in use."
    }
}

Push-Location $RootDir
try {
    $python = Resolve-Python
    $npm = Resolve-Npm
    $startCore = -not $SkipCore
    $coreConfigPath = Resolve-ConfigPath $CoreConfig

    if ($startCore -and -not $DryRun -and -not (Test-Path $coreConfigPath)) {
        throw "Core config not found: $CoreConfig. Create it from core_agent.example.json or run with -SkipCore."
    }

    if (-not $DryRun) {
        Assert-FreePort -Label "Backend" -Port $BackendPort
        Assert-FreePort -Label "Frontend" -Port 5173
    }

    Write-Host "LDPlayer2 startup (Windows)"
    Write-Host "  Project: $RootDir"
    Write-Host "  Backend: http://${BackendHost}:$BackendPort"
    Write-Host "  Frontend: http://127.0.0.1:5173"

    $env:LDP_BACKEND_BIND_HOST = $BackendHost
    Start-LdpProcess -Label "Backend" -Command @($python, "scripts/supervise_process.py", "--role", "backend", "--settings", "config.json", "--", $python, "-m", "uvicorn", "backend.api:app", "--host", $BackendHost, "--port", "$BackendPort", "--workers", "1", "--no-access-log")
    Start-LdpProcess -Label "Frontend" -Command @($npm, "--prefix", "frontend", "run", "dev")

    if ($startCore) {
        $coreCommand = @($python, "scripts/supervise_process.py", "--role", "core", "--settings", $CoreConfig, "--", $python, "run_core_agent.py", "--config", $CoreConfig)
        if ($CoreTestMode) {
            $coreCommand += "--test-mode"
        }
        if ($CoreLogDir) {
            $coreCommand += @("--log-dir", $CoreLogDir)
        }
        Start-LdpProcess -Label "Core agent" -Command $coreCommand
    } else {
        Write-Host "Core agent: skipped (-SkipCore)."
    }

    if ($DryRun) {
        return
    }

    Write-Host ""
    Write-Host "Open http://127.0.0.1:5173 for the frontend dev console."
    Write-Host "Press Ctrl+C to stop all started services."

    while ($true) {
        Start-Sleep -Seconds 2
        foreach ($process in $Processes) {
            if ($process.HasExited) {
                throw "Process $($process.Id) exited with code $($process.ExitCode)."
            }
        }
    }
}
finally {
    if (-not $DryRun -and $Processes.Count -gt 0) {
        Write-Host ""
        Write-Host "Stopping LDPlayer2 services..."
        foreach ($process in $Processes) {
            if (-not $process.HasExited) {
                Stop-ProcessTree -ProcessId $process.Id
            }
        }
    }
    Pop-Location
}
