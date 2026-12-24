#Requires -Version 5.1
<#
.SYNOPSIS
    LDPlayer2 生产机一键环境安装脚本（支持 Windows 自带 PowerShell 5.1 与 PowerShell 7+）。
.DESCRIPTION
    从离线部署包（prod_deploy_kit）一键落地生产机所需的全部前置运行环境：
    1. 便携 Android SDK (aapt2 + apksigner) 与 32 MB 最小精简 JRE（免装 Android Studio / JDK）
    2. LD5 独立只读工具包 ld5_kit_bundle（2026.12.6+，含全量 SHA-256 校验，兼容管理员账户）
    3. 成品物料（NF_Executor-x86-debug.apk + super-evolution.xsp）
    4. PowerShell 7.2+ (pwsh)：默认仅检测不自动安装（留由用户自行安装；显式传 -InstallPwsh 才代装）
    5. Python 3.13.12（若当前 Python < 3.12）+ 从离线 wheelhouse 自动补齐 LDPlyaer2 哈希锁依赖
    6. 写入 LDPLAYER2_ANDROID_SDK_ROOT / JAVA_HOME / PATH 并广播刷新，绝不污染 ADB_SERVER_SOCKET
    7. 自动调用 check_prod_env.ps1 做全项实测体检
#>
[CmdletBinding()]
param(
    [string]$KitDir = "",
    [string]$InstallRoot = "D:\Program\LD5_Prod_Env",
    [string]$AppDir = "D:\Game\LDPlyaer2",
    [string]$LdPlayerDir = "D:\Game\LEIDIAN\LDPlayer4",
    [string]$PipIndexUrl = "https://pypi.tuna.tsinghua.edu.cn/simple",
    [ValidateSet("Auto", "User", "Machine", "None")][string]$EnvScope = "Auto",
    [switch]$InstallPwsh,
    [switch]$SkipPwsh,
    [switch]$SkipPython,
    [switch]$SkipPip,
    [switch]$SkipArtifacts,
    [switch]$SkipLegacyCleanup,
    [switch]$SkipComRepair,
    [switch]$SetupVenv,
    [switch]$DryRun,
    [switch]$NonInteractive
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

function Invoke-NativeStreaming {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @()
    )
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $FilePath @Arguments 2>&1 | ForEach-Object { Write-Host ($_.ToString()) }
        return [int]$LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

if (-not $KitDir) {
    $KitDir = Split-Path -Parent $PSScriptRoot
}
$KitDir = [System.IO.Path]::GetFullPath($KitDir)
$InstallRoot = [System.IO.Path]::GetFullPath($InstallRoot)

function Write-Step {
    param([string]$Message)
    Write-Host ""
    Write-Host ">>> $Message" -ForegroundColor Cyan
}

function Test-IsAdmin {
    try {
        $id = [Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object Security.Principal.WindowsPrincipal($id)
        return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch {
        return $false
    }
}

function Test-ReparsePoint {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    $attrs = [System.IO.File]::GetAttributes($Path)
    return (($attrs -band [System.IO.FileAttributes]::ReparsePoint) -ne 0)
}

function Assert-SafeLocalInstallRoot {
    param([string]$Root)
    if ($Root.StartsWith("\\")) {
        throw "InstallRoot 不能是 UNC 网络路径：$Root（请指定生产机本地磁盘路径，例如 D:\Program\LD5_Prod_Env）"
    }
    $driveRoot = [System.IO.Path]::GetPathRoot($Root)
    if (-not $driveRoot) {
        throw "无法解析 InstallRoot 盘符：$Root"
    }
    $trimmedRoot = $Root.TrimEnd('\')
    if ($trimmedRoot -ieq $driveRoot.TrimEnd('\')) {
        throw "InstallRoot 不能直接指向磁盘根目录：$Root"
    }
    $drive = New-Object System.IO.DriveInfo($driveRoot)
    if ($drive.DriveType -ne [System.IO.DriveType]::Fixed) {
        throw "InstallRoot 必须位于本地固定磁盘（当前盘符 $driveRoot 类型为 $($drive.DriveType)，可能指向了网络映射盘 Y:\）：$Root"
    }
    $cursor = $Root
    while ($cursor -and ($cursor.TrimEnd('\') -ine $driveRoot.TrimEnd('\'))) {
        if ((Test-Path -LiteralPath $cursor) -and (Test-ReparsePoint $cursor)) {
            throw "InstallRoot 或其祖先路径不能是符号链接或联接点：$cursor"
        }
        $parent = Split-Path -Parent $cursor
        if (-not $parent -or $parent -eq $cursor) { break }
        $cursor = $parent
    }
}

function Assert-SubtreeNoReparsePoints {
    param([string]$Root)
    if (-not (Test-Path -LiteralPath $Root)) { return }
    if (Test-ReparsePoint $Root) {
        throw "目标路径包含符号链接或联接点，拒绝写入：$Root"
    }
    Get-ChildItem -LiteralPath $Root -Recurse -Force -ErrorAction SilentlyContinue | ForEach-Object {
        if (($_.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "目标子树包含符号链接或联接点，拒绝写入：$($_.FullName)"
        }
    }
}

function Copy-MirrorDirectory {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination,
        [Parameter(Mandatory = $true)][string]$Label
    )
    if (-not (Test-Path -LiteralPath $Source -PathType Container)) {
        throw "部署包缺少目录 ($Label)：$Source"
    }
    if ($DryRun) {
        Write-Host "[DryRun] 镜像同步 $Label : $Source -> $Destination" -ForegroundColor Yellow
        return
    }
    Assert-SubtreeNoReparsePoints $Source
    if (Test-Path -LiteralPath $Destination) {
        Assert-SubtreeNoReparsePoints $Destination
    } else {
        New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    }
    $roboArgs = @($Source, $Destination, "/MIR", "/XJ", "/FFT", "/R:2", "/W:2", "/NP", "/NFL", "/NDL", "/NJH", "/NJS")
    & robocopy.exe @roboArgs | Out-Null
    $rc = $LASTEXITCODE
    if ($rc -ge 8) {
        throw "同步 $Label 失败（robocopy 退出码 $rc）：$Source -> $Destination"
    }
    Write-Host "  [OK] 已同步 $Label -> $Destination" -ForegroundColor Green
}

function Read-Sha256SumsFile {
    param([string]$Path)
    $map = @{}
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $map }
    Get-Content -LiteralPath $Path -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if ($line -match '^([0-9a-fA-F]{64})\s+\*?(.+)$') {
            $map[$Matches[2].Trim()] = $Matches[1].ToLowerInvariant()
        }
    }
    return $map
}

function Assert-FileSha256 {
    param([string]$FilePath, [string]$ExpectedHash)
    if (-not $ExpectedHash) { return }
    $actual = Get-FileSha256Hex -Path $FilePath
    if ($actual -ne $ExpectedHash.ToLowerInvariant()) {
        throw "文件 SHA-256 校验失败：$FilePath`n  期望：$ExpectedHash`n  实际：$actual"
    }
}

function Parse-MajorMinor {
    param([string]$Text)
    if ($Text -match '\b(\d+)\.(\d+)') {
        return @([int]$Matches[1], [int]$Matches[2])
    }
    return @(0, 0)
}

function Compare-MajorMinor {
    param([int[]]$A, [int[]]$B)
    if ($A[0] -ne $B[0]) { return $A[0].CompareTo($B[0]) }
    return $A[1].CompareTo($B[1])
}

function Refresh-ProcessPathFromRegistry {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = New-Object System.Collections.Generic.List[string]
    foreach ($segment in (($machinePath + ";" + $userPath) -split ';')) {
        $clean = $segment.Trim()
        if ($clean -and -not ($parts | Where-Object { $_ -ieq $clean })) {
            $parts.Add($clean)
        }
    }
    if ($parts.Count -gt 0) {
        $env:PATH = ($parts -join ';')
    }
}

function Add-PathEntryIdempotent {
    param(
        [string]$Entry,
        [ValidateSet("User", "Machine")][string]$TargetScope,
        [switch]$Prepend
    )
    $normEntry = $Entry.Trim().TrimEnd('\')
    if (-not $normEntry) { return }
    $current = [Environment]::GetEnvironmentVariable("Path", $TargetScope)
    $items = New-Object System.Collections.Generic.List[string]
    if ($current) {
        foreach ($raw in ($current -split ';')) {
            $trimmed = $raw.Trim()
            if ($trimmed) { $items.Add($trimmed) }
        }
    }
    $exists = $false
    foreach ($it in $items) {
        if ($it.TrimEnd('\') -ieq $normEntry) {
            $exists = $true
            break
        }
    }
    if (-not $exists) {
        if ($Prepend) {
            $items.Insert(0, $normEntry)
        } else {
            $items.Add($normEntry)
        }
        [Environment]::SetEnvironmentVariable("Path", ($items -join ';'), $TargetScope)
    }
}

function Remove-PathEntryIdempotent {
    param(
        [string]$Entry,
        [ValidateSet("User", "Machine")][string]$TargetScope
    )
    $normEntry = $Entry.Trim().TrimEnd('\')
    if (-not $normEntry) { return }
    $current = [Environment]::GetEnvironmentVariable("Path", $TargetScope)
    if (-not $current) { return }
    $items = New-Object System.Collections.Generic.List[string]
    $changed = $false
    foreach ($raw in ($current -split ';')) {
        $trimmed = $raw.Trim()
        if (-not $trimmed) { continue }
        if ($trimmed.TrimEnd('\') -ieq $normEntry) {
            $changed = $true
            continue
        }
        $items.Add($trimmed)
    }
    if ($changed) {
        [Environment]::SetEnvironmentVariable("Path", ($items -join ';'), $TargetScope)
    }
}

function Get-Ld5ComBaselineMismatches {
    $stockDir = "C:\Program Files\ldplayerbox"
    $expectedInproc = @(
        @{ Clsid = "{20190809-26c0-4fe1-bf6f-67f633265bba}"; Dll = "VBoxC.dll"; Threading = "Free" },
        @{ Clsid = "{20190809-c9d2-4f11-a384-53f0cf917214}"; Dll = "VBoxC.dll"; Threading = "Free" },
        @{ Clsid = "{20190809-1807-4249-5ba5-ea42d66af0bf}"; Dll = "VBoxProxyStub.dll"; Threading = "Both" }
    )
    $mismatches = New-Object System.Collections.Generic.List[string]
    $root = [Microsoft.Win32.RegistryKey]::OpenBaseKey("ClassesRoot", "Registry64")
    try {
        foreach ($spec in $expectedInproc) {
            $wantPath = Join-Path $stockDir $spec.Dll
            $key = $root.OpenSubKey("CLSID\$($spec.Clsid)\InprocServer32")
            if ($null -eq $key) {
                $mismatches.Add("$($spec.Clsid) InprocServer32 缺失")
                continue
            }
            try {
                $p = [string]$key.GetValue("")
                $tm = [string]$key.GetValue("ThreadingModel")
                if (($p -ine $wantPath) -or ($tm -ine $spec.Threading)) {
                    $mismatches.Add("$($spec.Clsid) => [$p] ($tm)，期望 [$wantPath] ($($spec.Threading))")
                }
            } finally {
                $key.Dispose()
            }
        }
        $localKey = $root.OpenSubKey("CLSID\{20190809-47b9-4a1e-82b2-07ccd5323c3f}\LocalServer32")
        if ($null -ne $localKey) {
            try {
                $lp = ([string]$localKey.GetValue("")).Trim().Trim('"')
                $wantSvc = Join-Path $stockDir "LdVBoxSVC.exe"
                if ($lp -ine $wantSvc) {
                    $mismatches.Add("{20190809-47b9-4a1e-82b2-07ccd5323c3f} LocalServer32 => [$lp]，期望 [$wantSvc]")
                }
            } finally {
                $localKey.Dispose()
            }
        }
    } finally {
        $root.Dispose()
    }
    return $mismatches.ToArray()
}

function Invoke-LegacyInstallMigrationCleanup {
    param([string]$TargetInstallRoot, [bool]$AdminMode, [bool]$IsDryRun)
    $legacyCandidates = @(
        "C:\Program Files\LD5_Prod_Env",
        "D:\Game\LD5_Prod_Env"
    )
    $normTarget = [System.IO.Path]::GetFullPath($TargetInstallRoot).TrimEnd('\')
    foreach ($legacy in $legacyCandidates) {
        $normLegacy = [System.IO.Path]::GetFullPath($legacy).TrimEnd('\')
        if ($normLegacy -ieq $normTarget) { continue }
        if (-not (Test-Path -LiteralPath $normLegacy -PathType Container)) { continue }
        $looksLikeKitEnv = (Test-Path -LiteralPath (Join-Path $normLegacy "ld5_kit_bundle") -PathType Container) -or
            (Test-Path -LiteralPath (Join-Path $normLegacy "android-sdk") -PathType Container) -or
            (Test-Path -LiteralPath (Join-Path $normLegacy "jre") -PathType Container)
        if (-not $looksLikeKitEnv) { continue }

        Write-Host "  检测到旧版安装目录：$normLegacy，准备迁出并清理..." -ForegroundColor Yellow
        if ($IsDryRun) {
            Write-Host "  [DryRun] 将检查空闲状态、释放旧目录内空闲 LdVBoxSVC.exe、删除 $normLegacy 并移除旧 PATH 项" -ForegroundColor Yellow
            continue
        }
        if (-not $AdminMode -and $normLegacy.StartsWith("C:\Program Files\", [StringComparison]::OrdinalIgnoreCase)) {
            throw "清理旧目录 $normLegacy 需要管理员权限；请双击 1_一键安装生产环境.bat（自动提权）执行。"
        }
        $activeLd = @(Get-CimInstance Win32_Process -Filter "Name='dnplayer.exe' OR Name='LdVBoxHeadless.exe' OR Name='dnmultiplayer.exe' OR Name='dnmultiplayerex.exe'" -ErrorAction SilentlyContinue)
        if ($activeLd.Count -gt 0) {
            throw "检测到雷电模拟器或多开器仍在运行（共 $($activeLd.Count) 个进程），请先全部关闭后再执行迁移清理。"
        }
        $legacyPrefix = $normLegacy + "\"
        $oldSvcs = @(Get-CimInstance Win32_Process -Filter "Name='LdVBoxSVC.exe'" -ErrorAction SilentlyContinue | Where-Object {
            $_.ExecutablePath -and $_.ExecutablePath.StartsWith($legacyPrefix, [StringComparison]::OrdinalIgnoreCase)
        })
        foreach ($svc in $oldSvcs) {
            Write-Host "  正在停止旧目录中空闲的隔离 LdVBoxSVC.exe (PID=$($svc.ProcessId))..." -ForegroundColor Yellow
            Stop-Process -Id ([int]$svc.ProcessId) -Force -ErrorAction SilentlyContinue
            $deadline = (Get-Date).AddSeconds(5)
            while ((Get-Date) -lt $deadline) {
                if (-not (Get-Process -Id ([int]$svc.ProcessId) -ErrorAction SilentlyContinue)) { break }
                Start-Sleep -Milliseconds 200
            }
        }
        Assert-SubtreeNoReparsePoints $normLegacy
        Remove-Item -LiteralPath $normLegacy -Recurse -Force
        Write-Host "  [OK] 已清理旧安装目录：$normLegacy" -ForegroundColor Green

        $oldJreBin = Join-Path $normLegacy "jre\bin"
        Remove-PathEntryIdempotent -Entry $oldJreBin -TargetScope "User"
        if ($AdminMode) {
            Remove-PathEntryIdempotent -Entry $oldJreBin -TargetScope "Machine"
        }
        Write-Host "  [OK] 已清理旧 PATH 项：$oldJreBin" -ForegroundColor Green
    }
}

function Repair-Ld5ComBaselineIfNeeded {
    param([bool]$AdminMode, [bool]$IsDryRun)
    $stockDir = "C:\Program Files\ldplayerbox"
    $stockSvc = Join-Path $stockDir "LdVBoxSVC.exe"
    $stockVboxC = Join-Path $stockDir "VBoxC.dll"
    $stockProxy = Join-Path $stockDir "VBoxProxyStub.dll"
    if (-not ((Test-Path -LiteralPath $stockSvc -PathType Leaf) -and
              (Test-Path -LiteralPath $stockVboxC -PathType Leaf) -and
              (Test-Path -LiteralPath $stockProxy -PathType Leaf))) {
        Write-Host "  [SKIP] 未检测到原版 C:\Program Files\ldplayerbox，跳过雷电 COM 基线核查" -ForegroundColor Yellow
        return
    }
    $mismatches = @(Get-Ld5ComBaselineMismatches)
    if ($mismatches.Count -eq 0) {
        Write-Host "  [OK] 雷电 5 系统 COM 注册表基线正常（指向 C:\Program Files\ldplayerbox）" -ForegroundColor Green
        return
    }
    Write-Host "  [WARN] 检测到雷电 5 COM 基线偏移（可能指向旧工具包残留路径），正在自动恢复为原版 C:\Program Files\ldplayerbox：" -ForegroundColor Yellow
    foreach ($m in $mismatches) {
        Write-Host "         - $m" -ForegroundColor Yellow
    }
    if ($IsDryRun) {
        Write-Host "  [DryRun] 将恢复 4 个 {20190809-*} COM 注册表项回原版 C:\Program Files\ldplayerbox" -ForegroundColor Yellow
        return
    }
    if (-not $AdminMode) {
        throw "修复系统 COM 注册表基线需要管理员权限；请双击 1_一键安装生产环境.bat（自动提权）执行。"
    }
    $activeLd = @(Get-CimInstance Win32_Process -Filter "Name='dnplayer.exe' OR Name='LdVBoxHeadless.exe' OR Name='dnmultiplayer.exe' OR Name='dnmultiplayerex.exe'" -ErrorAction SilentlyContinue)
    if ($activeLd.Count -gt 0) {
        throw "修复 COM 基线前请先关闭所有雷电模拟器与多开器进程。"
    }
    # Clean any polluted per-user HKCU CLSID overrides first
    $hkcu = [Microsoft.Win32.RegistryKey]::OpenBaseKey("CurrentUser", "Registry64")
    try {
        foreach ($clsid in @(
            "{20190809-26c0-4fe1-bf6f-67f633265bba}",
            "{20190809-c9d2-4f11-a384-53f0cf917214}",
            "{20190809-1807-4249-5ba5-ea42d66af0bf}",
            "{20190809-47b9-4a1e-82b2-07ccd5323c3f}"
        )) {
            $sub = $hkcu.OpenSubKey("Software\Classes\CLSID\$clsid")
            if ($null -ne $sub) {
                $sub.Dispose()
                $hkcu.DeleteSubKeyTree("Software\Classes\CLSID\$clsid", $false)
            }
        }
    } finally {
        $hkcu.Dispose()
    }

    Write-Host "  正在使用原版 C:\Program Files\ldplayerbox 重新注册 COM 组件..."
    $pSvc = Start-Process -FilePath $stockSvc -ArgumentList @("/reregserver") -PassThru -WindowStyle Hidden
    if (-not $pSvc.WaitForExit(15000)) {
        try { $pSvc.Kill() } catch {}
        throw "原版 LdVBoxSVC.exe /reregserver 超时（15 秒）"
    }
    foreach ($dll in @($stockVboxC, $stockProxy)) {
        $pReg = Start-Process -FilePath "regsvr32.exe" -ArgumentList @("/s", "`"$dll`"") -Wait -PassThru -WindowStyle Hidden
        if ($pReg.ExitCode -ne 0) {
            throw "regsvr32 注册失败（退出码 $($pReg.ExitCode)）：$dll"
        }
    }

    $after = @(Get-Ld5ComBaselineMismatches)
    if ($after.Count -gt 0) {
        throw ("COM 基线自动恢复后仍有偏移：" + ($after -join "; "))
    }
    Write-Host "  [OK] 雷电 5 系统 COM 注册表基线已完全恢复回原版 C:\Program Files\ldplayerbox" -ForegroundColor Green
}

function Broadcast-EnvironmentChange {
    try {
        if (-not ("Ld5EnvBroadcast" -as [type])) {
            Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class Ld5EnvBroadcast {
    [DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    public static extern IntPtr SendMessageTimeoutW(
        IntPtr hWnd, uint Msg, UIntPtr wParam, string lParam,
        uint fuFlags, uint uTimeout, out UIntPtr lpdwResult);
}
"@
        }
        $result = [UIntPtr]::Zero
        [Ld5EnvBroadcast]::SendMessageTimeoutW([IntPtr]0xffff, 0x001A, [UIntPtr]::Zero, "Environment", 0x0002, 5000, [ref]$result) | Out-Null
    } catch {
        # Non-fatal on headless/restricted sessions
    }
}

function Find-WorkingPython {
    $candidates = New-Object System.Collections.Generic.List[string]
    $inPath = Get-Command "python.exe" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($inPath -and (Test-Path -LiteralPath $inPath.Source -PathType Leaf)) {
        $candidates.Add($inPath.Source)
    }
    foreach ($p in @(
        "C:\Program Files\Python313\python.exe",
        "C:\Program Files\Python312\python.exe",
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe")
    )) {
        if ($p -and (Test-Path -LiteralPath $p -PathType Leaf) -and -not $candidates.Contains($p)) {
            $candidates.Add($p)
        }
    }
    $best = $null
    foreach ($exe in $candidates) {
        try {
            $verRes = Invoke-NativeCaptured -FilePath $exe -Arguments @("--version")
            $out = $verRes.Output.Trim()
            $mm = Parse-MajorMinor $out
            $obj = New-Object PSObject -Property @{
                Path    = $exe
                Version = $out
                Major   = $mm[0]
                Minor   = $mm[1]
            }
            if ($null -eq $best -or (Compare-MajorMinor @($obj.Major, $obj.Minor) @($best.Major, $best.Minor)) -gt 0) {
                $best = $obj
            }
        } catch {
            continue
        }
    }
    return $best
}

function Find-Pwsh {
    $cmd = Get-Command "pwsh.exe" -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd -and (Test-Path -LiteralPath $cmd.Source -PathType Leaf)) { return $cmd.Source }
    if (Test-Path -LiteralPath "C:\Program Files\PowerShell\7\pwsh.exe" -PathType Leaf) {
        return "C:\Program Files\PowerShell\7\pwsh.exe"
    }
    return $null
}

function Ensure-LdpPythonPackages {
    param([string]$PythonExe)
    $reqPath = Join-Path $KitDir "requirements.txt"
    if (-not (Test-Path -LiteralPath $reqPath -PathType Leaf)) {
        $reqPath = Join-Path $AppDir "requirements.txt"
    }
    if (-not (Test-Path -LiteralPath $reqPath -PathType Leaf)) {
        Write-Host "  [WARN] 未找到 requirements.txt，跳过 Python 依赖检查。" -ForegroundColor Yellow
        return
    }
    $checkRes = Invoke-NativeCaptured -FilePath $PythonExe -Arguments @("-c", "import importlib.util; mods=['fastapi','uvicorn','cv2','cryptography','httpx','loguru','pydantic','websockets']; miss=[m for m in mods if importlib.util.find_spec(m) is None]; print('OK' if not miss else 'MISSING:' + ','.join(miss))")
    $checkOut = $checkRes.Output.Trim()
    if ($checkOut -eq "OK") {
        Write-Host "  [OK] LDPlyaer2 核心 Python 依赖已就绪 ($PythonExe)" -ForegroundColor Green
        return
    }
    Write-Host "  检测到缺失依赖 ($checkOut)，准备按哈希锁安装..." -ForegroundColor Yellow
    if ($DryRun) {
        Write-Host "  [DryRun] 将使用 $PythonExe 安装 $reqPath" -ForegroundColor Yellow
        return
    }
    $wheelDir = Join-Path $KitDir "wheelhouse"
    $pyVerRes = Invoke-NativeCaptured -FilePath $PythonExe -Arguments @("-c", "import sys; print('{0}.{1}'.format(sys.version_info[0], sys.version_info[1]))")
    $pyVer = $pyVerRes.Output.Trim()
    $installed = $false
    if ((Test-Path -LiteralPath $wheelDir -PathType Container) -and ($pyVer -eq "3.13")) {
        Write-Host "  正在从本地离线 wheelhouse 极速安装（--require-hashes）..."
        $rcOff = Invoke-NativeStreaming -FilePath $PythonExe -Arguments @(
            "-m", "pip", "install",
            "--disable-pip-version-check",
            "--no-index",
            "--find-links", $wheelDir,
            "--require-hashes",
            "-r", $reqPath
        )
        if ($rcOff -eq 0) {
            $installed = $true
        } else {
            Write-Host "  [WARN] 离线 wheelhouse 安装返回非零 ($rcOff)，尝试走国内镜像（$PipIndexUrl）回退..." -ForegroundColor Yellow
        }
    }
    if (-not $installed) {
        $onlineArgs = @(
            "-m", "pip", "install",
            "--disable-pip-version-check",
            "--require-hashes"
        )
        if ($PipIndexUrl) {
            $onlineArgs += @("-i", $PipIndexUrl)
        }
        $onlineArgs += @("-r", $reqPath)
        Write-Host "  正在通过国内镜像安装哈希锁依赖 ($PipIndexUrl)..."
        $rcOn = Invoke-NativeStreaming -FilePath $PythonExe -Arguments $onlineArgs
        if ($rcOn -ne 0) {
            throw "Python 依赖安装失败（退出码 $rcOn），请检查网络/镜像源或离线 Python 3.13 wheelhouse"
        }
    }
    Write-Host "  [OK] LDPlyaer2 哈希锁依赖安装完成 ($PythonExe)" -ForegroundColor Green
}

$isAdmin = Test-IsAdmin
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  LDPlayer2 生产机前置环境一键安装程序" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "部署包来源 : $KitDir"
Write-Host "本地安装到 : $InstallRoot"
Write-Host "控制台目录 : $AppDir"
Write-Host "雷电目录   : $LdPlayerDir"
Write-Host "管理员权限 : $isAdmin"
if ($DryRun) { Write-Host "运行模式   : Dry-Run 仅预览（不会写入磁盘或注册表）" -ForegroundColor Yellow }

Assert-SafeLocalInstallRoot $InstallRoot

if (-not $DryRun -and -not $isAdmin) {
    foreach ($pfRoot in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if ($pfRoot) {
            $pfNorm = [System.IO.Path]::GetFullPath($pfRoot).TrimEnd('\') + '\'
            if ($InstallRoot.StartsWith($pfNorm, [StringComparison]::OrdinalIgnoreCase)) {
                throw "目标目录位于 Program Files 下（$InstallRoot），需要管理员权限；请双击 1_一键安装生产环境.bat 或以管理员身份运行。"
            }
        }
    }
}

if (-not $DryRun) {
    New-Item -ItemType Directory -Force -Path $InstallRoot | Out-Null
}

# Step 0: Migrate/cleanup legacy directory and repair LD5 COM baseline if drifted
if ($EnvScope -ne "None") {
    Write-Step "0/6 检查旧版目录迁移清理与雷电 5 系统 COM 基线"
    if ($SkipLegacyCleanup) {
        Write-Host "  [SKIP] 已通过 -SkipLegacyCleanup 跳过旧目录迁移清理" -ForegroundColor Yellow
    } else {
        Invoke-LegacyInstallMigrationCleanup -TargetInstallRoot $InstallRoot -AdminMode $isAdmin -IsDryRun ([bool]$DryRun)
    }
    if ($SkipComRepair) {
        Write-Host "  [SKIP] 已通过 -SkipComRepair 跳过雷电 5 COM 基线核查与修复" -ForegroundColor Yellow
    } else {
        Repair-Ld5ComBaselineIfNeeded -AdminMode $isAdmin -IsDryRun ([bool]$DryRun)
    }
}

# Step 1: Portable Android SDK + Minimal JRE
Write-Step "1/6 部署便携 Android SDK (aapt2 + apksigner) 与精简 JRE (32 MB)"
$sdkDst = Join-Path $InstallRoot "android-sdk"
$jreDst = Join-Path $InstallRoot "jre"
Copy-MirrorDirectory -Source (Join-Path $KitDir "payload\android-sdk") -Destination $sdkDst -Label "便携 Android SDK"
Copy-MirrorDirectory -Source (Join-Path $KitDir "payload\jre") -Destination $jreDst -Label "精简 JRE"

# Step 2: Standalone LD5 Ops Kit Bundle
Write-Step "2/6 部署 LD5 独立只读优化工具包 (ld5_kit_bundle)"
$bundleDst = Join-Path $InstallRoot "ld5_kit_bundle"
Copy-MirrorDirectory -Source (Join-Path $KitDir "payload\ld5_kit_bundle") -Destination $bundleDst -Label "ld5_kit_bundle"

# Step 3: Ready-to-upload artifacts
Write-Step "3/6 部署成品分发物料 (NF_Executor APK + super-evolution.xsp)"
$artSrc = Join-Path $KitDir "artifacts"
$artDst = Join-Path $InstallRoot "artifacts"
if ($SkipArtifacts) {
    Write-Host "  [SKIP] 已通过 -SkipArtifacts 跳过物料拷贝" -ForegroundColor Yellow
} elseif (Test-Path -LiteralPath $artSrc -PathType Container) {
    Copy-MirrorDirectory -Source $artSrc -Destination $artDst -Label "成品物料"
} else {
    Write-Host "  [WARN] 部署包内未附带 artifacts 目录，跳过物料拷贝" -ForegroundColor Yellow
}

$installerHashes = Read-Sha256SumsFile (Join-Path $KitDir "installers\SHA256SUMS.txt")

# Step 4: PowerShell 7.2+ (pwsh)
Write-Step "4/6 检查 PowerShell 7.2+ (pwsh)"
$pwshExe = Find-Pwsh
$pwshReady = $false
if ($pwshExe) {
    $verRes = Invoke-NativeCaptured -FilePath $pwshExe -Arguments @("--version")
    $ver = $verRes.Output.Trim()
    if ((Compare-MajorMinor (Parse-MajorMinor $ver) @(7, 2)) -ge 0) {
        Write-Host "  [OK] 已检测到满足要求的 PowerShell：$ver ($pwshExe)" -ForegroundColor Green
        $pwshReady = $true
    } else {
        Write-Host "  [WARN] 检测到较旧版本 PowerShell：$ver ($pwshExe)" -ForegroundColor Yellow
    }
}

if ($pwshReady) {
    # Already satisfied
} elseif ($SkipPwsh -or -not $InstallPwsh) {
    Write-Host "  [INFO] 未检测到 PowerShell 7.2+，已按默认约定留由用户自行安装 pwsh（如需脚本自动代装可显式传 -InstallPwsh）。" -ForegroundColor Yellow
} else {
    $msi = Get-ChildItem -LiteralPath (Join-Path $KitDir "installers") -Filter "PowerShell-7.*-win-x64.msi" -File -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First 1
    if ($DryRun) {
        if ($msi) {
            Write-Host "  [DryRun] 将静默安装离线包：$($msi.FullName)" -ForegroundColor Yellow
        } else {
            Write-Host "  [DryRun] 将通过 winget 安装 Microsoft.PowerShell" -ForegroundColor Yellow
        }
    } elseif ($msi) {
        if (-not $isAdmin) {
            throw "安装 PowerShell 7 MSI 需要管理员权限；请右键以管理员身份运行 1_一键安装生产环境.bat"
        }
        if ($installerHashes.ContainsKey($msi.Name)) {
            Assert-FileSha256 -FilePath $msi.FullName -ExpectedHash $installerHashes[$msi.Name]
            Write-Host "  [OK] 离线 MSI SHA-256 核验通过：$($msi.Name)" -ForegroundColor Green
        }
        Write-Host "  正在静默安装 $($msi.Name)（约 20-40 秒）..."
        $msiArgs = @("/i", "`"$($msi.FullName)`"", "/qn", "/norestart", "ADD_PATH=1", "ENABLE_PSREMOTING=0", "REGISTER_MANIFEST=1")
        $proc = Start-Process -FilePath "msiexec.exe" -ArgumentList $msiArgs -Wait -PassThru
        if ($proc.ExitCode -ne 0 -and $proc.ExitCode -ne 3010) {
            throw "PowerShell 7 MSI 安装失败（退出码 $($proc.ExitCode)）"
        }
        Refresh-ProcessPathFromRegistry
        Write-Host "  [OK] PowerShell 7 安装完成" -ForegroundColor Green
    } else {
        $winget = Get-Command "winget.exe" -CommandType Application -ErrorAction SilentlyContinue
        if (-not $winget) {
            throw "缺少离线 PowerShell 7 MSI 且本机无 winget.exe，请先安装 PowerShell 7.4 LTS"
        }
        Write-Host "  未找到离线 MSI，尝试通过 winget 安装 Microsoft.PowerShell..."
        $rcWinget = Invoke-NativeStreaming -FilePath $winget.Source -Arguments @("install", "--id", "Microsoft.PowerShell", "--exact", "--source", "winget", "--accept-package-agreements", "--accept-source-agreements")
        if ($rcWinget -ne 0) {
            throw "winget 安装 PowerShell 7 失败（退出码 $rcWinget）"
        }
        Refresh-ProcessPathFromRegistry
    }
}

# Step 5: Python 3.12-3.13 + LDPlyaer2 hash-locked packages
Write-Step "5/6 检查并安装 Python 3.13.12 与 LDPlyaer2 依赖"
$targetPythonExe = $null
if ($SkipPython) {
    Write-Host "  [SKIP] 已通过 -SkipPython 跳过 Python 检查与安装" -ForegroundColor Yellow
} else {
    $pyInfo = Find-WorkingPython
    $needPython = $true
    if ($pyInfo -and $pyInfo.Major -eq 3 -and $pyInfo.Minor -ge 12 -and $pyInfo.Minor -le 13) {
        Write-Host "  [OK] 已检测到满足要求的 Python：$($pyInfo.Version) ($($pyInfo.Path))" -ForegroundColor Green
        $targetPythonExe = $pyInfo.Path
        $needPython = $false
    } elseif ($pyInfo) {
        Write-Host "  当前系统 Python 为 $($pyInfo.Version)（ops_kit 硬盘瘦身要求 >= 3.12），准备安装 Python 3.13.12..." -ForegroundColor Yellow
    } else {
        Write-Host "  未检测到 Python，准备安装 Python 3.13.12..." -ForegroundColor Yellow
    }

    if ($needPython) {
        $pyExe = Get-ChildItem -LiteralPath (Join-Path $KitDir "installers") -Filter "python-3.13.*-amd64.exe" -File -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First 1
        if ($DryRun) {
            if ($pyExe) {
                Write-Host "  [DryRun] 将静默安装离线 Python：$($pyExe.FullName)" -ForegroundColor Yellow
            } else {
                Write-Host "  [DryRun] 将通过 winget 安装 Python.Python.3.13" -ForegroundColor Yellow
            }
        } elseif ($pyExe) {
            if ($installerHashes.ContainsKey($pyExe.Name)) {
                Assert-FileSha256 -FilePath $pyExe.FullName -ExpectedHash $installerHashes[$pyExe.Name]
                Write-Host "  [OK] 离线 Python 安装包 SHA-256 核验通过：$($pyExe.Name)" -ForegroundColor Green
            }
            $allUsers = if ($isAdmin) { "1" } else { "0" }
            $pyArgs = @("/quiet", "InstallAllUsers=$allUsers", "PrependPath=1", "Include_pip=1", "Include_launcher=1", "Include_test=0", "Shortcuts=0")
            Write-Host "  正在静默安装 $($pyExe.Name)（约 20-40 秒）..."
            $proc = Start-Process -FilePath $pyExe.FullName -ArgumentList $pyArgs -Wait -PassThru
            if ($proc.ExitCode -ne 0) {
                throw "Python 3.13 安装失败（退出码 $($proc.ExitCode)）"
            }
            Refresh-ProcessPathFromRegistry
            $pyAfter = Find-WorkingPython
            if ($null -eq $pyAfter -or $pyAfter.Minor -lt 12) {
                throw "Python 3.13 安装完成后仍未定位到 python.exe，请重开终端复查"
            }
            $targetPythonExe = $pyAfter.Path
            Write-Host "  [OK] Python 安装完成：$($pyAfter.Version) ($targetPythonExe)" -ForegroundColor Green
        } else {
            $winget = Get-Command "winget.exe" -CommandType Application -ErrorAction SilentlyContinue
            if (-not $winget) {
                throw "缺少离线 Python 3.13 安装包且本机无 winget.exe"
            }
            $rcWingetPy = Invoke-NativeStreaming -FilePath $winget.Source -Arguments @("install", "--id", "Python.Python.3.13", "--exact", "--source", "winget", "--accept-package-agreements", "--accept-source-agreements")
            if ($rcWingetPy -ne 0) {
                throw "winget 安装 Python 3.13 失败（退出码 $rcWingetPy）"
            }
            Refresh-ProcessPathFromRegistry
            $pyAfter = Find-WorkingPython
            if ($pyAfter) { $targetPythonExe = $pyAfter.Path }
        }
    }
}

if (-not $SkipPip -and $targetPythonExe) {
    Ensure-LdpPythonPackages -PythonExe $targetPythonExe
    $venvDir = Join-Path $AppDir ".venv"
    $venvPy = Join-Path $venvDir "Scripts\python.exe"
    if ($SetupVenv -or (Test-Path -LiteralPath $venvPy -PathType Leaf)) {
        if (-not (Test-Path -LiteralPath $venvPy -PathType Leaf)) {
            if ($DryRun) {
                Write-Host "  [DryRun] 将在 $venvDir 创建虚拟环境" -ForegroundColor Yellow
            } else {
                Write-Host "  正在为 $AppDir 创建 .venv 虚拟环境..."
                & $targetPythonExe -m venv $venvDir
                if ($LASTEXITCODE -ne 0) { throw "创建 .venv 失败" }
            }
        }
        if (Test-Path -LiteralPath $venvPy -PathType Leaf) {
            Ensure-LdpPythonPackages -PythonExe $venvPy
        }
    }
}

# Step 6: Persistent environment variables (NEVER touch ADB_SERVER_SOCKET)
Write-Step "6/6 配置持久化环境变量（LDPLAYER2_ANDROID_SDK_ROOT / JAVA_HOME / PATH）"
$scopesToWrite = New-Object System.Collections.Generic.List[string]
if ($EnvScope -eq "Auto") {
    $scopesToWrite.Add("User")
    if ($isAdmin) { $scopesToWrite.Add("Machine") }
} elseif ($EnvScope -eq "User" -or $EnvScope -eq "Machine") {
    $scopesToWrite.Add($EnvScope)
}

if ($DryRun) {
    Write-Host "  [DryRun] 将向作用域 [$($scopesToWrite -join ', ')] 写入：" -ForegroundColor Yellow
    Write-Host "    LDPLAYER2_ANDROID_SDK_ROOT = $sdkDst"
    Write-Host "    JAVA_HOME                  = $jreDst"
    Write-Host "    PATH += $(Join-Path $jreDst 'bin')"
} elseif ($scopesToWrite.Count -eq 0) {
    Write-Host "  [SKIP] EnvScope=None，仅在当前进程生效（不写系统/用户注册表）" -ForegroundColor Yellow
    $env:LDPLAYER2_ANDROID_SDK_ROOT = $sdkDst
    $env:JAVA_HOME = $jreDst
    $env:PATH = "$(Join-Path $jreDst 'bin');$env:PATH"
} else {
    foreach ($sc in $scopesToWrite) {
        [Environment]::SetEnvironmentVariable("LDPLAYER2_ANDROID_SDK_ROOT", $sdkDst, $sc)
        [Environment]::SetEnvironmentVariable("JAVA_HOME", $jreDst, $sc)
        Add-PathEntryIdempotent -Entry (Join-Path $jreDst "bin") -TargetScope $sc
        if (Test-Path -LiteralPath "C:\Program Files\PowerShell\7\pwsh.exe" -PathType Leaf) {
            Add-PathEntryIdempotent -Entry "C:\Program Files\PowerShell\7" -TargetScope $sc
        }
        if ($targetPythonExe) {
            $pyDir = Split-Path -Parent $targetPythonExe
            $pyScripts = Join-Path $pyDir "Scripts"
            Add-PathEntryIdempotent -Entry $pyDir -TargetScope $sc -Prepend
            if (Test-Path -LiteralPath $pyScripts -PathType Container) {
                Add-PathEntryIdempotent -Entry $pyScripts -TargetScope $sc -Prepend
            }
        }
        Write-Host "  [OK] 已写入 $sc 级环境变量" -ForegroundColor Green
    }
    $env:LDPLAYER2_ANDROID_SDK_ROOT = $sdkDst
    $env:JAVA_HOME = $jreDst
    Refresh-ProcessPathFromRegistry
    Broadcast-EnvironmentChange
}

if ($DryRun) {
    Write-Host ""
    Write-Host "[DryRun] 预览结束，未做任何写入。" -ForegroundColor Yellow
    exit 0
}

# Final self-check
$checkScript = Join-Path $PSScriptRoot "check_prod_env.ps1"
if (Test-Path -LiteralPath $checkScript -PathType Leaf) {
    & $checkScript -EnvRoot $InstallRoot -AppDir $AppDir -LdPlayerDir $LdPlayerDir -KitDir $KitDir
    exit $LASTEXITCODE
}
exit 0
