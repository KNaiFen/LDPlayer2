# LDPlayer2 控制台

LDPlayer2 控制台用于集中管理 Windows 多开雷电模拟器（LDPlayer）的自动化运行计划。你可以通过浏览器查看多台机器上的模拟器状态、实时与历史预览图、按计划分时段自动调度，并配置卡死识别、自动重启和邮件告警通知。

> 后端启动后默认**不会**自动执行任务。只有在浏览器控制台点击“启动任务中心”（或在设置中显式开启开机自动运行）后，才会真正启动、退出或操作 LDPlayer 模拟器。

## 它能做什么

- **多机集中管理**：支持本机单机运行，也支持公网控制台 + 多台远程核心机器（核心端主动连接后端，无需核心机器拥有公网 IP）。
- **分时段多轮调度**：按运行计划（Plan）、模式序列（Mode Sequence）与节点级时间窗口自动调度，支持优先级、冷却时间、多轮循环及启动后主动任务（启动应用、等待、点击）。
- **卡死识别与自愈**：在核心机器本地通过截图识别判断正常/卡死/异常画面，按规则自动点击、成功退出或重启模拟器。
- **实时预览与时间轴**：支持节点卡片持久预览与手动刷新、交互式实时直播（支持 H.264/JPEG WebSocket 推流与键鼠操控，旧端自动回退 1 秒级 HTTP 轮询）和 7 天节点事件回看。时间线可按自然日筛选、在宽幅放大悬浮窗中精细浏览，悬停事件可看当天序次。
- **运维自动化与分发中心**：内置独立「运维」主页签（10 子页），支持统一动态槽位维护队列与双向 Launch Gate、宿主机雷电虚拟机管理（全量扫描、复制现有虚拟机并导入脚本配置/预设与自动登号联动、单机改名与停机批量改硬件规格、受控删除与自动注销）、多渠道可视化「登号模板」（在线抓屏取点/取控件/框选参考图、一次性内存凭据自动登号与 `waiting_manual` 人工直播接管）、可视化脚本配置与批量全量/局部推送、手动/定时维护窗虚拟机硬盘瘦身与验活后备份清理、LD5 Vulkan 性能优化/隐身/优雅退场/客机裁剪/宿主机 8 键去广告、独立实例配置守护（黄金基线、语义哈希防断电重置与键级差异）、实时内存压力体检与配额对比、物料版本库与通用 APK/脚本批量分发，并提供子系统健康监控与脱敏诊断包导出。
- **独立代理网关**：支持 Core 级 Shadowsocks→SOCKS5/Direct 独立代理网关托管、出口健康探测、VPS DDNS 同步与节点端口/线路绑定，Core 源码重启不中断转发。
- **历史查询**：卡死截图可按节点和类型筛选；卡死截图与最近事件历史自动补全最新 2,000 条，可继续分批加载。
- **配置安全与通知**：支持网页端热更新配置、保存前差异预览、分页查看和回滚备份、损坏自愈、SMTP 邮件告警和日报通知，以及 Windows 模拟器 CPU 单核亲和性。

## 运行环境

- **操作系统**：Windows（已安装雷电模拟器，并可用 `ldconsole.exe` / `ld.exe` 正常控制）。
- **Python**：3.11、3.12 或 3.13（若核心机接入 LD5 独立工具包 `ld5_kit_bundle/`，工具包要求 Python 3.12+ 与 PowerShell 7.2+）。
- **Node.js**：Node.js 20.19+ 或 22.12+（仅构建网页前端时需要；纯远程核心机器不需要 Node.js）。
- **Android SDK 与 Java（可选）**：仅在使用网页 APK 上传/验签与批量安装时需要，在后端与执行安装的核心机配置 `LDPLAYER2_ANDROID_SDK_ROOT` 与 `JAVA_HOME` 即可（缺工具时不影响 `.xsp`/`.lua` 脚本分发）。
- **终端**：PowerShell。
- **默认端口**：控制台 Web 与后端服务共用 `8000` 端口。

## 安装与部署

### 方式一：本机单机部署（最常用）

适合控制台后端、网页界面与 LDPlayer 运行在同一台 Windows 机器上的场景。

1. 进入项目根目录，安装依赖并构建网页前端：

```powershell
python -m pip install --require-hashes -r .\requirements.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
```

2. 从模板创建后端配置文件 `config.json` 并按本机实际修改：

```powershell
Copy-Item .\config.example.json .\config.json
```

关键必填项：

- `console.auth_username` / `console.auth_password`：登录控制台的账号与密码（模板故意留空，没有默认密码）。若后端监听非本机地址（如 `0.0.0.0`），密码长度至少 12 位，且不能是纯数字或与用户名相同。
- `cores[0].paths`：改为你本机 LDPlayer 的真实可执行文件与截图目录路径。
- `cores[0].token`：核心端连接后端的密钥（至少 32 字节随机数据生成的 43～256 位 URL-safe 字符串；也可启动后在网页 Settings 新增或轮换时点击按钮生成）。
- `cores[0].ops`（可选）：配置 LD5 独立工具包目录（`toolkit_dir`）、隐身启动、优雅退场、维护并发、Vulkan 性能优化模式及定时瘦身维护窗；旧配置可省略，功能开关默认关闭。
- `nodes`：检查各节点的 `core_id`（对应 `cores[].id`，示例为 `Core_1`）、`node_id`（模拟器编号，`id` 须等于 `node_id`）、`plan_id`（使用的运行计划）与 `automation_enabled`（是否参与自动调度）。

3. 从模板创建核心代理配置文件 `core_agent.json`：

```powershell
Copy-Item .\core_agent.example.json .\core_agent.json
```

本机 HTTP 部署参考配置：

```json
{
  "core_id": "Core_1",
  "backend_ws_url": "ws://127.0.0.1:8000/core/ws",
  "backend_http_url": "http://127.0.0.1:8000",
  "token": "<与 config.json 中 cores[0].token 一致>",
  "ca_cert": null,
  "paths": {
    "dnconsole": "D:/Game/LEIDIAN/LDPlayer4/dnconsole.exe",
    "ldconsole": "D:/Game/LEIDIAN/LDPlayer4/ldconsole.exe",
    "ldexe": "D:/Game/LEIDIAN/LDPlayer4/ld.exe",
    "adb": "D:/Game/LEIDIAN/LDPlayer4/adb.exe",
    "temp_folder": "D:/Game/LEIDIAN/Temp",
    "output_folder": "D:/Game/LEIDIAN/TB",
    "temp_screenshots": "C:/Users/你的用户名/Documents/leidian/Pictures/Temp_Screenshots"
  },
  "global_settings": {
    "fps": 25,
    "audio": 1,
    "fastplay": 1,
    "cleanmode": 1
  },
  "cpu_affinity_enabled": false,
  "auto_restart": {
    "enabled": false,
    "debounce_seconds": 5
  }
}
```

> 路径安全要求：`temp_folder` 的末级目录名必须是 `Temp`，`temp_screenshots` 的末级目录名必须是 `Temp_Screenshots`，两者不能相同或互相嵌套。

4. 首次部署时，为上述两个专用临时目录写入安全所有权标记（避免清理功能误删其他目录文件）：

```powershell
$paths = (Get-Content .\core_agent.json -Raw | ConvertFrom-Json).paths
New-Item -ItemType Directory -Force -Path $paths.temp_folder, $paths.temp_screenshots | Out-Null
[IO.File]::WriteAllText((Join-Path $paths.temp_folder ".ldplayer2-managed-temp"), "ldplayer2-managed-temp:v1:temp_folder", [Text.Encoding]::ASCII)
[IO.File]::WriteAllText((Join-Path $paths.temp_screenshots ".ldplayer2-managed-temp"), "ldplayer2-managed-temp:v1:temp_screenshots", [Text.Encoding]::ASCII)
```

核心代理只会清理带有匹配标记的专用目录，且仅删除合法截图名称对应的 `.png` / `.jpg` 普通文件；标记或路径校验失败时会拒绝清理。

5. 打开第一个 PowerShell 窗口启动后端（必须保持单 worker `--workers 1`）：

```powershell
python .\scripts\supervise_process.py --role backend --settings .\config.json -- python -m uvicorn backend.api:app --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

6. 打开第二个 PowerShell 窗口启动核心代理：

```powershell
python .\scripts\supervise_process.py --role core --settings .\core_agent.json -- python .\run_core_agent.py --config .\core_agent.json
```

> 托管进程与命名 `SupervisorJob`：`scripts/supervise_process.py` 在 Windows 下会自动创建命名 `SupervisorJob`（开启 `KILL_ON_JOB_CLOSE | BREAKAWAY_OK`，并通过 `LDPLAYER2_SUPERVISOR_JOB_NAME` 传入子进程），在 Windows Terminal 等嵌套桌面 Job 环境下也能准确探针验证脱离状态，保障运行中的模拟器与 Vulkan 隔离 `LdVBoxSVC` 在后端/核心热重启时不掉线。

核心代理日志默认写入 `data/logs/core_agent_<core_id>.log`（默认级别为 `WARNING`，只记录告警与错误；排障需要查看详细连接与命令过程时，可追加 `--file-log-level INFO`）。

首次联调若只想验证连通性而不操作真实模拟器，可追加 `--test-mode` 启动测试模式（仅保留连接心跳和只读 `get_running_list`，跳过所有启停/截图/点击/清理命令）。

7. 浏览器打开控制台：

```text
http://127.0.0.1:8000
```

使用 `config.json` 中配置的账号密码登录后，先在 Dashboard、Nodes 与 Settings 核对核心已在线、节点计划无误，再点击“启动任务中心”。

---

### 方式二：公网后端 + 多台远程核心部署

适合云主机/中心机运行控制台和调度，多台家里或机房的 Windows 机器作为核心节点主动接入的场景。

#### 公网后端机器

1. 安装依赖并构建前端：

```powershell
python -m pip install --require-hashes -r .\requirements.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
```

2. 创建并配置 `config.json`：

```powershell
Copy-Item .\config.example.json .\config.json
```

- 在 `cores` 中为每台核心机器配置独立 `id`、`name`、高强度随机 `token`、`paths` 和 `global_settings`。
- 将 `nodes` 中各节点的 `core_id` 指向对应核心 ID，`node_id` 设为该机器上的模拟器编号（`id` 等于 `node_id`）。
- 确认 `console.auth_password` 满足公网强密码要求（至少 12 位，非纯数字，不等于用户名）。

3. 若没有正式 HTTPS 域名证书，生成自签证书（按实际公网 IP 或域名替换）：

```powershell
python .\scripts\generate_self_signed_tls.py --host <公网IP或域名>
```

4. 启动 HTTPS 后端并放行防火墙/安全组的 `8000` 端口：

```powershell
$env:LDP_BACKEND_BIND_HOST = "0.0.0.0"
python .\scripts\supervise_process.py --role backend --settings .\config.json -- python -m uvicorn backend.api:app --host 0.0.0.0 --port 8000 --workers 1 --ssl-certfile certs/backend-cert.pem --ssl-keyfile certs/backend-key.pem --no-access-log
```

#### 远程核心机器

1. 复制项目到核心机器，安装 Python 依赖（不需要 Node.js）：

```powershell
python -m pip install --require-hashes -r .\requirements.txt
```

2. 把后端机器生成的 `certs/backend-ca.pem` 拷贝到核心机器的 `certs/backend-ca.pem`。
3. 从模板创建 `core_agent.json` 并修改连接地址与凭据：

```powershell
Copy-Item .\core_agent.example.json .\core_agent.json
```

```json
{
  "core_id": "home_pc",
  "backend_ws_url": "wss://<公网IP或域名>:8000/core/ws",
  "backend_http_url": "https://<公网IP或域名>:8000",
  "token": "<与后端 cores[] 对应项一致的 token>",
  "ca_cert": "certs/backend-ca.pem"
}
```

4. 完成本机 LDPlayer 路径配置及上述 `Temp` / `Temp_Screenshots` 目录所有权标记后，启动核心代理：

```powershell
python .\scripts\supervise_process.py --role core --settings .\core_agent.json -- python .\run_core_agent.py --config .\core_agent.json
```

随后通过 `https://<公网IP或域名>:8000` 打开控制台。使用自签证书时，浏览器首次会提示证书不受信任，手动继续访问或导入系统信任即可；核心代理通过 `ca_cert` 会自动校验。

---

### 如何更新版本

更新代码时，请务必**保留现有的 `config.json`、`core_agent.json`、`data/` 与 `certs/` 目录**，不要用示例模板覆盖。获取新代码后在项目目录执行：

```powershell
python -m pip install --require-hashes -r .\requirements.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
```

然后重启后端与核心代理进程即可（仅运行远程核心的机器跳过后两条前端命令）。

## 日常使用指南

### 控制台页面总览

- **Dashboard（总览）**：查看任务中心状态、总体健康、队列压力、当前窗口进度、异常排行、平均运行时长、调度预演、预览健康与最近运维事件，控制任务中心启动/停止/暂停/继续。
- **Nodes（节点）**：按核心查看节点卡片、实时预览、筛选状态，点开节点详情抽屉可查看计划上下文、配置守护状态与键级差异、卡死检测日志、7 天时间轴、历史截图与交互式实时直播（支持 H.264/JPEG 推流、点击/滑动/返回/主页/多任务键、ASCII 键盘直输与回车/退格/Tab 编辑键、快捷切应用与脚本启停操控），手动执行启动、退出、重启、截图（在后台异步执行，抽屉内状态条与页面右下角浮窗实时展示进度与耗时，不阻塞界面浏览）、设置额外运行时间段（危险操作前会展示调度影响预览），以及发起单节点快捷运维（脚本配置直读/直写、自动登号、录制登号、单机瘦身、安装 APK、推送脚本、客机裁剪/还原）。
- **Proxy（代理）**：按核心分 4 个子页管理独立代理网关——**出口与总览**（运行状态、核心 KPI、出口 10m/1h/24h/7d 健康率与近 10m 建连统计、手工禁用/解除与受控重启）、**节点分配与绑定**（端口路由分配、同步维护任务与节点代理明细）、**线路质量统计**（历史多窗口统计对比）、**DDNS 与 Receiver**（公网 IP 立即同步、单节点 VPS Receiver 配置导出与全局共享 Receiver v2 来源撤销）。
- **Ops（运维）**：包含 10 个子页（顶栏右上角常驻健康/报错角标直达）——**系统健康与日志**（子系统健康与 Job Breakaway 探针、单子系统/受控 Core 进程重启、结构化错误日志筛选与脱敏诊断包导出）、**任务队列**（动态槽位、双向 Launch Gate、取消/重试/恢复与自动登号 `waiting_manual` 人工直播接管控制条）、**硬盘瘦身**（自动定期瘦身配置、受管备份账本与验活后受控清理、节点在线大小与离线审计明细）、**模拟器优化**（Vulkan 性能模式状态、宿主机 8 键去广告与防火墙审计、客机 Tier 1–3 裁剪/还原）、**配置守护**（实例配置黄金基线扫描/纳管/键级差异/接纳/恢复/熔断管理）、**内存压力与配额**（实时压力体检与运行态/停机态内存配额对比）、**物料与分发**（上传 `.apk`/`.xsp`/`.lua` 物料版本库、通用 APK 批量安装[含可选 ADB 控件树自动点击雷电 5 超级用户授权弹窗]与零侵入 `XX_Executor` 原位脚本推送）、**虚拟机管理**（宿主机全量雷电虚拟机总表[含未登记模板机]、复制现有虚拟机并支持套用脚本配置本地预设/导入脚本配置包与勾选克隆后自动登号、单机快捷登号、单机改名与停机批量修改核心数/内存上限/分辨率等硬件规格并同步黄金基线、受控安全删除虚拟机及同步注销 LDP 节点与代理端口映射）、**登号模板**（多渠道可创建/编辑/复制/导入导出的自动登号动作模板、一体化直播录制工作台[边直播/键盘直输边定格识屏取点、单步实测当前画面匹配度并实时编排步骤]、在线节点抓屏取点/解析 `uiautomator` 控件树/框选保存 OpenCV 参考图素材、异常守卫与掉登录双态检测规则配置及加密凭据迁移）、**脚本配置**（自动同步脚本 `ui.json` 的可视化配置器、直接从在线节点拉取存档、离线单文件 HTML 导出、本地预设与多账号配置包 JSON 导入/导出、直连「虚拟机管理」克隆与老节点全量/局部页签配置推送）。
- **Settings（设置）**：分为 8 个标签页——运行参数、调度设置、核心与模拟器（含远程核心新增/删除/重命名/Token 轮换与模拟器路径/性能设置）、控制台与安全、通知与邮件、卡死检测与点击、节点配置、代理网络；支持保存前差异对比以及一键从历史备份回滚。

托管开机可通过[节点凭据管理 API](docs/runtime-contracts.md#11-节点登号凭据)为指定节点启用自动重登。凭据由 Windows 后端独立加密保存；只有模板确认已掉登录才向当前 Core 临时派发。涉及验证码、密码错或其他人工处理条件时，自动重登会熔断并由任务中心处理调度退场。

### 任务中心四种操作

| 操作 | 作用 | 是否退出运行中的模拟器 | 断点快照处理 |
| --- | --- | --- | --- |
| **启动** | 硬启动调度，进入窗口后重新初始化环境 | 否（窗口入口按策略整理） | 清空旧断点 |
| **停止** | 硬停止调度，结束全部自动化 | 是（执行全部退出并重启 ADB） | 清空断点 |
| **暂停** | 软暂停调度，方便临时维护 | **否**（保持当前运行节点） | 保存暂停断点 |
| **继续** | 从有效断点恢复调度 | 否 | 恢复原进度并继续 |

> 暂停或关闭后端期间按真实时间流逝：节点冷却时间与运行中节点的计划结束时间都会继续推进；恢复时若已超过计划结束时间，会按超时退出处理。

### 看懂页面状态与告警词

页面上的“警告”“异常”“需要留意”“重点处理”都属于**排障提示**，不会自动触发退出或重启：

- **节点运行态**：`运行中 / 空闲 / 未运行 / 启动中 / 截图中 / 重启中 / 停止中`。
- **自身健康（`health`）**：`健康`（运行正常）、`警告`（运行中且本轮已重启或卡死警告分 > 0）、`异常`（等待成功退出、等待重启或卡死警告分 ≥ 2）、`空闲`（未运行）。要求成功且未待退出的运行节点连续 3 次巡检画面无效时，若无更高等级异常，健康状态也会进入警告（`warning`）。
- **排障关注级别（`attention_level`）**：综合核心在线、健康状态、近期错误/断联、等待退出/重启、卡死分、今日超时与临近结束时间计分；`≥ 80` 或核心离线为**重点处理**，`35～79` 为**需要留意**，低分运行中为**运行中**，未运行为**正常**。
- **卡死检测**：核心在本机校验原始帧，预览和直播不参与识别。连续 3 次无效时提示“画面采集失效，卡死检测不可用”，可在节点详情查看最近巡检、有效画面和失败次数。只有持续空图、同核心其他节点采集正常且满足[受控恢复条件](docs/runtime-contracts.md#23-预览上传卡片图与正式直播契约)的托管节点，才可在本轮试重启一次，原截止时间不变。

### 预览图与直播行为

- **压缩位置（`preview_compression_mode`）**：`core` 表示核心机器压成 JPG 后上传（更省带宽）；`backend` 表示核心直传 PNG、由后端压缩（减轻核心机器 CPU，适合局域网）。
- **卡片与正式直播**：节点卡片默认展示最新持久图，点击刷新可单次抓图。预览暂不可用时保留本轮最后有效图，详情显示原因与最早重试时间，失败和恢复可在运维事件历史查看。点开节点详情的正式直播优先走独立 WebSocket 推流（支持 H.264 fMP4 与自适应帧率 JPEG 及点击/滑动/按键操控，旧核心或不支持的浏览器自动回退 1 秒级 HTTP 轮询）。仅正式直播期间会暂停普通定时预览，关闭后自动恢复，且卡死识别始终保持最高优先级。临时图与直播帧均不进入历史目录。
- **自动降频与保留**：无人打开浏览器页面时，普通预览自动降频（默认 1 小时 1 次）；已停止节点保留最后一张图。历史预览默认每节点保留 `360` 张，节点时间轴事件默认保留 `7` 天。

## 常用配置说明

建议优先在网页 **Settings** 修改配置，保存后大部分参数会直接热更新并自动在 `data/config_backups/` 留下备份（敏感凭据在页面差异和备份列表中自动脱敏）。修改 `metrics_db`、`frontend_dist`、`cors_origins` 等控制台服务项后，建议重启后端生效。

### 配置段速查

| 配置段 | 常见用途与关键规则 |
| --- | --- |
| `cores` | 远程核心列表：每项含 `id`、`name`、`token`、LDPlayer `paths`、`global_settings` 及可选 `cpu_affinity_enabled`（Windows CPU 单核亲和性）。 |
| `cores[].ops` | 每核心的工具包路径、隐身启动、优雅退场、实例配置守护（严格模式）、维护并发与性能优化设置；定时瘦身维护窗由后端按本地时间调度。旧配置可省略此项，功能开关默认关闭。 |
| `console` | 登录账号密码、前端静态目录、CORS、预览图质量/尺寸/压缩位置/间隔、自动重启开关与“后端启动时自动运行任务中心”开关。 |
| `runtime` | 最大并发节点数、截图识别间隔、循环间隔、冷却分钟数、随机等待与最小截图字节数。 |
| `nodes` | 节点列表：唯一身份为 `core_id:node_id`（`id` 须等于 `node_id`）；**列表顺序影响普通任务调度优先级**；`automation_enabled: false` 不参与自动调度；`runtime_windows: null` 表示无额外时段限制。 |
| `scheduler` | 运行模式（含每轮优先级、`death_minutes`、`require_success`、`repeat_last_cycle` 与主动任务）及运行计划（按 `HH:MM` 匹配当天时段）。`repeat_last_cycle: true` 会循环最后一轮并将结果归并到最后一轮展示；`false` 则完成目标后本窗口不再启动。 |
| `notifications` | SMTP 邮件通道、默认收件人与告警/日报策略，可在 Settings“通知与邮件”中配置并发送测试邮件。 |
| `proxy` | 可选的 Core 级独立代理网关配置：共享 SOCKS5 出口库、共享 VPS DDNS Receiver 库与按核心显式绑定的 Shadowsocks 端口段、固定槽位防漂移策略、屏蔽规则、出口健康监控及来源 IP 同步配置（默认关闭，凭据在网页端脱敏不回显）。 |
| `hash_list` / `screenshot_detection` / `click_targets` | 截图识别哈希、裁剪区域、按顺序匹配的规则动作（`quit_success` / `reboot` / `click` / `warn` / `ignore`）与点击坐标。 |

### 接入 LD5 独立工具包与运维分发环境

- **LD5 独立工具包（`ld5_kit_bundle/`）**：将 `Emulator_Sandbox_RE` 导出的预编译只读工具包 `ld5_kit_bundle/`（当前版本 `2026.12.4`、`disk_tx_protocol_version: 2`）拷贝到目标核心机器。在「设置 → 模拟器与路径」填写该核心的 `cores[].ops.toolkit_dir` 并保存，再点「校验可用性」查看分项结果。工具包可只读部署，无需源码或现场编译；核心机需 PowerShell 7.2+ 与 Python 3.12+，磁盘写入与恢复要求工具包的 `disk_tx_protocol_version` 至少为 `2`。配置示例见 [config.example.json](config.example.json)。
- **APK 上传验签与批量安装**：网页上传 `.apk` 及核心机执行安装需可定位 Android SDK 工具（`apkanalyzer`/`aapt2`/`aapt` 与 `apksigner`）及 Java。推荐在后端与目标核心机显式配置环境变量 `LDPLAYER2_ANDROID_SDK_ROOT` 与 `JAVA_HOME`（若复用上层共享 Android 环境，**勿在运行 `LDPlyaer2` 时 dot-source `env.ps1`**，以免其设置 `ADB_SERVER_SOCKET=tcp:5038` 覆盖雷电默认 `5037` ADB 通道；缺少工具时仅禁用 APK 能力，`.xsp`/`.lua` 脚本分发仍正常可用）。
- **APK 安装可选 Root 自动确认**：在「运维 → 物料与分发」下发 APK 时，勾选实例 Root 检查后可额外勾选「自动确认应用 ROOT」——Core 在安装核验后启动应用，并通过 ADB 控件树自动点击已实测的雷电 5 简体中文超级用户「永久记住并允许」弹窗（`XX_Executor` 另校验 `preferredBackend=ROOT`）；无法识别弹窗时保留安装成功并单独回报结果，不影响安装主流程。

### Core Token 安全轮换

网页 Settings 不会回显 Core token 明文，只展示是否已配置及指纹：

1. 编辑已有核心时，“新 Token”留空表示保持原值；点击随机生成按钮可创建高强度新密钥。
2. 保存轮换后，后端会立即断开旧连接并拒绝旧 token；**后端不会通过旧连接下发新 token**。
3. 请手动将新 token 写入对应机器的 `core_agent.json`，然后重启核心代理重新接入。

### 自动重启与开机自启

- **自动重启**：通过上面的托管命令启动后，可在 Settings“控制台与安全”按需开启“后端自动重启 / 核心自动重启”。关闭时托管器只负责运行进程，不自动重启。
- **后端启动时自动运行任务中心**：位于 Settings 同一区域，默认关闭；保存后仅影响下一次后端启动。开启后，后端启动若检测到有效的运行中（`running`）断点会自动继续，检测到人工暂停（`paused`）断点则保持暂停，无有效断点时执行一次硬启动。

## 常见问题 FAQ

### 网页能打开，但模拟器没有自动启动？

后端不会自行开始调度。请确认：① 对应核心已在在线列表中；② 已在 Dashboard 点击“启动任务中心”；③ 节点已勾选 `automation_enabled`、选择了有效运行计划、当前时间命中计划且未被节点级 `runtime_windows` 限制。

### 控制台看不到核心（核心列表为空或显示离线）？

依次检查核心代理是否已启动、`core_id` 和 `token` 是否与后端 `config.json` 完全一致、公网部署时 `ca_cert` 是否正确指向后端 `certs/backend-ca.pem` 以及防火墙是否放行 `8000` 端口。

### 访问 `http://127.0.0.1:8000` 提示找不到前端页面？

需要先构建前端静态资源：运行 `npm.cmd --prefix frontend run build` 并确认 `frontend/dist` 已生成。

### 登录失败、提示限流（429）或后端启动拒绝运行？

检查 `config.json` 的 `console.auth_username` 与 `console.auth_password` 是否已填写。连续输错密码会触发临时退避限流（等待提示秒数后重试）；后端绑定到非本机地址时，密码未达到 12 位以上强度会在启动阶段直接拦截。

### 节点卡片显示“当前警告”或“重点处理”，是不是自动化挂了？

不一定。点开节点详情查看“关注原因”：核心离线需查核心代理；今日超时需看计划时长与最近结果；卡死警告分偏高可展开“卡死检测日志”检查识别规则是否需要补充 `ignore`；若仅提示预览失败，不会影响卡死识别本身。

### 预览图一直不刷新，但核心机器 Temp 目录里有 PNG？

重点检查 `core_agent.json`：

- `backend_ws_url` 和 `backend_http_url` 必须都是核心机器可访问到的后端地址（跨机部署不能填 `127.0.0.1` 或 `localhost`，也不能填 `0.0.0.0`）。
- 确认 `core_id`、`token` 与后端一致，且该核心下已配置对应节点。
- 如需查看详细报错，可在核心启动命令加上 `--file-log-level INFO` 后查看 `data/logs/core_agent_<core_id>.log`。

### 配置文件不小心改坏了怎么办？

每次正常保存配置前，程序都会先原子写入同目录的 `.last-good` 保护副本并在 `data/config_backups/` 保留备份。若启动时发现 `config.json` 损坏或校验失败，后端会自动尝试从 `config.json.last-good` 及最新有效历史备份恢复，并把损坏原文留存为 `config.json.corrupt`（核心端 `core_agent.json` 同理）。若全部备份都不可用，程序会明确报错并停止启动，不会生成空配置覆盖数据。

## 致谢与协议

本项目基于以下开源组件构建，特此致谢：

- 后端与核心：FastAPI、Uvicorn、websockets、httpx、OpenCV、NumPy、cryptography、loguru
- 前端控制台：React、Vite、TypeScript、Lucide Icons

**协议说明**：本仓库当前未附带独立开源许可证文件，仅面向项目维护者及授权使用者用于内部运维与个人使用。未经明确许可，请勿将其作为公开开源发行版再分发。
