#Requires -Version 7.2
<#
.SYNOPSIS
    开发机侧一键向生产 SMB 映射盘（Y:\Game）推送离线环境包与/或部署新版 LDPlyaer2。
.DESCRIPTION
    默认处于只读 Dry-Run 预览模式（不写入 Y:），必须显式传入 -Execute 才会真正写入。
    严格遵守 docs/branch-and-release.md 第 4 节安全部署流程：
    - -SyncEnvKit：仅同步 ..\prod_deploy_kit\ 到 Y:\Game\LD5_Prod_Env_Kit\（不碰运行中的 Y:\Game\LDPlyaer2）
    - -DeployApp ：核对依赖锁 -> 检查 main 与 frontend/dist -> sync_project_from_network.bat --no-build
                   -> 两步 robocopy 同步 frontend/dist -> SHA-256 核对与受保护文件检查
#>
[CmdletBinding()]
param(
    [string]$EnvKitSource = "",
    [string]$TargetEnvKitDir = "Y:\Game\LD5_Prod_Env_Kit",
    [string]$TargetAppDir = "Y:\Game\LDPlyaer2",
    [switch]$SyncEnvKit,
    [switch]$DeployApp,
    [switch]$AllowNonMain,
    [switch]$Execute
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$WorkspaceRoot = Split-Path -Parent $RepoRoot

if (-not $SyncEnvKit -and -not $DeployApp) {
    throw "请至少指定 -SyncEnvKit 或 -DeployApp 之一（例如：.\scripts\deploy_to_prod.ps1 -SyncEnvKit 或加上 -DeployApp；默认 Dry-Run，加 -Execute 落盘）。"
}

if (-not $EnvKitSource) {
    $EnvKitSource = Join-Path $WorkspaceRoot "prod_deploy_kit"
}
$EnvKitSource = [System.IO.Path]::GetFullPath($EnvKitSource)

function Write-Stage {
    param([string]$Message)
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Invoke-RobocopyChecked {
    param([string[]]$RoboArgs, [string]$Label)
    & robocopy.exe @RoboArgs | Out-Host
    $rc = $LASTEXITCODE
    if ($rc -ge 8) {
        throw "$Label 失败（robocopy 退出码 $rc）"
    }
    return $rc
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  LDPlayer2 生产部署工具" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host ("运行模式     : {0}" -f $(if ($Execute) { "EXECUTE（将写入目标路径）" } else { "DRY-RUN（仅只读预览，不写入）" })) -ForegroundColor $(if ($Execute) { "Yellow" } else { "Green" })
Write-Host "同步环境包   : $SyncEnvKit ($EnvKitSource -> $TargetEnvKitDir)"
Write-Host "部署新版代码 : $DeployApp ($RepoRoot -> $TargetAppDir)"

if ($SyncEnvKit) {
    Write-Stage "同步离线生产环境安装包 -> $TargetEnvKitDir"
    if (-not (Test-Path -LiteralPath (Join-Path $EnvKitSource "kit-manifest.json") -PathType Leaf)) {
        throw "未找到已构建的生产环境部署包：$EnvKitSource`n请先运行：.\scripts\build_prod_env_kit.ps1"
    }
    $targetParent = Split-Path -Parent $TargetEnvKitDir
    if (-not (Test-Path -LiteralPath $targetParent -PathType Container)) {
        throw "目标父目录不可访问：$targetParent（请检查 Y:\ 网络盘连接）"
    }
    $roboArgs = @($EnvKitSource, $TargetEnvKitDir, "/MIR", "/XJ", "/FFT", "/R:2", "/W:2", "/COPY:DAT", "/DCOPY:DAT", "/NP")
    if (-not $Execute) {
        $roboArgs += "/L"
    }
    $rc = Invoke-RobocopyChecked -RoboArgs $roboArgs -Label "同步环境包"
    if ($Execute) {
        Write-Host "  [OK] 离线环境包已同步至 $TargetEnvKitDir (rc=$rc)" -ForegroundColor Green
        Write-Host "  下一步：到生产机打开 D:\Game\LD5_Prod_Env_Kit\ 并双击 1_一键安装生产环境.bat" -ForegroundColor Cyan
    } else {
        Write-Host "  [DryRun] 环境包同步预览完成 (rc=$rc)，未写入任何文件。" -ForegroundColor Yellow
    }
}

if ($DeployApp) {
    Write-Stage "校验 LDPlyaer2 生产代码部署前置条件"
    if (-not (Test-Path -LiteralPath $TargetAppDir -PathType Container)) {
        throw "生产目录不可访问：$TargetAppDir"
    }

    # 1. Verify branch is clean main unless explicitly overridden
    if (Test-Path -LiteralPath (Join-Path $RepoRoot ".git")) {
        $branch = (& git -C $RepoRoot branch --show-current).Trim()
        $dirty = (& git -C $RepoRoot status --short)
        if (-not $AllowNonMain -and $branch -ne "main") {
            throw "当前分支为 '$branch'，按 docs/branch-and-release.md 规定请先同步纯净 main 再部署（或显式传 -AllowNonMain）。"
        }
        if ($dirty) {
            throw "工作区存在未提交改动，拒绝部署：`n$($dirty -join "`n")"
        }
        Write-Host "  [OK] Git 分支校验通过：$branch（工作区干净）" -ForegroundColor Green
    }

    # 2. Verify frontend/dist built locally
    $distDir = Join-Path $RepoRoot "frontend\dist"
    $distIndex = Join-Path $distDir "index.html"
    if (-not (Test-Path -LiteralPath $distIndex -PathType Leaf)) {
        throw "本机缺少已构建的前端产物：$distIndex`n请先运行：npm.cmd --prefix frontend run build"
    }
    Write-Host "  [OK] 本机前端构建产物存在：$distIndex" -ForegroundColor Green

    # 3. Compare dependency lockfile hashes with production
    foreach ($lockRel in @("requirements.txt", "frontend\package.json", "frontend\package-lock.json")) {
        $srcLock = Join-Path $RepoRoot $lockRel
        $dstLock = Join-Path $TargetAppDir $lockRel
        if ((Test-Path -LiteralPath $srcLock -PathType Leaf) -and (Test-Path -LiteralPath $dstLock -PathType Leaf)) {
            $hSrc = (Get-FileHash -LiteralPath $srcLock -Algorithm SHA256).Hash
            $hDst = (Get-FileHash -LiteralPath $dstLock -Algorithm SHA256).Hash
            if ($hSrc -eq $hDst) {
                Write-Host "  [OK] 依赖锁一致：$lockRel" -ForegroundColor Green
            } else {
                Write-Host "  [WARN] 依赖锁与生产不一致：$lockRel（部署后请在生产机同步安装依赖）" -ForegroundColor Yellow
            }
        }
    }

    # 4. Run sync_project_from_network.bat --no-build (with --dry-run when not Execute)
    Write-Stage "同步后端与核心代码（严格排除 config.json / core_agent.json / data / LDPlayer2.py）"
    $prevSrc = $env:LDP_SYNC_SOURCE_DIR
    $prevDst = $env:LDP_SYNC_TARGET_DIR
    $prevPause = $env:LDP_SYNC_PAUSE_ON_DONE
    try {
        $env:LDP_SYNC_SOURCE_DIR = $RepoRoot
        $env:LDP_SYNC_TARGET_DIR = $TargetAppDir
        $env:LDP_SYNC_PAUSE_ON_DONE = "0"
        $syncBat = Join-Path $PSScriptRoot "sync_project_from_network.bat"
        $cmdLine = if ($Execute) { "`"$syncBat`" --no-build" } else { "`"$syncBat`" --dry-run --no-build" }
        & cmd.exe /d /c $cmdLine
        if ($LASTEXITCODE -ne 0) {
            throw "sync_project_from_network.bat 失败（退出码 $LASTEXITCODE）"
        }
    } finally {
        $env:LDP_SYNC_SOURCE_DIR = $prevSrc
        $env:LDP_SYNC_TARGET_DIR = $prevDst
        $env:LDP_SYNC_PAUSE_ON_DONE = $prevPause
    }

    # 5. Two-step safe frontend/dist sync
    Write-Stage "两步安全同步本机编译产物 frontend\dist"
    $assetsSrc = Join-Path $distDir "assets"
    $assetsDst = Join-Path $TargetAppDir "frontend\dist\assets"
    $distDst = Join-Path $TargetAppDir "frontend\dist"

    $step1Args = @($assetsSrc, $assetsDst, "/E", "/FFT", "/R:2", "/W:2", "/COPY:DAT", "/DCOPY:DAT", "/NP")
    $step2Args = @($distDir, $distDst, "/MIR", "/FFT", "/R:2", "/W:2", "/COPY:DAT", "/DCOPY:DAT", "/NP")
    if (-not $Execute) {
        $step1Args += "/L"
        $step2Args += "/L"
    }
    $null = Invoke-RobocopyChecked -RoboArgs $step1Args -Label "同步 frontend/dist/assets"
    $null = Invoke-RobocopyChecked -RoboArgs $step2Args -Label "镜像同步 frontend/dist"

    if ($Execute) {
        # 6. Verify key files SHA-256 and protected files intact
        Write-Stage "部署后 SHA-256 与受保护文件复核"
        foreach ($relVerify in @("backend\api.py", "run_core_agent.py", "frontend\dist\index.html")) {
            $h1 = (Get-FileHash -LiteralPath (Join-Path $RepoRoot $relVerify) -Algorithm SHA256).Hash
            $h2 = (Get-FileHash -LiteralPath (Join-Path $TargetAppDir $relVerify) -Algorithm SHA256).Hash
            if ($h1 -ne $h2) {
                throw "部署复核失败，文件 SHA-256 不一致：$relVerify"
            }
            Write-Host "  [OK] SHA-256 校验一致：$relVerify" -ForegroundColor Green
        }
        foreach ($protected in @("config.json", "core_agent.json", "data")) {
            if (Test-Path -LiteralPath (Join-Path $TargetAppDir $protected)) {
                Write-Host "  [OK] 生产受保护资产完好：$protected" -ForegroundColor Green
            }
        }
        Write-Host ""
        Write-Host "生产代码部署完成！若刚安装完新环境变量，请重启生产机的后端与核心窗口以加载新环境。" -ForegroundColor Green
    } else {
        Write-Host ""
        Write-Host "[DryRun] 生产代码部署预览完成，未向 $TargetAppDir 写入任何文件。" -ForegroundColor Yellow
    }
}
exit 0
