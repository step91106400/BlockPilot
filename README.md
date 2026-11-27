# BlockPilot

让任意 LLM agent 通过 MCP 驱动你自己的 Minecraft 客户端（MC 26.2 Fabric），用 Litematica 投影 + 打印机完成建造。

**[下载 BlockPilot 最新 Release](https://github.com/step91106400/BlockPilot/releases/latest)**

## 快速安装并接入 Codex（Windows）

### 1. 下载模组和运行时

从同一版 Release 下载以下两个文件。下面的直链对应 **v0.1.0**。

| 下载 | 用途 |
|---|---|
| [桥接模组 JAR](https://github.com/step91106400/BlockPilot/releases/download/v0.1.0/blockpilot-bridge-0.1.0.jar) | 放进 Minecraft 客户端实例的 `mods` 文件夹，可直接使用。 |
| [Source code (zip)](https://github.com/step91106400/BlockPilot/archive/refs/tags/v0.1.0.zip) | 包含 Python 运行时和启动脚本。完整解压到准备长期使用的文件夹。 |

### 2. 安装模组并进入世界

准备 64 位 **Python 3.12 或更高版本**。游戏端已验证的组合是 **Minecraft 26.2 + Fabric Loader 0.20.1**，搭配 Fabric API 0.161.0+26.2、MaLiLib 0.29.6、Litematica 0.28.8 和 Hana Litematica Printer dev452。

在启动器中打开这个实例的游戏目录，记下包含 `mods` 的目录路径。退出游戏，把上面的桥接 JAR 和对应版本的依赖模组放入 `mods`，然后启动该实例并进入单人世界。首次加载桥接模组会生成 `config/blockpilot-bridge.json`。

### 3. 启动运行时

在解压后的文件夹中找到 `start-runtime.cmd`，在它所在的目录打开 PowerShell。运行下面两行，按提示粘贴第 2 步记下的游戏目录路径。

```powershell
$env:BLOCKPILOT_GAME_DIR = Read-Host '请输入游戏实例目录的完整路径'
.\start-runtime.cmd
```

首次启动会创建 `.venv`、联网安装依赖，并把游戏路径保存到 `runtime/blockpilot-settings.json`。看到 `http://127.0.0.1:8765/mcp` 后保持窗口开启。以后直接运行同一个脚本即可。更换游戏实例时，修改配置中的 `game_dir` 后重启运行时。

### 4. 连接 Codex

按使用方式任选一种。

- **Codex 桌面应用**　用 Codex 打开并信任解压后的项目。在项目根目录创建 `.codex` 文件夹，在其中的 `config.toml` 添加以下配置，保存后新开一个项目对话。

  ```toml
  [mcp_servers.blockpilot]
  url = "http://127.0.0.1:8765/mcp"
  ```

- **Codex CLI**　在另一个终端注册本地运行时，然后新开一个 Codex 对话。

  ```powershell
  codex mcp add blockpilot --url http://127.0.0.1:8765/mcp
  ```

### 5. 验证连接

在新对话中输入「调用 BlockPilot 的 `get_briefing`，告诉我是否已进入世界」。简报中 `player.in_world` 为 `true`，且 `player.pos` 有坐标，就说明 Codex 已经连上游戏。这一步只读取状态。

如果简报返回 `BRIDGE_NOT_CONFIGURED`，请检查 `game_dir` 指向的实例是否已生成 `config/blockpilot-bridge.json`。若返回 `GAME_NOT_RUNNING`，请确认装有桥接模组的实例正在运行。

## 工作原理

```
任意 agent ──MCP(HTTP / stdio)或 REST/CLI──▶ runtime（Python 守护进程：任务、技能、持久化）
                                              │  127.0.0.1:25580 + token
                                              ▼
                                   blockpilot-bridge（Fabric 客户端模组，在游戏线程执行）
                                              │
                               你的客户端 / 账号 ── Litematica、打印机 ── 服务器
```

- **模型只做规划**：飞行、分层打印、校验、补打都由 runtime 里的确定性技能完成；模型调用 `start_build` 后轮询 `job_status` 即可。
- **长程靠持久化**：任务、进度、事件、笔记存在 `runtime/state.db`；上下文清空后调用 `get_briefing` 就能接着干。
- **账号安全**：agent 永远接触不到登录凭据，它只能操作已经由你登录、正在运行的客户端。

## 目录

| 路径 | 内容 |
|---|---|
| `mod/` | 桥接模组源码；`build.py` 直接用 javac 编译（26.x 未混淆，不需要 Gradle） |
| `runtime/blockpilot/` | runtime：`bridge.py` 模组客户端、`skills.py` 技能、`jobs.py` 任务、`service.py` 工具定义、`server.py` 入口 |
| `.mcp.json` | Claude Code 的项目级 MCP 配置 |
| `start-runtime.cmd` | 启动 runtime 守护进程 |

## 从源码编译桥接模组（可选）

需要自行编译时，准备带 `javac` 的 JDK 25 或更高版本，以及上文列出的 Python 和游戏依赖。先从启动器运行目标实例一次，让启动器下载客户端和依赖，再退出游戏。

在源码根目录打开 PowerShell。`MC_DIR` 指向存有 `libraries` 和 `versions` 的目录，`MC_VERSION` 是 `versions` 下的实例文件夹名，`BLOCKPILOT_GAME_DIR` 指向包含 `mods`、`config` 和 `schematics` 的游戏目录。以下是启用版本隔离的 PCL 示例，请按实际位置修改。使用公共 `.minecraft\mods` 时，将 `BLOCKPILOT_GAME_DIR` 设为 `$env:MC_DIR`。

```powershell
$env:MC_DIR = Join-Path $env:APPDATA '.minecraft'
$env:MC_VERSION = '26.2-Fabric 0.20.1'
$env:BLOCKPILOT_GAME_DIR = Join-Path $env:MC_DIR "versions\$env:MC_VERSION"
py -3 mod/build.py --install-here
```

如果 Python 安装只提供了 `python` 命令，可以用它替换 `py -3`。如果提示找不到 `javac` 或不支持 `--release 25`，请将 `$env:JDK_BIN` 设为 JDK 25 的 `bin` 目录后重试。安装完成后启动目标实例，进入世界，再按上文第 3 至 5 步启动运行时并接入 Codex。

## 其他 MCP 客户端和 HTTP 接口

使用 Claude Code 时可直接使用仓库中的 `.mcp.json`。仅支持 stdio 的客户端使用仓库内 `.venv\Scripts\python.exe -m blockpilot stdio`，工作目录设为 `runtime`。脚本也可以向 `http://127.0.0.1:8765/api/get_briefing` 发送请求体为 `{}` 的 HTTP POST。

## 你随时可以接管

- **暂停键（默认 F7，可在"选项 → 控制 → BlockPilot"改键）**：暂停或恢复 agent。暂停时立即松开所有按键、关闭打印机，所有控制类调用都会被拒绝；进行中的任务会等待，不会失败。
- 模组会在内存中把"失去焦点时暂停"关掉（不写入 `options.txt`），这样游戏窗口放在后台、最小化时 agent 都能继续工作，你可以正常使用电脑。agent 只在游戏内部注入按键，不会移动你的鼠标、也不会抢占系统键盘。
- 想看 agent 在做什么，把游戏窗口放到副屏或角落即可。

## 生存保护（模组反射层）

只在 agent 的任务运行时生效：任务开始时启用，结束时解除；runtime 断开 30 秒后自动失效；按 F7 暂停时不生效。反射层工作期间，agent 的控制请求会收到 `SAFETY`，任务原地等待，处理完自动继续。

- **飞行掉线**（在空中却不在飞行状态）：1 个 tick 内恢复飞行；没有飞行权限就发 `/fly`。
- **躲避**（只躲不打）：苦力怕 7 格内、近战怪 6 格内、能看到你的远程怪 16 格内，或者受伤、着火、掉进岩浆、快溺水时，关打印机，背离威胁方向升空约 10 格；安全满 3 秒后交还控制。
- **进食**：饥饿值 ≤ 14 吃金胡萝卜等普通食物；血量 < 8 吃金苹果。吃的时候抬头、潜行，不会误碰方块或 Litematica 工具。没有食物 → 建造任务进入 blocked（`NO_FOOD`）。
- 阈值可以在 `config/blockpilot-bridge.json` 里调整（`safety*` 字段）。

任务期间会自动打开 Tweakeroo"自定义飞行减速"和 TweakerMore"落地时不退出飞行"，结束后恢复原值（`job_mod_settings`）。

## 安全设置（`runtime/blockpilot-settings.json`，首次运行时生成）

- `fly_command`：开飞行用的命令，默认 `fly`。
- `command_allowlist`：允许 agent 执行的命令前缀，默认只有 `fly`、`home`、`res tp`、`res info`、`tps`。
- 聊天发送在模组侧默认禁用（`allowChat: false`）。

## 常用工具

`get_briefing` · `get_status` · `get_inventory` · `read_chat` · `list_schematics` · `list_placements` · `place_schematic` · `remove_placement` · `verify_build` · `start_build` · `fly_to` · `job_status` · `control_job` · `run_command` · `remember` · `open_server_menu` · `view_container` · `click_container` · `close_container`

运行 `python -m blockpilot tools` 可以查看签名和说明。

## 建造流程（`start_build`）

1. 读取投影的包围盒，逐层（从低到高）处理。
2. 每层先校验：已完成就跳过（所以 resume 是幂等的）；检查背包里的材料，不够就进入 **blocked** 状态，并给出缺料清单和"哪些在潜影盒里"。
3. 设置 Litematica 单层显示，开启打印机（printer 模式），在该层上方 `hover` 格高度蛇形飞行。航点间距按打印机 `workRange` 和 4.5 格交互距离自动计算。
4. 每个航点上等到这一格网格打完，或者 3 秒没有进展就继续；整层最多补扫 `max_passes` 遍。
5. 结束时关闭打印机、恢复显示全部图层，返回最终校验结果。

## 第一阶段测试清单（建议先在单人存档）

离线回归测试（在项目根目录运行，不连接游戏、不读取实际仓库或任务数据库）：

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
```

Python 测试使用上面安装的运行时依赖。Java 请求期限和控制租约测试使用 `JDK_BIN`、启动器的 JDK 或 PATH。模组可用 `py -3 mod/build.py` 单独编译，`--install-here` 安装到所选实例，`--install` 还会更新其他已安装 BlockPilot 的版本目录。

回归覆盖原有方块保护、分段恢复、直接红石供电、排水残留与掉落承接面、容器转移、潜影盒中断恢复、请求超时和并发控制。运行时与模组需一起更新：拆除现在要求桥接返回实际流体和碰撞信息，旧模组会报 `BRIDGE_UPGRADE_REQUIRED`。

操作结果不明时任务会以 `ACTION_UNCONFIRMED` 停下，检查物品栏、鼠标携带物和世界状态后再恢复。未完成的潜影盒操作保存在 `pending_shulker` 笔记里，下一次任务先核对并恢复；身份或世界不一致时保留记录并阻塞。存料沿用已有整栈策略，超过剩余额度的堆叠留在背包，按观测到的实际差额报告存入数量。

1. 启动游戏进入存档，运行 `python -m blockpilot call get_status`，应能看到坐标。
2. `call list_schematics` → `call place_schematic '{"file":"xxx.litematic","x":0,"y":64,"z":0}'`，在游戏里确认投影位置。
3. `call verify_build`：数量应与投影的材料清单一致。
4. 背包放好材料，`call start_build`，然后 `call job_status` 观察进度；途中按 F7 测试暂停和恢复。
5. 通过后再在服务器的领地里测试。

## 仓库和多账号

服务器提供菜单式仓库时，先核对菜单、分仓和空盒存放规则，再授权扫描。设置方法见 [仓库设置](docs/server-ui.md)。多角色使用各自的运行时和数据库，见 [多账号运行](docs/multi-account.md)。

## 玩家数据

首次运行会在本机生成配置与数据库。任务、事件、仓库索引和通过 `remember` 保存的笔记属于当前运行时。换一个对话后，调用 `get_briefing` 可读回当前状态。共享源码时，请只打包经过检查的源码文件。
