[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot

function Assert-PowerShellSyntax {
    param([Parameter(Mandatory = $true)][string]$Path)

    $tokens = $null
    $parseErrors = $null
    [System.Management.Automation.Language.Parser]::ParseFile(
        $Path,
        [ref]$tokens,
        [ref]$parseErrors
    ) | Out-Null
    if ($parseErrors.Count -gt 0) {
        $details = ($parseErrors | ForEach-Object { $_.Message }) -join [Environment]::NewLine
        throw "PowerShell syntax validation failed for ${Path}:$([Environment]::NewLine)$details"
    }
}

Get-ChildItem -LiteralPath $PSScriptRoot -Filter "*.ps1" -File -Recurse | ForEach-Object {
    Assert-PowerShellSyntax -Path $_.FullName
}

foreach ($artifact in ("vite.config.js", "vite.config.d.ts")) {
    $artifactPath = Join-Path $RepositoryRoot "frontend\$artifact"
    if (Test-Path -LiteralPath $artifactPath) {
        throw "Frontend build emitted a Vite config shadow artifact: $artifactPath"
    }
}

$validationRoot = Join-Path "$env:SystemDrive\" ("ldplayer2-windows-validation-" + [guid]::NewGuid().ToString("N"))
$sourceDirectory = Join-Path $validationRoot "source"
$targetDirectory = Join-Path $validationRoot "target"
$stubDirectory = Join-Path $validationRoot "bin"
$capturePath = Join-Path $validationRoot "robocopy-arguments.txt"
$robocopyStub = Join-Path $stubDirectory "robocopy.cmd"
$syncScript = Join-Path $PSScriptRoot "sync_project_from_network.bat"

$previousPath = $env:PATH
$previousSource = $env:LDP_SYNC_SOURCE_DIR
$previousTarget = $env:LDP_SYNC_TARGET_DIR
$previousPause = $env:LDP_SYNC_PAUSE_ON_DONE
$previousCapture = $env:LDP_ROBOCOPY_CAPTURE

try {
    New-Item -ItemType Directory -Force -Path $sourceDirectory, $targetDirectory, $stubDirectory | Out-Null
    $stubContent = @'
@echo off
if not defined LDP_ROBOCOPY_CAPTURE exit /b 97
> "%LDP_ROBOCOPY_CAPTURE%" echo %*
exit /b 0
'@
    [System.IO.File]::WriteAllText(
        $robocopyStub,
        $stubContent.Replace("`r`n", "`n").Replace("`n", "`r`n"),
        [System.Text.Encoding]::ASCII
    )

    $env:PATH = "$stubDirectory;$previousPath"
    $env:LDP_SYNC_SOURCE_DIR = $sourceDirectory
    $env:LDP_SYNC_TARGET_DIR = $targetDirectory
    $env:LDP_SYNC_PAUSE_ON_DONE = "0"
    $env:LDP_ROBOCOPY_CAPTURE = $capturePath

    $commandLine = 'call "{0}" --dry-run --no-build' -f $syncScript
    & cmd.exe /d /c $commandLine
    if ($LASTEXITCODE -ne 0) {
        throw "Batch sync validation failed with exit code $LASTEXITCODE"
    }
    if (-not (Test-Path -LiteralPath $capturePath -PathType Leaf)) {
        throw "The robocopy stub was not invoked"
    }

    $capturedArguments = Get-Content -LiteralPath $capturePath -Raw
    if ($capturedArguments -notmatch '(?i)(^|\s)/E(\s|$)') {
        throw "Dry-run sync did not use the copy-only /E mode"
    }
    if ($capturedArguments -notmatch '(?i)(^|\s)/L(\s|$)') {
        throw "Dry-run sync did not pass robocopy /L"
    }
    if ($capturedArguments -match '(?i)(^|\s)/MIR(\s|$)') {
        throw "Dry-run sync unexpectedly enabled destructive mirror mode"
    }
}
finally {
    $env:PATH = $previousPath
    $env:LDP_SYNC_SOURCE_DIR = $previousSource
    $env:LDP_SYNC_TARGET_DIR = $previousTarget
    $env:LDP_SYNC_PAUSE_ON_DONE = $previousPause
    $env:LDP_ROBOCOPY_CAPTURE = $previousCapture
    if (Test-Path -LiteralPath $validationRoot) {
        Remove-Item -LiteralPath $validationRoot -Recurse -Force
    }
}

Write-Host "Windows PowerShell and batch validation passed."
