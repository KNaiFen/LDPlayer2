[CmdletBinding()]
param(
    [switch]$InstallPlaywright
)

$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
$VenvDir = if ($env:LDP_VENV_DIR) { $env:LDP_VENV_DIR } else { Join-Path $RootDir ".venv" }

function Resolve-Python {
    if ($env:PYTHON_BIN) {
        if (Test-Path -LiteralPath $env:PYTHON_BIN) {
            return $env:PYTHON_BIN
        }
        throw "PYTHON_BIN is set but does not exist: $env:PYTHON_BIN"
    }

    if (Get-Command python -ErrorAction SilentlyContinue) {
        return (Get-Command python).Source
    }

    throw "Python not found. Install Python 3.11, 3.12, or 3.13, or set PYTHON_BIN."
}

function Resolve-Node {
    if ($env:NODE_BIN) {
        if (Test-Path -LiteralPath $env:NODE_BIN) {
            return $env:NODE_BIN
        }
        throw "NODE_BIN is set but does not exist: $env:NODE_BIN"
    }

    if (Get-Command node -ErrorAction SilentlyContinue) {
        return (Get-Command node).Source
    }

    throw "Node.js not found. Install Node.js 20.19+ or 22.12+, or set NODE_BIN."
}

function Resolve-Npm {
    if ($env:NPM_BIN) {
        if (Test-Path -LiteralPath $env:NPM_BIN) {
            return $env:NPM_BIN
        }
        throw "NPM_BIN is set but does not exist: $env:NPM_BIN"
    }

    if (Get-Command npm.cmd -ErrorAction SilentlyContinue) {
        return (Get-Command npm.cmd).Source
    }

    if (Get-Command npm -ErrorAction SilentlyContinue) {
        return (Get-Command npm).Source
    }

    throw "npm not found. Install Node.js 20.19+ or 22.12+, or set NPM_BIN."
}

Push-Location $RootDir
try {
    $python = Resolve-Python
    $node = Resolve-Node
    $npm = Resolve-Npm

    $pythonVersion = (& $python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')").Trim()
    if ($pythonVersion -notin @("3.11", "3.12", "3.13")) {
        throw "Unsupported Python $pythonVersion. Use Python 3.11, 3.12, or 3.13."
    }

    & $node -e 'const [major, minor] = process.versions.node.split(".").map(Number); process.exit((major === 20 && minor >= 19) || (major === 22 && minor >= 12) || major > 22 ? 0 : 1)'
    if ($LASTEXITCODE -ne 0) {
        $nodeVersion = (& $node --version).Trim()
        throw "Unsupported Node.js $nodeVersion. Use Node.js 20.19+ or 22.12+."
    }

    Write-Host "Using Python: $python ($pythonVersion)"
    if (-not (Test-Path -LiteralPath (Join-Path $VenvDir "Scripts\python.exe"))) {
        & $python -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to create virtual environment at $VenvDir"
        }
    }

    $venvPython = Join-Path $VenvDir "Scripts\python.exe"
    Write-Host "Installing hash-locked Python dependencies..."
    & $venvPython -m pip install --require-hashes -r (Join-Path $RootDir "requirements.txt")
    if ($LASTEXITCODE -ne 0) {
        throw "pip install failed with exit code $LASTEXITCODE"
    }

    Write-Host "Using Node: $node"
    Write-Host "Installing frontend dependencies..."
    & $npm --prefix frontend ci
    if ($LASTEXITCODE -ne 0) {
        throw "frontend npm ci failed with exit code $LASTEXITCODE"
    }

    if ($InstallPlaywright -or $env:LDP_INSTALL_ROOT_NPM -eq "1") {
        Write-Host "Installing optional root Node dependencies (Playwright)..."
        if (-not $env:PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD) {
            $env:PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD = "1"
        }
        & $npm ci
        if ($LASTEXITCODE -ne 0) {
            throw "root npm ci failed with exit code $LASTEXITCODE"
        }
    } else {
        Write-Host "Skipping optional root Node dependencies. Pass -InstallPlaywright to install Playwright deps."
    }

    Write-Host ""
    Write-Host "Windows dev environment ready:"
    Write-Host "  Python venv: $VenvDir"
    Write-Host "  Frontend deps: $(Join-Path $RootDir 'frontend\node_modules')"
    Write-Host ""
    Write-Host "Use:"
    Write-Host "  .\scripts\verify_windows_dev.ps1"
}
finally {
    Pop-Location
}
