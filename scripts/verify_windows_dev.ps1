[CmdletBinding()]
param()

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

    $venvPython = Join-Path $VenvDir "Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPython) {
        return $venvPython
    }

    throw "Python venv not found at $venvPython. Run: .\scripts\setup_windows_dev.ps1"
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

function Assert-ProtectedFilesClean {
    if (-not (Test-Path -LiteralPath (Join-Path $RootDir ".git"))) {
        Write-Warning "Git metadata (.git) is not present; skipping protected-file diff check."
        return
    }

    & git diff --quiet -- LDPlayer2.py ldplayer2_core/command_api.py
    if ($LASTEXITCODE -ne 0) {
        $changed = (& git diff --name-only -- LDPlayer2.py ldplayer2_core/command_api.py) -join ", "
        throw "Protected files have unstaged changes: $changed"
    }

    & git diff --cached --quiet -- LDPlayer2.py ldplayer2_core/command_api.py
    if ($LASTEXITCODE -ne 0) {
        $changed = (& git diff --cached --name-only -- LDPlayer2.py ldplayer2_core/command_api.py) -join ", "
        throw "Protected files have staged changes: $changed"
    }
}

$testRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("ldplayer2-verify-" + [guid]::NewGuid().ToString("N"))
$previousTestRoot = $env:LDP_TEST_ROOT

Push-Location $RootDir
try {
    New-Item -ItemType Directory -Force -Path $testRoot | Out-Null
    $env:LDP_TEST_ROOT = $testRoot

    $python = Resolve-Python
    $npm = Resolve-Npm

    Assert-ProtectedFilesClean

    Write-Host "Python compile check..."
    & $python -m compileall -q backend ldplayer2_core scripts tests ss2socks5 run_core_agent.py run_proxy_gateway.py
    if ($LASTEXITCODE -ne 0) {
        throw "Python compileall failed with exit code $LASTEXITCODE"
    }

    Write-Host "Full isolated Python test suite..."
    & $python -m tests.run_isolated_suite
    if ($LASTEXITCODE -ne 0) {
        throw "Isolated Python test suite failed with exit code $LASTEXITCODE"
    }

    Write-Host "Frontend checks, tests and build..."
    if (-not (Test-Path -LiteralPath (Join-Path $RootDir "frontend\node_modules\typescript\bin\tsc")) -or
        -not (Test-Path -LiteralPath (Join-Path $RootDir "frontend\node_modules\vite\bin\vite.js"))) {
        throw "Frontend dependencies not found. Run: .\scripts\setup_windows_dev.ps1"
    }

    & $npm --prefix frontend run check:a11y
    if ($LASTEXITCODE -ne 0) {
        throw "Frontend check:a11y failed with exit code $LASTEXITCODE"
    }

    & $npm --prefix frontend run check:no-native-confirm
    if ($LASTEXITCODE -ne 0) {
        throw "Frontend check:no-native-confirm failed with exit code $LASTEXITCODE"
    }

    & $npm --prefix frontend test
    if ($LASTEXITCODE -ne 0) {
        throw "Frontend tests failed with exit code $LASTEXITCODE"
    }

    & $npm --prefix frontend run build
    if ($LASTEXITCODE -ne 0) {
        throw "Frontend build failed with exit code $LASTEXITCODE"
    }

    Write-Host "Windows script validation..."
    & (Join-Path $PSScriptRoot "validate_windows_scripts.ps1")
    if ($LASTEXITCODE -ne 0) {
        throw "Windows script validation failed with exit code $LASTEXITCODE"
    }

    Write-Host "Protected file diff check..."
    Assert-ProtectedFilesClean

    Write-Host "Windows dev verification ok"
}
finally {
    $env:LDP_TEST_ROOT = $previousTestRoot
    if (Test-Path -LiteralPath $testRoot) {
        Remove-Item -LiteralPath $testRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
    Pop-Location
}
