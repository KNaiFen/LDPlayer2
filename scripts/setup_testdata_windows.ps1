[CmdletBinding()]
param(
    [ValidateSet("prod-sync", "fake", "verify", "extract-profile")]
    [string]$Mode = "fake",
    [ValidateSet("prod-like", "standard", "smoke")]
    [string]$Preset = "prod-like",
    [string]$ProdRoot = "Y:\Game\LDPlyaer2",
    [string]$TargetDir = ".",
    [ValidateSet("balanced", "latest-only", "full")]
    [string]$PreviewMode = "balanced",
    [switch]$MultiCore,
    [switch]$Force
)

$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
$VenvDir = if ($env:LDP_VENV_DIR) { $env:LDP_VENV_DIR } else { Join-Path $RootDir ".venv" }
$Python = if ($env:PYTHON_BIN) { $env:PYTHON_BIN } else { Join-Path $VenvDir "Scripts\python.exe" }
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Python venv not found at $Python. Run .\scripts\setup_windows_dev.ps1 first."
}

$ResolvedTarget = if ([System.IO.Path]::IsPathRooted($TargetDir)) {
    [System.IO.Path]::GetFullPath($TargetDir)
} else {
    [System.IO.Path]::GetFullPath((Join-Path (Get-Location).Path $TargetDir))
}
$Tool = Join-Path $RootDir "scripts\testdata_tool.py"
$Arguments = @($Tool)
switch ($Mode) {
    "prod-sync" {
        $Arguments += @("sync-prod", "--prod-root", $ProdRoot, "--target", $ResolvedTarget, "--preview-mode", $PreviewMode)
    }
    "fake" {
        $Arguments += @("generate", "--preset", $Preset, "--target", $ResolvedTarget)
        if ($MultiCore) { $Arguments += "--multi-core" }
    }
    "verify" {
        $Arguments += @("verify-dataset", "--target", $ResolvedTarget)
    }
    "extract-profile" {
        $Arguments += @("extract-profile", "--prod-root", $ProdRoot)
    }
}
if ($Force -and $Mode -in @("prod-sync", "fake")) { $Arguments += "--force" }

Push-Location $RootDir
try {
    & $Python @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "testdata tool failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}
