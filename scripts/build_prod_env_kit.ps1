#Requires -Version 7.2
<#
.SYNOPSIS
    在开发机上生成完整的 LDPlayer2 生产机离线一键环境与部署包（prod_deploy_kit）。
.DESCRIPTION
    产出目录默认位于工作区根目录 ..\prod_deploy_kit\，包含：
    - payload\android-sdk\    便携 Android SDK（aapt2.exe + apksigner.bat + lib\apksigner.jar）
    - payload\jre\            经 jlink 裁剪的 ~32 MB 最小 JRE（免装完整 JDK / Android Studio）
    - payload\ld5_kit_bundle\ 经 72 文件 SHA-256 核验的 LD5 独立只读工具包
    - artifacts\              最新 NF_Executor-x86-debug.apk + 现打校验的 super-evolution.xsp
    - installers\             官方签名的 Python 3.13.12 安装包（含 SHA-256 校验；可选 -IncludePwshInstaller 附带 PowerShell 7.4 MSI）
    - wheelhouse\             按 requirements.txt 哈希锁预下载的 Windows cp313 离线 wheel 集合
    - 1_一键安装生产环境.bat / 2_生产环境一键体检.bat / README_部署步骤.txt
#>
[CmdletBinding()]
param(
    [string]$OutputDir = "",
    [string]$AndroidSdkRoot = "",
    [string]$JdkHome = "",
    [string]$OpsKitBundleDir = "",
    [string]$ApkPath = "",
    [string]$SuperEvolutionRepo = "",
    [string]$XxScriptRepo = "",
    [string]$PipIndexUrl = "https://pypi.tuna.tsinghua.edu.cn/simple",
    [switch]$IncludePwshInstaller,
    [switch]$SkipDownloads,
    [switch]$SkipArtifacts
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$WorkspaceRoot = Split-Path -Parent $RepoRoot

if (-not $OutputDir) {
    $OutputDir = Join-Path $WorkspaceRoot "prod_deploy_kit"
}
$OutputDir = [System.IO.Path]::GetFullPath($OutputDir)

$OfficialInstallers = @(
    @{
        Name   = "PowerShell-7.4.22-win-x64.msi"
        Url    = "https://github.com/PowerShell/PowerShell/releases/download/v7.4.22/PowerShell-7.4.22-win-x64.msi"
        Sha256 = "78e819df51a672fba8362258a19db0e681452dcee6fee63c60bcb5aa45d1b859"
    },
    @{
        Name   = "python-3.13.12-amd64.exe"
        Url    = "https://www.python.org/ftp/python/3.13.12/python-3.13.12-amd64.exe"
        Sha256 = "96159fcb523ae404b707186a75b4104ee23851e476a5e838e14584cf1e03f981"
    }
)

function Write-Stage {
    param([string]$Message)
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Assert-NotReparsePoint {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $attrs = [System.IO.File]::GetAttributes($Path)
    if (($attrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "拒绝操作符号链接或联接点：$Path"
    }
}

function Resolve-LocalAndroidSdk {
    param([string]$Override)
    if ($Override) {
        if (-not (Test-Path -LiteralPath $Override -PathType Container)) {
            throw "指定的 AndroidSdkRoot 不存在：$Override"
        }
        return [System.IO.Path]::GetFullPath($Override)
    }
    foreach ($varName in @("LDPLAYER2_ANDROID_SDK_ROOT", "ANDROID_SDK_ROOT", "ANDROID_HOME")) {
        $val = [Environment]::GetEnvironmentVariable($varName)
        if ($val -and (Test-Path -LiteralPath $val -PathType Container)) {
            return [System.IO.Path]::GetFullPath($val)
        }
    }
    $localProps = Join-Path $WorkspaceRoot "XX_Executor\local.properties"
    if (Test-Path -LiteralPath $localProps -PathType Leaf) {
        foreach ($line in (Get-Content -LiteralPath $localProps)) {
            if ($line -match '^\s*sdk\.dir\s*=\s*(.+)$') {
                $decoded = $Matches[1].Trim() -replace '\\\\', '\' -replace '\\:', ':'
                if (Test-Path -LiteralPath $decoded -PathType Container) {
                    return [System.IO.Path]::GetFullPath($decoded)
                }
            }
        }
    }
    $fallback = Join-Path $env:LOCALAPPDATA "Android\Sdk"
    if (Test-Path -LiteralPath $fallback -PathType Container) {
        return $fallback
    }
    throw "未找到本机 Android SDK，请通过 -AndroidSdkRoot 指定。"
}

function Resolve-LocalJdk {
    param([string]$Override)
    $candidates = [System.Collections.Generic.List[string]]::new()
    if ($Override) { $candidates.Add($Override) }
    if ($env:JAVA_HOME) { $candidates.Add($env:JAVA_HOME) }
    $programsDir = Join-Path $env:LOCALAPPDATA "Programs"
    if (Test-Path -LiteralPath $programsDir -PathType Container) {
        Get-ChildItem -LiteralPath $programsDir -Directory -Filter "jdk-*" -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending | ForEach-Object { $candidates.Add($_.FullName) }
    }
    foreach ($dir in $candidates) {
        if ($dir -and (Test-Path -LiteralPath (Join-Path $dir "bin\jlink.exe") -PathType Leaf)) {
            return [System.IO.Path]::GetFullPath($dir)
        }
    }
    throw "未找到含 bin\jlink.exe 的本机 JDK，请通过 -JdkHome 指定。"
}

function Resolve-VenvPython {
    $venvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPy -PathType Leaf) { return $venvPy }
    $sysPy = Get-Command "python.exe" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($sysPy) { return $sysPy.Source }
    throw "未找到 python.exe"
}

function Write-Utf8BomFile {
    param([string]$Path, [string]$Content)
    $normalized = $Content.Replace("`r`n", "`n").Replace("`n", "`r`n")
    [System.IO.File]::WriteAllText($Path, $normalized, (New-Object System.Text.UTF8Encoding($true)))
}

function Write-Utf8NoBomFile {
    param([string]$Path, [string]$Content)
    $normalized = $Content.Replace("`r`n", "`n").Replace("`n", "`r`n")
    [System.IO.File]::WriteAllText($Path, $normalized, (New-Object System.Text.UTF8Encoding($false)))
}

function Verify-OpsKitBundle {
    param([string]$BundlePath)
    $manifestPath = Join-Path $BundlePath "bundle-manifest.json"
    if (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
        throw "缺少 bundle-manifest.json：$BundlePath"
    }
    $manifest = Get-Content -Raw -LiteralPath $manifestPath -Encoding UTF8 | ConvertFrom-Json
    if ([int]$manifest.schema_version -ne 1 -or [int]$manifest.protocol_version -ne 1 -or [int]$manifest.disk_tx_protocol_version -lt 2) {
        throw "ld5_kit_bundle 协议版本不符合要求"
    }
    foreach ($prop in $manifest.files.PSObject.Properties) {
        $rel = $prop.Name
        $meta = $prop.Value
        $full = Join-Path $BundlePath ($rel -replace "/", "\")
        if (-not (Test-Path -LiteralPath $full -PathType Leaf)) {
            throw "ld5_kit_bundle 缺少文件：$rel"
        }
        $actualHash = (Get-FileHash -LiteralPath $full -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actualHash -ne ([string]$meta.sha256).ToLowerInvariant()) {
            throw "ld5_kit_bundle 文件哈希不匹配：$rel"
        }
    }
    return $manifest
}

function Mirror-Directory {
    param([string]$Source, [string]$Destination)
    Assert-NotReparsePoint $Source
    if (Test-Path -LiteralPath $Destination) {
        Assert-NotReparsePoint $Destination
    } else {
        New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    }
    $roboArgs = @($Source, $Destination, "/MIR", "/XJ", "/FFT", "/R:2", "/W:2", "/NP", "/NFL", "/NDL", "/NJH", "/NJS")
    & robocopy.exe @roboArgs | Out-Null
    if ($LASTEXITCODE -ge 8) {
        throw "robocopy 同步失败（rc=$LASTEXITCODE）：$Source -> $Destination"
    }
}

Assert-NotReparsePoint $OutputDir
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
$payloadDir = Join-Path $OutputDir "payload"
$sdkOutDir = Join-Path $payloadDir "android-sdk"
$jreOutDir = Join-Path $payloadDir "jre"
$bundleOutDir = Join-Path $payloadDir "ld5_kit_bundle"
$artOutDir = Join-Path $OutputDir "artifacts"
$instOutDir = Join-Path $OutputDir "installers"
$wheelOutDir = Join-Path $OutputDir "wheelhouse"
$scriptsOutDir = Join-Path $OutputDir "scripts"

foreach ($d in @($payloadDir, $artOutDir, $instOutDir, $wheelOutDir, $scriptsOutDir)) {
    New-Item -ItemType Directory -Force -Path $d | Out-Null
}

# 1. Portable Android SDK (aapt2 + apksigner)
Write-Stage "1/7 打包便携 Android SDK (aapt2 + apksigner)"
$sdkRoot = Resolve-LocalAndroidSdk -Override $AndroidSdkRoot
$btRoot = Join-Path $sdkRoot "build-tools"
$latestBt = Get-ChildItem -LiteralPath $btRoot -Directory | Sort-Object {
    $nums = @([regex]::Matches($_.Name, '\d+') | ForEach-Object { [int]$_.Value })
    $n0 = if ($nums.Count -gt 0) { $nums[0] } else { 0 }
    $n1 = if ($nums.Count -gt 1) { $nums[1] } else { 0 }
    $n2 = if ($nums.Count -gt 2) { $nums[2] } else { 0 }
    "{0:D4}.{1:D4}.{2:D4}" -f $n0, $n1, $n2
} -Descending | Select-Object -First 1
if (-not $latestBt) { throw "未在 $btRoot 下找到 build-tools" }

$btOutDir = Join-Path $sdkOutDir ("build-tools\" + $latestBt.Name)
$btLibOutDir = Join-Path $btOutDir "lib"
if (Test-Path -LiteralPath $sdkOutDir) {
    Assert-NotReparsePoint $sdkOutDir
    Remove-Item -LiteralPath $sdkOutDir -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $btLibOutDir | Out-Null
foreach ($relFile in @("aapt2.exe", "apksigner.bat", "lib\apksigner.jar")) {
    $srcFile = Join-Path $latestBt.FullName $relFile
    if (-not (Test-Path -LiteralPath $srcFile -PathType Leaf)) {
        throw "缺少必需的 Android SDK 文件：$srcFile"
    }
    Copy-Item -LiteralPath $srcFile -Destination (Join-Path $btOutDir $relFile) -Force
}
Write-Host ("  [OK] build-tools {0} 已打包 ({1:N2} MB)" -f $latestBt.Name, (((Get-ChildItem -LiteralPath $sdkOutDir -Recurse -File | Measure-Object Length -Sum).Sum) / 1MB)) -ForegroundColor Green

# 2. Minimal jlink JRE (~32 MB)
Write-Stage "2/7 使用 jlink 构建便携最小 JRE (java.base,java.logging,jdk.crypto.ec,jdk.crypto.cryptoki)"
$jdkRoot = Resolve-LocalJdk -Override $JdkHome
$jlinkExe = Join-Path $jdkRoot "bin\jlink.exe"
if (Test-Path -LiteralPath $jreOutDir) {
    Assert-NotReparsePoint $jreOutDir
    Remove-Item -LiteralPath $jreOutDir -Recurse -Force
}
$jlinkArgs = @(
    "--add-modules", "java.base,java.logging,jdk.crypto.ec,jdk.crypto.cryptoki",
    "--strip-debug", "--no-man-pages", "--no-header-files", "--compress=zip-6",
    "--output", $jreOutDir
)
& $jlinkExe @jlinkArgs
if ($LASTEXITCODE -ne 0) { throw "jlink 构建最小 JRE 失败（退出码 $LASTEXITCODE）" }
Write-Host ("  [OK] 精简 JRE 已生成 ({0:N2} MB)" -f (((Get-ChildItem -LiteralPath $jreOutDir -Recurse -File | Measure-Object Length -Sum).Sum) / 1MB)) -ForegroundColor Green

# 3. Standalone ld5_kit_bundle
Write-Stage "3/7 校验并复制 LD5 独立只读工具包 (ld5_kit_bundle)"
if (-not $OpsKitBundleDir) { $OpsKitBundleDir = Join-Path $WorkspaceRoot "ld5_kit_bundle" }
$bundleManifest = Verify-OpsKitBundle -BundlePath $OpsKitBundleDir
Mirror-Directory -Source $OpsKitBundleDir -Destination $bundleOutDir
$null = Verify-OpsKitBundle -BundlePath $bundleOutDir
Write-Host ("  [OK] ld5_kit_bundle v{0} (72 文件校验通过, {1:N2} MB)" -f $bundleManifest.bundle_version, (((Get-ChildItem -LiteralPath $bundleOutDir -Recurse -File | Measure-Object Length -Sum).Sum) / 1MB)) -ForegroundColor Green

# 4. Artifacts: NF_Executor APK + super-evolution.xsp + real SDK self-test
$pythonExe = Resolve-VenvPython
$artifactSummary = @{}
Write-Stage "4/7 准备成品业务物料 (NF_Executor APK + super-evolution.xsp) 并实测便携 SDK 验签"
if (-not $SkipArtifacts) {
    if (-not $ApkPath) {
        $ApkPath = Join-Path $WorkspaceRoot "XX_Executor\app\build\outputs\apk\debug\NF_Executor-x86-debug.apk"
    }
    if (-not (Test-Path -LiteralPath $ApkPath -PathType Leaf)) {
        throw "未找到 NF_Executor APK：$ApkPath（请先在 XX_Executor 编译 Debug APK）"
    }
    $apkDest = Join-Path $artOutDir "NF_Executor-x86-debug.apk"
    Copy-Item -LiteralPath $ApkPath -Destination $apkDest -Force

    # Real self-test using our freshly bundled portable android-sdk + jre
    $prevSdk = $env:LDPLAYER2_ANDROID_SDK_ROOT
    $prevJava = $env:JAVA_HOME
    try {
        $env:LDPLAYER2_ANDROID_SDK_ROOT = $sdkOutDir
        $env:JAVA_HOME = $jreOutDir
        $aapt2Out = (& (Join-Path $btOutDir "aapt2.exe") dump badging $apkDest 2>&1 | Out-String)
        if ($LASTEXITCODE -ne 0 -or $aapt2Out -notmatch "com\.xxexecutor\.app") {
            throw "便携 aapt2 解析 NF_Executor APK 失败"
        }
        $sigOut = (& (Join-Path $btOutDir "apksigner.bat") verify --print-certs --min-sdk-version 25 --max-sdk-version 25 $apkDest 2>&1 | Out-String)
        if ($LASTEXITCODE -ne 0 -or $sigOut -notmatch "SHA-256 digest:") {
            throw "便携 apksigner + 精简 JRE 验签 NF_Executor APK 失败：$sigOut"
        }
    } finally {
        $env:LDPLAYER2_ANDROID_SDK_ROOT = $prevSdk
        $env:JAVA_HOME = $prevJava
    }
    Write-Host "  [OK] 便携 SDK + 精简 JRE 实测 NF_Executor APK API 25 验签通过" -ForegroundColor Green

    # Pack fresh super-evolution.xsp from Super_Evolution_Script via XX_Script/tools/pack_xsp.py
    if (-not $SuperEvolutionRepo) { $SuperEvolutionRepo = Join-Path $WorkspaceRoot "Super_Evolution_Script" }
    if (-not $XxScriptRepo) { $XxScriptRepo = Join-Path $WorkspaceRoot "XX_Script" }
    $packScript = Join-Path $XxScriptRepo "tools\pack_xsp.py"
    if (-not (Test-Path -LiteralPath $packScript -PathType Leaf)) {
        throw "未找到 pack_xsp.py：$packScript"
    }
    $xspDest = Join-Path $artOutDir "super-evolution.xsp"
    $stageDir = Join-Path ([System.IO.Path]::GetTempPath()) ("xxscript-prod-pack-" + [guid]::NewGuid().ToString("N"))
    try {
        New-Item -ItemType Directory -Force -Path $stageDir | Out-Null
        Copy-Item -LiteralPath (Join-Path $SuperEvolutionRepo "src") -Destination (Join-Path $stageDir "bin_xsc") -Recurse
        Copy-Item -LiteralPath (Join-Path $SuperEvolutionRepo "ui") -Destination $stageDir -Recurse
        Copy-Item -LiteralPath (Join-Path $SuperEvolutionRepo "manifest.json") -Destination $stageDir
        $resDir = Join-Path $SuperEvolutionRepo "res"
        if (Test-Path -LiteralPath $resDir -PathType Container) {
            Copy-Item -LiteralPath $resDir -Destination $stageDir -Recurse
        }
        & $pythonExe -B $packScript --source-dir $stageDir --output $xspDest
        if ($LASTEXITCODE -ne 0) { throw "pack_xsp.py 打包失败（退出码 $LASTEXITCODE）" }
        & $pythonExe -B $packScript --verify $xspDest
        if ($LASTEXITCODE -ne 0) { throw "pack_xsp.py 校验失败（退出码 $LASTEXITCODE）" }
    } finally {
        if (Test-Path -LiteralPath $stageDir) {
            Remove-Item -LiteralPath $stageDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }

    $artLines = [System.Collections.Generic.List[string]]::new()
    foreach ($f in @("NF_Executor-x86-debug.apk", "super-evolution.xsp")) {
        $fp = Join-Path $artOutDir $f
        $h = (Get-FileHash -LiteralPath $fp -Algorithm SHA256).Hash.ToLowerInvariant()
        $sz = (Get-Item -LiteralPath $fp).Length
        $artLines.Add("$h *$f")
        $artifactSummary[$f] = @{ sha256 = $h; size = $sz }
    }
    Write-Utf8NoBomFile -Path (Join-Path $artOutDir "SHA256SUMS.txt") -Content ($artLines -join "`n")
    Write-Host ("  [OK] 成品物料已就绪：APK ({0:N2} MB) + XSP ({1:N1} KB)" -f ($artifactSummary["NF_Executor-x86-debug.apk"].size / 1MB), ($artifactSummary["super-evolution.xsp"].size / 1KB)) -ForegroundColor Green
} else {
    Write-Host "  [SKIP] 已跳过成品物料准备" -ForegroundColor Yellow
}

# 5. Offline Installers (Python 3.13.12 EXE; PowerShell 7.4 LTS MSI optional via -IncludePwshInstaller)
Write-Stage "5/7 准备离线安装包 (Python 3.13.12；PowerShell 7 留由用户自装)"
$instSummary = @{}
if (-not $SkipDownloads) {
    $selectedInstallers = if ($IncludePwshInstaller) {
        $OfficialInstallers
    } else {
        @($OfficialInstallers | Where-Object { $_.Name -notlike "PowerShell-7.*" })
    }
    if (-not $IncludePwshInstaller) {
        Get-ChildItem -LiteralPath $instOutDir -Filter "PowerShell-7.*-win-x64.msi" -File -ErrorAction SilentlyContinue | ForEach-Object {
            Remove-Item -LiteralPath $_.FullName -Force
            Write-Host "  [CLEAN] 已移除默认不打包的 $($_.Name)" -ForegroundColor DarkGray
        }
    }
    $instLines = [System.Collections.Generic.List[string]]::new()
    foreach ($item in $selectedInstallers) {
        $dest = Join-Path $instOutDir $item.Name
        $needDownload = $true
        if (Test-Path -LiteralPath $dest -PathType Leaf) {
            $existingHash = (Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash.ToLowerInvariant()
            if ($existingHash -eq $item.Sha256) {
                Write-Host "  [CACHE] 已缓存且 SHA-256 匹配：$($item.Name)" -ForegroundColor Green
                $needDownload = $false
            } else {
                Remove-Item -LiteralPath $dest -Force
            }
        }
        if ($needDownload) {
            Write-Host "  正在下载官方安装包 $($item.Name) ..."
            $tmpDest = "$dest.downloading"
            try {
                & curl.exe -fL --retry 3 --retry-delay 2 -o $tmpDest $item.Url
                if ($LASTEXITCODE -ne 0) { throw "curl 下载失败（退出码 $LASTEXITCODE）：$($item.Url)" }
                $actual = (Get-FileHash -LiteralPath $tmpDest -Algorithm SHA256).Hash.ToLowerInvariant()
                if ($actual -ne $item.Sha256) {
                    throw "官方安装包 SHA-256 校验不匹配：$($item.Name)`n  期望：$($item.Sha256)`n  实际：$actual"
                }
                Move-Item -LiteralPath $tmpDest -Destination $dest -Force
                Write-Host ("  [OK] 下载并验签通过：{0} ({1:N2} MB)" -f $item.Name, ((Get-Item -LiteralPath $dest).Length / 1MB)) -ForegroundColor Green
            } finally {
                if (Test-Path -LiteralPath $tmpDest) { Remove-Item -LiteralPath $tmpDest -Force -ErrorAction SilentlyContinue }
            }
        }
        $instLines.Add("$($item.Sha256) *$($item.Name)")
        $instSummary[$item.Name] = @{ sha256 = $item.Sha256; size = (Get-Item -LiteralPath $dest).Length }
    }
    Write-Utf8NoBomFile -Path (Join-Path $instOutDir "SHA256SUMS.txt") -Content ($instLines -join "`n")
} else {
    Write-Host "  [SKIP] 已跳过离线安装包下载" -ForegroundColor Yellow
}

# 6. Offline Windows cp313 Wheelhouse for LDPlyaer2 requirements.txt
Write-Stage "6/7 准备 LDPlyaer2 离线 Python 3.13 Wheelhouse (--require-hashes)"
Copy-Item -LiteralPath (Join-Path $RepoRoot "requirements.txt") -Destination (Join-Path $OutputDir "requirements.txt") -Force
if (-not $SkipDownloads) {
    $existingWhls = @(Get-ChildItem -LiteralPath $wheelOutDir -Filter "*.whl" -File -ErrorAction SilentlyContinue)
    Write-Host "  正在通过国内镜像 ($PipIndexUrl) 拉取/校验 cp313 Windows x64 哈希锁 wheel..."
    $pipArgs = @(
        "-m", "pip", "download",
        "--disable-pip-version-check",
        "--only-binary=:all:",
        "--require-hashes",
        "--platform", "win_amd64",
        "--python-version", "313",
        "--implementation", "cp"
    )
    if ($PipIndexUrl) {
        $pipArgs += @("-i", $PipIndexUrl)
    }
    $pipArgs += @("-d", $wheelOutDir, "-r", (Join-Path $RepoRoot "requirements.txt"))
    & $pythonExe @pipArgs
    if ($LASTEXITCODE -ne 0) {
        throw "pip download 离线 wheelhouse 失败（退出码 $LASTEXITCODE）"
    }
    $whlFiles = @(Get-ChildItem -LiteralPath $wheelOutDir -Filter "*.whl" -File)
    $whlMb = (($whlFiles | Measure-Object Length -Sum).Sum) / 1MB
    Write-Host ("  [OK] 离线 wheelhouse 已就绪：{0} 个 wheel ({1:N2} MB)" -f $whlFiles.Count, $whlMb) -ForegroundColor Green
} else {
    Write-Host "  [SKIP] 已跳过 wheelhouse 下载" -ForegroundColor Yellow
}

# 7. Copy PS 5.1 scripts (with UTF-8 BOM) + generate double-click .bat launchers & README
Write-Stage "7/7 生成生产机双击入口脚本与部署说明"
foreach ($scriptName in @("install_prod_env.ps1", "check_prod_env.ps1")) {
    $srcPs = Join-Path $PSScriptRoot "prod_env\$scriptName"
    $rawContent = Get-Content -Raw -LiteralPath $srcPs -Encoding UTF8
    Write-Utf8BomFile -Path (Join-Path $scriptsOutDir $scriptName) -Content $rawContent
}

$installBat = @'
@echo off
chcp 65001 >nul
setlocal
set "SELF=%~f0"
set "KIT_DIR=%~dp0"
if "%KIT_DIR:~-1%"=="\" set "KIT_DIR=%KIT_DIR:~0,-1%"

if /I not "%~1"=="--no-elevate" (
    net session >nul 2>&1
    if not "%ERRORLEVEL%"=="0" (
        echo Requesting Administrator privileges for C:\Program Files\LD5_Prod_Env / Python / Environment setup...
        powershell.exe -NoLogo -NoProfile -Command "try { Start-Process -FilePath $env:SELF -Verb RunAs } catch { Write-Host 'UAC cancelled or failed.' -ForegroundColor Red; exit 1 }"
        if errorlevel 1 pause
        exit /b 0
    )
)

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%KIT_DIR%\scripts\install_prod_env.ps1" -KitDir "%KIT_DIR%" %*
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
    echo [FAILED] Exit code: %RC%
) else (
    echo [DONE] Production environment setup and health check passed.
)
pause
exit /b %RC%
'@

$checkBat = @'
@echo off
chcp 65001 >nul
setlocal
set "KIT_DIR=%~dp0"
if "%KIT_DIR:~-1%"=="\" set "KIT_DIR=%KIT_DIR:~0,-1%"

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%KIT_DIR%\scripts\check_prod_env.ps1" -KitDir "%KIT_DIR%" %*
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%
'@

$readmeTxt = @"
======================================================================
  LDPlayer2 生产机前置环境一键部署包（全离线可用）
======================================================================

本目录已打包生产机所需的离线前置组件（PowerShell 7 留由用户自行安装），无需下载 Android Studio 或完整 JDK：
  1. payload\android-sdk\      便携 Android SDK（aapt2 + apksigner，仅 5.5 MB）
  2. payload\jre\              精简最小 JRE（jlink 裁剪，仅 32 MB）
  3. payload\ld5_kit_bundle\   LD5 独立只读优化工具包（v$($bundleManifest.bundle_version)，72 文件）
  4. installers\               官方 Python 3.13.12 安装包（SHA-256 校验）
  5. wheelhouse\               LDPlyaer2 Python 3.13 哈希锁离线依赖包
  6. artifacts\                最新 NF_Executor-x86-debug.apk + super-evolution.xsp

----------------------------------------------------------------------
【生产机部署操作顺序（共 4 步）】
----------------------------------------------------------------------

第 1 步：在生产机上自行安装 PowerShell 7.2+（pwsh），并双击运行 `1_一键安装生产环境.bat`
  - 两者顺序不限；双击 `1_一键安装生产环境.bat` 会弹 1 次 UAC 管理员确认框（用于写入 C:\Program Files\LD5_Prod_Env、安装 Python 3.13 及写入系统环境变量）。
  - 所有依赖自动落地到标准程序目录：C:\Program Files\LD5_Prod_Env\
  - 自动写入环境变量（绝不污染雷电默认 5037 的 ADB_SERVER_SOCKET）：
      * LDPLAYER2_ANDROID_SDK_ROOT = C:\Program Files\LD5_Prod_Env\android-sdk
      * JAVA_HOME                  = C:\Program Files\LD5_Prod_Env\jre
  - 装完后自动跑全项实测体检（含 NF_Executor APK 现场 API 25 验签 + 72 文件 SHA-256 核验）。
  - 若是先跑脚本后装 pwsh，装完 pwsh 后双击 `2_生产环境一键体检.bat` 复查全绿即可。

第 2 步：重启生产机上的 LDPlyaer2 后端与核心窗口
  - Windows 已运行中的旧进程不会继承新写入的环境变量；
  - 同步完新版 LDPlyaer2 代码后，关闭并重新启动后端与核心代理窗口即可生效。

第 3 步：在控制台完成一次配置与物料上传
  - 打开「设置 -> 模拟器与路径」：
      ops.toolkit_dir 填入：C:\Program Files\LD5_Prod_Env\ld5_kit_bundle
      保存后点击「校验可用性」，核对全部绿灯。
  - 打开「运维 -> 物料与分发」：
      上传 C:\Program Files\LD5_Prod_Env\artifacts\NF_Executor-x86-debug.apk
      上传 C:\Program Files\LD5_Prod_Env\artifacts\super-evolution.xsp

第 4 步：先灰度 2-3 台再滚完 70 台
  - 在「运维 -> 物料与分发」选中灰度节点执行：安装 APK（自动授权限与 ROOT）-> 推送脚本。
  - 在生产机运行一次性手动迁移脚本同步每号旧设置（save_超进化物语.dat）与桌面槽位：
      # 先只读 Dry-Run 预览：
      python D:\Game\LDPlyaer2\scripts\migrate_launcher_icon_slot.py --adb D:\Game\LEIDIAN\LDPlayer4\adb.exe --indices 1,2
      # 确认无阻断项后加 --execute 落盘：
      python D:\Game\LDPlyaer2\scripts\migrate_launcher_icon_slot.py --adb D:\Game\LEIDIAN\LDPlayer4\adb.exe --indices 1,2 --execute
  - 观察灰度号跑完一轮日常确认无误，再分批迁移剩余节点（全程不删老执行器，随时可回滚）。
"@

Write-Utf8NoBomFile -Path (Join-Path $OutputDir "1_一键安装生产环境.bat") -Content $installBat
Write-Utf8NoBomFile -Path (Join-Path $OutputDir "2_生产环境一键体检.bat") -Content $checkBat
Write-Utf8BomFile -Path (Join-Path $OutputDir "README_部署步骤.txt") -Content $readmeTxt

$totalMb = [Math]::Round(((Get-ChildItem -LiteralPath $OutputDir -Recurse -File | Measure-Object Length -Sum).Sum) / 1MB, 2)
$kitManifest = [ordered]@{
    schema_version   = 1
    built_at_utc     = [DateTime]::UtcNow.ToString("o")
    total_size_mb    = $totalMb
    ops_kit_version  = $bundleManifest.bundle_version
    android_build_tools = $latestBt.Name
    artifacts        = $artifactSummary
    installers       = $instSummary
}
Write-Utf8NoBomFile -Path (Join-Path $OutputDir "kit-manifest.json") -Content ($kitManifest | ConvertTo-Json -Depth 6)

Write-Host ""
Write-Host ("================ 生产环境部署包构建完成 ({0:N2} MB) ================" -f $totalMb) -ForegroundColor Green
Write-Host "输出目录：$OutputDir"
Write-Host "开发机一键推送到 Y:\Game：.\scripts\deploy_to_prod.ps1 -SyncEnvKit -Execute"
exit 0
