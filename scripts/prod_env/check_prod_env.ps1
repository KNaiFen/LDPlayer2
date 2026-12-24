#Requires -Version 5.1
<#
.SYNOPSIS
    生产机环境只读体检脚本（兼容 Windows PowerShell 5.1 与 PowerShell 7+）。
.DESCRIPTION
    只读核查 LDPlayer2 生产机运行新版运维中心所需的全部本地前置环境：
    1. PowerShell 7.2+ (pwsh)
    2. Python 3.12-3.13 与 LDPlyaer2 核心 Python 依赖
    3. Android SDK (aapt2 / apksigner) 与 Java (java.exe) 及实测 APK 验签
    4. 独立只读工具包 ld5_kit_bundle 完整性（全量 72 文件 SHA-256）
    5. 雷电本地目录与 vbox-img.exe / 固定卷校验
    6. 成品物料（NF_Executor APK 与 super-evolution.xsp）
#>
[CmdletBinding()]
param(
    [string]$EnvRoot = "",
    [string]$AppDir = "D:\Game\LDPlyaer2",
    [string]$LdPlayerDir = "D:\Game\LEIDIAN\LDPlayer4",
    [string]$KitDir = "",
    [switch]$Json
)

$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch {}

function Get-FileSha256Hex {
    param([Parameter(Mandatory = $true)][string]$Path)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        $bytes = $sha.ComputeHash($stream)
        return ([System.BitConverter]::ToString($bytes) -replace '-', '').ToLowerInvariant()
    } finally {
        $stream.Dispose()
        $sha.Dispose()
    }
}

function Invoke-NativeCaptured {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @()
    )
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $raw = & $FilePath @Arguments 2>&1
        $rc = $LASTEXITCODE
        $text = ($raw | ForEach-Object { $_.ToString() }) -join "`n"
        return New-Object PSObject -Property @{
            ExitCode = $rc
            Output   = $text
        }
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Resolve-DefaultEnvRoot {
    param([string]$Requested)
    if ($Requested) {
        return [System.IO.Path]::GetFullPath($Requested)
    }
    foreach ($scope in @("Process", "User", "Machine")) {
        $sdkVal = [Environment]::GetEnvironmentVariable("LDPLAYER2_ANDROID_SDK_ROOT", $scope)
        if ($sdkVal) {
            $parent = Split-Path -Parent $sdkVal
            if ($parent -and (Test-Path -LiteralPath $parent -PathType Container)) {
                return [System.IO.Path]::GetFullPath($parent)
            }
        }
    }
    foreach ($candidateRoot in @(
        "D:\Program\LD5_Prod_Env",
        "C:\Program Files\LD5_Prod_Env",
        "D:\Game\LD5_Prod_Env"
    )) {
        if (Test-Path -LiteralPath $candidateRoot -PathType Container) {
            return $candidateRoot
        }
    }
    return "D:\Program\LD5_Prod_Env"
}

function Get-EffectiveEnvVar {
    param([string]$Name)
    $procVal = [Environment]::GetEnvironmentVariable($Name, "Process")
    $userVal = [Environment]::GetEnvironmentVariable($Name, "User")
    $machVal = [Environment]::GetEnvironmentVariable($Name, "Machine")
    $effective = $procVal
    if (-not $effective) { $effective = $userVal }
    if (-not $effective) { $effective = $machVal }
    return New-Object PSObject -Property @{
        Effective = $effective
        Process   = $procVal
        User      = $userVal
        Machine   = $machVal
    }
}

function Test-ReparsePoint {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    $attrs = [System.IO.File]::GetAttributes($Path)
    return (($attrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
}

function Test-FixedLocalDrive {
    param([string]$Path)
    try {
        $full = [System.IO.Path]::GetFullPath($Path)
        if ($full.StartsWith("\\")) { return $false }
        $root = [System.IO.Path]::GetPathRoot($full)
        if (-not $root) { return $false }
        $drive = New-Object System.IO.DriveInfo($root)
        return ($drive.DriveType -eq [System.IO.DriveType]::Fixed)
    } catch {
        return $false
    }
}

function Parse-MajorMinor {
    param([string]$Text)
    if ($Text -match '\b(\d+)\.(\d+)(?:\.(\d+))?') {
        return @([int]$Matches[1], [int]$Matches[2])
    }
    return @(0, 0)
}

function Compare-MajorMinor {
    param([int[]]$A, [int[]]$B)
    if ($A[0] -ne $B[0]) { return $A[0].CompareTo($B[0]) }
    return $A[1].CompareTo($B[1])
}

function Find-PwshExe {
    $cmd = Get-Command "pwsh.exe" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd -and (Test-Path -LiteralPath $cmd.Source -PathType Leaf)) {
        return $cmd.Source
    }
    foreach ($candidate in @(
        "C:\Program Files\PowerShell\7\pwsh.exe",
        "C:\Program Files\PowerShell\7-preview\pwsh.exe"
    )) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return $candidate
        }
    }
    return $null
}

function Find-BestPython {
    $candidates = New-Object System.Collections.Generic.List[string]
    $pathPy = Get-Command "python.exe" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pathPy -and (Test-Path -LiteralPath $pathPy.Source -PathType Leaf)) {
        $candidates.Add($pathPy.Source)
    }
    foreach ($fixed in @(
        "C:\Program Files\Python313\python.exe",
        "C:\Program Files\Python312\python.exe",
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe")
    )) {
        if ($fixed -and (Test-Path -LiteralPath $fixed -PathType Leaf) -and -not $candidates.Contains($fixed)) {
            $candidates.Add($fixed)
        }
    }
    $pathPythonInfo = $null
    $bestInfo = $null
    foreach ($exe in $candidates) {
        try {
            $verRes = Invoke-NativeCaptured -FilePath $exe -Arguments @("--version")
            $verText = $verRes.Output.Trim()
            $mm = Parse-MajorMinor $verText
            $info = New-Object PSObject -Property @{
                Path    = $exe
                Version = $verText
                Major   = $mm[0]
                Minor   = $mm[1]
            }
            if ($null -eq $pathPythonInfo -and $pathPy -and ($exe -ieq $pathPy.Source)) {
                $pathPythonInfo = $info
            }
            if ($null -eq $bestInfo -or (Compare-MajorMinor @($info.Major, $info.Minor) @($bestInfo.Major, $bestInfo.Minor)) -gt 0) {
                $bestInfo = $info
            }
        } catch {
            continue
        }
    }
    return New-Object PSObject -Property @{
        PathPython = $pathPythonInfo
        BestPython = $bestInfo
    }
}

$resolvedEnvRoot = Resolve-DefaultEnvRoot -Requested $EnvRoot
$checks = New-Object System.Collections.Generic.List[object]

function Add-Check {
    param(
        [string]$Id,
        [string]$Name,
        [ValidateSet("PASS", "WARN", "FAIL")][string]$Status,
        [string]$Detail,
        [string]$Hint = ""
    )
    $checks.Add((New-Object PSObject -Property @{
        id     = $Id
        name   = $Name
        status = $Status
        detail = $Detail
        hint   = $Hint
    }))
}

# 1. PowerShell 7.2+
$pwshExe = Find-PwshExe
if ($pwshExe) {
    $pwshRes = Invoke-NativeCaptured -FilePath $pwshExe -Arguments @("--version")
    $pwshVer = $pwshRes.Output.Trim()
    $pwshMm = Parse-MajorMinor $pwshVer
    $inPath = $null -ne (Get-Command "pwsh.exe" -CommandType Application -ErrorAction SilentlyContinue)
    if ((Compare-MajorMinor $pwshMm @(7, 2)) -ge 0) {
        if ($inPath) {
            Add-Check "pwsh" "PowerShell 7.2+" "PASS" "$pwshVer ($pwshExe)"
        } else {
            Add-Check "pwsh" "PowerShell 7.2+" "WARN" "$pwshVer 已安装在 $pwshExe，但当前进程 PATH 未包含它" "重开终端或重启 LDPlyaer2 进程以加载最新 PATH"
        }
    } else {
        Add-Check "pwsh" "PowerShell 7.2+" "FAIL" "版本过低：$pwshVer" "请自行升级至 PowerShell 7.2+ (pwsh)，装完后双击 2_生产环境一键体检.bat 复查"
    }
} else {
    Add-Check "pwsh" "PowerShell 7.2+" "FAIL" "未检测到 pwsh.exe" "请自行安装 PowerShell 7.2+ (pwsh)（ops_kit 全功能依赖），装完后重启控制台并双击 2_生产环境一键体检.bat 复查"
}

# 2. Python 3.12-3.13 & LDPlyaer2 依赖
$pyScan = Find-BestPython
$pathPy = $pyScan.PathPython
$bestPy = $pyScan.BestPython
$activePy = $pathPy
if ($null -eq $activePy) { $activePy = $bestPy }

if ($null -eq $activePy) {
    Add-Check "python" "Python 3.12-3.13" "FAIL" "未检测到 python.exe" "运行 1_一键安装生产环境.bat 安装 Python 3.13.12"
} else {
    $mm = @($activePy.Major, $activePy.Minor)
    if ($mm[0] -eq 3 -and $mm[1] -ge 12 -and $mm[1] -le 13) {
        $inPathNote = if ($pathPy -and $pathPy.Path -ieq $activePy.Path) { "PATH 命中" } else { "已安装但尚未生效于当前 PATH" }
        $st = if ($pathPy -and $pathPy.Path -ieq $activePy.Path) { "PASS" } else { "WARN" }
        Add-Check "python" "Python 3.12-3.13" $st "$($activePy.Version) ($($activePy.Path), $inPathNote)" $(if ($st -eq "WARN") { "重启终端与 LDPlyaer2 服务使新 PATH 生效" } else { "" })
    } elseif ($mm[0] -eq 3 -and $mm[1] -eq 11) {
        Add-Check "python" "Python 3.12-3.13" "WARN" "当前 PATH 为 $($activePy.Version)（LDPlyaer2 可运行，但 ops_kit 硬盘瘦身要求 Python >= 3.12）" "运行 1_一键安装生产环境.bat 升级至 Python 3.13.12 并离线同步依赖"
    } else {
        Add-Check "python" "Python 3.12-3.13" "WARN" "当前版本为 $($activePy.Version)（建议 3.12 或 3.13 以匹配 requirements.txt 依赖锁）" "检查 requirements.txt 兼容版本"
    }

    # Check LDPlyaer2 core Python packages
    $pyForImports = $activePy.Path
    $venvPy = Join-Path $AppDir ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPy -PathType Leaf) {
        $pyForImports = $venvPy
    }
    $importRes = Invoke-NativeCaptured -FilePath $pyForImports -Arguments @("-c", "import importlib.util; mods=['fastapi','uvicorn','cv2','cryptography','httpx','loguru','pydantic','websockets']; miss=[m for m in mods if importlib.util.find_spec(m) is None]; print('OK' if not miss else 'MISSING:' + ','.join(miss))")
    $importOut = $importRes.Output.Trim()
    if ($importOut -eq "OK") {
        Add-Check "python_deps" "LDPlyaer2 Python 依赖" "PASS" "核心模块完整 ($pyForImports)"
    } else {
        Add-Check "python_deps" "LDPlyaer2 Python 依赖" "FAIL" "依赖检查未通过 ($pyForImports): $importOut" "运行 1_一键安装生产环境.bat 从离线 wheelhouse 自动补齐依赖"
    }
}

# 3. Android SDK + Java + ADB_SERVER_SOCKET guard
$sdkEnv = Get-EffectiveEnvVar "LDPLAYER2_ANDROID_SDK_ROOT"
$javaEnv = Get-EffectiveEnvVar "JAVA_HOME"
$adbSockEnv = Get-EffectiveEnvVar "ADB_SERVER_SOCKET"

$sdkRoot = $sdkEnv.Effective
if (-not $sdkRoot -and (Test-Path -LiteralPath (Join-Path $resolvedEnvRoot "android-sdk") -PathType Container)) {
    $sdkRoot = Join-Path $resolvedEnvRoot "android-sdk"
}
$javaHome = $javaEnv.Effective
if (-not $javaHome -and (Test-Path -LiteralPath (Join-Path $resolvedEnvRoot "jre") -PathType Container)) {
    $javaHome = Join-Path $resolvedEnvRoot "jre"
}

$aapt2 = $null
$apksigner = $null
if ($sdkRoot -and (Test-Path -LiteralPath $sdkRoot -PathType Container)) {
    $btDir = Join-Path $sdkRoot "build-tools"
    if (Test-Path -LiteralPath $btDir -PathType Container) {
        $btVersions = Get-ChildItem -LiteralPath $btDir -Directory | Sort-Object Name -Descending
        foreach ($v in $btVersions) {
            if (-not $aapt2 -and (Test-Path -LiteralPath (Join-Path $v.FullName "aapt2.exe") -PathType Leaf)) {
                $aapt2 = Join-Path $v.FullName "aapt2.exe"
            }
            if (-not $apksigner -and (Test-Path -LiteralPath (Join-Path $v.FullName "apksigner.bat") -PathType Leaf)) {
                $apksigner = Join-Path $v.FullName "apksigner.bat"
            }
        }
    }
}

$javaExe = $null
if ($javaHome -and (Test-Path -LiteralPath (Join-Path $javaHome "bin\java.exe") -PathType Leaf)) {
    $javaExe = Join-Path $javaHome "bin\java.exe"
} else {
    $javaCmd = Get-Command "java.exe" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($javaCmd) { $javaExe = $javaCmd.Source }
}

if ($aapt2 -and $apksigner -and $javaExe) {
    $persistedOk = ([bool]$sdkEnv.User -or [bool]$sdkEnv.Machine) -and ([bool]$javaEnv.User -or [bool]$javaEnv.Machine)
    # Try real end-to-end verification if NF_Executor APK is present
    $sampleApk = $null
    foreach ($candidateApk in @(
        (Join-Path $resolvedEnvRoot "artifacts\NF_Executor-x86-debug.apk"),
        $(if ($KitDir) { Join-Path $KitDir "artifacts\NF_Executor-x86-debug.apk" } else { "" })
    )) {
        if ($candidateApk -and (Test-Path -LiteralPath $candidateApk -PathType Leaf)) {
            $sampleApk = $candidateApk
            break
        }
    }
    $verifyMsg = "aapt2=$aapt2; apksigner=$apksigner; java=$javaExe"
    $verifyOk = $true
    if ($sampleApk) {
        $prevJava = $env:JAVA_HOME
        try {
            $env:JAVA_HOME = if ($javaHome) { $javaHome } else { Split-Path -Parent (Split-Path -Parent $javaExe) }
            $badgingRes = Invoke-NativeCaptured -FilePath $aapt2 -Arguments @("dump", "badging", $sampleApk)
            $badging = $badgingRes.Output
            $rcAapt = $badgingRes.ExitCode
            $sigRes = Invoke-NativeCaptured -FilePath $apksigner -Arguments @("verify", "--print-certs", "--min-sdk-version", "25", "--max-sdk-version", "25", $sampleApk)
            $sigOut = $sigRes.Output
            $rcSig = $sigRes.ExitCode
            if ($rcAapt -eq 0 -and $rcSig -eq 0 -and $badging -match "com\.xxexecutor\.app" -and $sigOut -match "SHA-256 digest:") {
                $verifyMsg = "实测 NF_Executor APK 解析与 API 25 验签通过 ($sdkRoot)"
            } else {
                $verifyOk = $false
                $verifyMsg = "APK 实测验签失败 (aapt2 rc=$rcAapt, apksigner rc=$rcSig)"
            }
        } finally {
            $env:JAVA_HOME = $prevJava
        }
    }
    if (-not $verifyOk) {
        Add-Check "android_sdk" "Android SDK 与 Java 验签工具" "FAIL" $verifyMsg "请重新运行 1_一键安装生产环境.bat 修复便携 SDK/JRE"
    } elseif ($persistedOk) {
        Add-Check "android_sdk" "Android SDK 与 Java 验签工具" "PASS" $verifyMsg
    } else {
        Add-Check "android_sdk" "Android SDK 与 Java 验签工具" "WARN" "$verifyMsg（文件就绪，但环境变量仅在当前会话或未持久化）" "运行 1_一键安装生产环境.bat 写入 LDPLAYER2_ANDROID_SDK_ROOT 与 JAVA_HOME"
    }
} else {
    $missingParts = New-Object System.Collections.Generic.List[string]
    if (-not $aapt2) { $missingParts.Add("aapt2.exe") }
    if (-not $apksigner) { $missingParts.Add("apksigner.bat") }
    if (-not $javaExe) { $missingParts.Add("java.exe") }
    Add-Check "android_sdk" "Android SDK 与 Java 验签工具" "FAIL" ("缺失：" + ($missingParts -join ", ")) "运行 1_一键安装生产环境.bat 离线部署便携 SDK + 精简 JRE"
}

if ($adbSockEnv.Effective) {
    Add-Check "adb_socket_guard" "ADB 端口隔离护栏" "WARN" "检测到环境变量 ADB_SERVER_SOCKET=$($adbSockEnv.Effective)，可能覆盖雷电默认 5037 ADB 通道" "如非刻意指定，请清除该环境变量"
} else {
    Add-Check "adb_socket_guard" "ADB 端口隔离护栏" "PASS" "未污染 ADB_SERVER_SOCKET（保持雷电默认 5037 通道）"
}

# 4. LD5 独立只读工具包 ld5_kit_bundle
$bundleDir = Join-Path $resolvedEnvRoot "ld5_kit_bundle"
$manifestPath = Join-Path $bundleDir "bundle-manifest.json"
if (-not (Test-Path -LiteralPath $bundleDir -PathType Container)) {
    Add-Check "ops_kit_bundle" "LD5 独立工具包 (ld5_kit_bundle)" "FAIL" "未找到工具包目录：$bundleDir" "运行 1_一键安装生产环境.bat 离线部署 ld5_kit_bundle"
} elseif (Test-ReparsePoint $bundleDir) {
    Add-Check "ops_kit_bundle" "LD5 独立工具包 (ld5_kit_bundle)" "FAIL" "工具包目录不能是符号链接或联接点：$bundleDir" "改为本地普通目录"
} elseif (-not (Test-FixedLocalDrive $bundleDir)) {
    Add-Check "ops_kit_bundle" "LD5 独立工具包 (ld5_kit_bundle)" "FAIL" "工具包目录必须位于本地固定磁盘：$bundleDir" "不要把工具包放在网络映射盘上"
} elseif (-not (Test-Path -LiteralPath $manifestPath -PathType Leaf)) {
    Add-Check "ops_kit_bundle" "LD5 独立工具包 (ld5_kit_bundle)" "FAIL" "缺少清单文件：$manifestPath" "重新运行 1_一键安装生产环境.bat"
} else {
    try {
        $manifest = Get-Content -Raw -LiteralPath $manifestPath -Encoding UTF8 | ConvertFrom-Json
        $fileProps = @($manifest.files.PSObject.Properties)
        $badFiles = New-Object System.Collections.Generic.List[string]
        foreach ($prop in $fileProps) {
            $rel = $prop.Name
            $meta = $prop.Value
            $full = Join-Path $bundleDir ($rel -replace "/", "\")
            if (-not (Test-Path -LiteralPath $full -PathType Leaf) -or (Test-ReparsePoint $full)) {
                $badFiles.Add("${rel}(missing/link)")
                continue
            }
            $item = Get-Item -LiteralPath $full
            if ($item.Length -ne [int64]$meta.size) {
                $badFiles.Add("${rel}(size)")
                continue
            }
            $actualHash = Get-FileSha256Hex -Path $full
            if ($actualHash -ne ([string]$meta.sha256).ToLowerInvariant()) {
                $badFiles.Add("${rel}(sha256)")
            }
        }
        if ($badFiles.Count -eq 0 -and [int]$manifest.disk_tx_protocol_version -ge 2) {
            Add-Check "ops_kit_bundle" "LD5 独立工具包 (ld5_kit_bundle)" "PASS" "版本 $($manifest.bundle_version) / 磁盘协议 v$($manifest.disk_tx_protocol_version) / 全部 $($fileProps.Count) 文件 SHA-256 校验通过 ($bundleDir)"
        } else {
            Add-Check "ops_kit_bundle" "LD5 独立工具包 (ld5_kit_bundle)" "FAIL" ("清单校验异常：" + ($badFiles -join ", ")) "重新运行 1_一键安装生产环境.bat 修复工具包"
        }
    } catch {
        Add-Check "ops_kit_bundle" "LD5 独立工具包 (ld5_kit_bundle)" "FAIL" "无法解析清单：$($_.Exception.Message)" "重新运行 1_一键安装生产环境.bat"
    }
}

# 5. 雷电本地安装目录与 vbox-img.exe
$ldOk = (Test-Path -LiteralPath (Join-Path $LdPlayerDir "ldconsole.exe") -PathType Leaf) -and (Test-Path -LiteralPath (Join-Path $LdPlayerDir "adb.exe") -PathType Leaf)
$vboxImg = $null
foreach ($candidateVbox in @(
    (Join-Path $LdPlayerDir "vbox-img.exe"),
    "C:\Program Files\ldplayerbox\vbox-img.exe"
)) {
    if (Test-Path -LiteralPath $candidateVbox -PathType Leaf) {
        $vboxImg = $candidateVbox
        break
    }
}
if ($ldOk) {
    $fixedDisk = Test-FixedLocalDrive $LdPlayerDir
    if ($fixedDisk -and $vboxImg) {
        Add-Check "ldplayer_local" "雷电 5 本地目录与磁盘工具" "PASS" "$LdPlayerDir (本地固定卷, vbox-img=$vboxImg)"
    } elseif (-not $fixedDisk) {
        Add-Check "ldplayer_local" "雷电 5 本地目录与磁盘工具" "WARN" "$LdPlayerDir 不是本地固定磁盘（可能传入了网络映射盘）" "生产机本机应使用本地盘路径如 D:\Game\LEIDIAN\LDPlayer4"
    } else {
        Add-Check "ldplayer_local" "雷电 5 本地目录与磁盘工具" "WARN" "已找到雷电目录，但未找到 vbox-img.exe（影响离线硬盘瘦身，不影响挂机与分发）" "确认 C:\Program Files\ldplayerbox 是否完整"
    }
} else {
    Add-Check "ldplayer_local" "雷电 5 本地目录与磁盘工具" "WARN" "默认路径未找到雷电：$LdPlayerDir" "如雷电装在其他目录，传 -LdPlayerDir 指定核查"
}

# 6. 成品物料（APK + XSP）
$artDir = Join-Path $resolvedEnvRoot "artifacts"
$apkArt = Join-Path $artDir "NF_Executor-x86-debug.apk"
$xspArt = Join-Path $artDir "super-evolution.xsp"
if ((Test-Path -LiteralPath $apkArt -PathType Leaf) -and (Test-Path -LiteralPath $xspArt -PathType Leaf)) {
    $apkMb = [Math]::Round((Get-Item -LiteralPath $apkArt).Length / 1MB, 2)
    $xspKb = [Math]::Round((Get-Item -LiteralPath $xspArt).Length / 1KB, 1)
    Add-Check "artifacts" "成品分发物料 (APK + XSP)" "PASS" "NF_Executor-x86-debug.apk (${apkMb} MB) + super-evolution.xsp (${xspKb} KB) @ $artDir"
} else {
    Add-Check "artifacts" "成品分发物料 (APK + XSP)" "WARN" "尚未在 $artDir 找到完整成品物料" "运行 1_一键安装生产环境.bat 自动复制最新 APK 与 XSP"
}

# 7. 雷电 5 系统 COM 注册表基线
$stockBoxDir = "C:\Program Files\ldplayerbox"
$activeRuntimeDir = Join-Path $bundleDir "runtime"
if (Test-Path -LiteralPath (Join-Path $stockBoxDir "LdVBoxSVC.exe") -PathType Leaf) {
    $comMismatches = New-Object System.Collections.Generic.List[string]
    $hkcr = [Microsoft.Win32.RegistryKey]::OpenBaseKey("ClassesRoot", "Registry64")
    try {
        foreach ($spec in @(
            @{ Clsid = "{20190809-26c0-4fe1-bf6f-67f633265bba}"; Dll = "VBoxC.dll"; Threading = "Free" },
            @{ Clsid = "{20190809-c9d2-4f11-a384-53f0cf917214}"; Dll = "VBoxC.dll"; Threading = "Free" },
            @{ Clsid = "{20190809-1807-4249-5ba5-ea42d66af0bf}"; Dll = "VBoxProxyStub.dll"; Threading = "Both" }
        )) {
            $wantStock = Join-Path $stockBoxDir $spec.Dll
            $wantRuntime = Join-Path $activeRuntimeDir $spec.Dll
            $k = $hkcr.OpenSubKey("CLSID\$($spec.Clsid)\InprocServer32")
            if ($null -eq $k) {
                $comMismatches.Add("$($spec.Clsid) 缺失")
                continue
            }
            try {
                $p = [string]$k.GetValue("")
                $tm = [string]$k.GetValue("ThreadingModel")
                $pathOk = ($p -ieq $wantStock) -or ((Test-Path -LiteralPath $wantRuntime -PathType Leaf) -and ($p -ieq $wantRuntime))
                if ((-not $pathOk) -or ($tm -ine $spec.Threading)) {
                    $comMismatches.Add("$($spec.Clsid)=>$p")
                }
            } finally {
                $k.Dispose()
            }
        }
        $lk = $hkcr.OpenSubKey("CLSID\{20190809-47b9-4a1e-82b2-07ccd5323c3f}\LocalServer32")
        if ($null -ne $lk) {
            try {
                $lp = ([string]$lk.GetValue("")).Trim().Trim('"')
                $wantSvc = Join-Path $stockBoxDir "LdVBoxSVC.exe"
                $wantRtSvc = Join-Path $activeRuntimeDir "LdVBoxSVC.exe"
                $svcOk = ($lp -ieq $wantSvc) -or ((Test-Path -LiteralPath $wantRtSvc -PathType Leaf) -and ($lp -ieq $wantRtSvc))
                if (-not $svcOk) {
                    $comMismatches.Add("{20190809-47b9-4a1e-82b2-07ccd5323c3f}=>$lp")
                }
            } finally {
                $lk.Dispose()
            }
        }
    } finally {
        $hkcr.Dispose()
    }
    if ($comMismatches.Count -eq 0) {
        Add-Check "ld5_com_baseline" "雷电 5 系统 COM 基线" "PASS" "4 项核心 CLSID 指向正常（原版 ldplayerbox 或当前已验签隔离 runtime）"
    } else {
        Add-Check "ld5_com_baseline" "雷电 5 系统 COM 基线" "FAIL" ("COM 基线指向残留/异常路径：" + ($comMismatches.ToArray() -join "; ")) "双击 1_一键安装生产环境.bat 自动修复回原版 C:\Program Files\ldplayerbox"
    }
}

$checksArr = $checks.ToArray()
$failCount = @($checksArr | Where-Object { $_.status -eq "FAIL" }).Count
$warnCount = @($checksArr | Where-Object { $_.status -eq "WARN" }).Count
$passCount = @($checksArr | Where-Object { $_.status -eq "PASS" }).Count

$report = New-Object PSObject -Property @{
    ok             = ($failCount -eq 0)
    env_root       = $resolvedEnvRoot
    toolkit_dir    = $bundleDir
    app_dir        = $AppDir
    ldplayer_dir   = $LdPlayerDir
    pass_count     = $passCount
    warn_count     = $warnCount
    fail_count     = $failCount
    checks         = $checksArr
}

if ($Json) {
    $report | ConvertTo-Json -Depth 6
} else {
    Write-Host ""
    Write-Host "================ LDPlayer2 生产环境体检报告 ================" -ForegroundColor Cyan
    Write-Host "环境根目录 : $resolvedEnvRoot"
    Write-Host "工具包目录 : $bundleDir"
    Write-Host "控制台目录 : $AppDir"
    Write-Host "雷电目录   : $LdPlayerDir"
    Write-Host "------------------------------------------------------------"
    foreach ($c in $checks) {
        $color = if ($c.status -eq "PASS") { "Green" } elseif ($c.status -eq "WARN") { "Yellow" } else { "Red" }
        Write-Host ("[{0,-4}] {1} : {2}" -f $c.status, $c.name, $c.detail) -ForegroundColor $color
        if ($c.hint) {
            Write-Host ("       建议 -> {0}" -f $c.hint) -ForegroundColor DarkGray
        }
    }
    Write-Host "------------------------------------------------------------"
    Write-Host ("汇总：通过 {0} / 警告 {1} / 失败 {2}" -f $passCount, $warnCount, $failCount) -ForegroundColor $(if ($failCount -eq 0) { "Green" } else { "Red" })
    if ($failCount -eq 0) {
        Write-Host ""
        Write-Host "下一步提示：" -ForegroundColor Cyan
        Write-Host "  1) 请重启生产机上的 LDPlyaer2 后端与核心窗口，使新环境变量生效（管理员账户也可直接正常运行隔离 Vulkan）。"
        Write-Host "  2) 打开控制台「设置 -> 模拟器与路径」，在「工具包目录（ops.toolkit_dir）」仅填纯路径 $bundleDir，先点保存再点「校验可用性」。"
        Write-Host "  3) 打开控制台「运维 -> 物料与分发」，上传 $artDir 下的 NF_Executor-x86-debug.apk 与 super-evolution.xsp。"
    }
    Write-Host "============================================================" -ForegroundColor Cyan
}

if ($failCount -gt 0) { exit 1 }
exit 0
