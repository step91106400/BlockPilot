# BlockPilot

让任意 LLM agent 通过 MCP 驱动你自己的 Minecraft 客户端（MC 26.2 Fabric），用 Litematica 投影 + 打印机完成建造。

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

## 从源码首次启动（Windows）

运行时需要 64 位 Python 3.12 或更高版本（已验证 3.14）。从源码编译桥接模组还需要带 `javac` 的 JDK 25 或更高版本。以下命令在项目根目录的 PowerShell 中执行。如果 Python 安装时只提供了 `python` 命令，可以用它替换示例中的 `py -3`。

1. **选好游戏实例。** 已验证的组合是 Minecraft 26.2、Fabric Loader 0.20.1、Fabric API、MaLiLib、Litematica 和 Hana Litematica Printer dev452。大型投影的分区打印需要这个 Hana 版本。在启动器里启动目标实例一次，确认模组能加载，然后退出游戏。

2. **指定目录。** `MC_DIR` 是启动器存放 `libraries` 和 `versions` 的目录，`MC_VERSION` 是 `versions` 下的实例文件夹名，`BLOCKPILOT_GAME_DIR` 是游戏实际读写 `mods`、`config` 和 `schematics` 的目录。下面是启用版本隔离的 PCL 示例，请按实际位置修改。如果模组在公共的 `.minecraft\mods`，最后一行改为 `$env:BLOCKPILOT_GAME_DIR = $env:MC_DIR`。

   ```powershell
   $env:MC_DIR = Join-Path $env:APPDATA '.minecraft'
   $env:MC_VERSION = '26.2-Fabric 0.20.1'
   $env:BLOCKPILOT_GAME_DIR = Join-Path $env:MC_DIR "versions\$env:MC_VERSION"
   ```

3. **安装桥接模组并进游戏。** 在上一步的窗口执行以下命令，它只更新选中实例的 `mods`。如果提示找不到 `javac` 或编译器不支持 `--release 25`，将 `$env:JDK_BIN` 设为 JDK 25 的 `bin` 目录后重试。再启动该实例，进入单人存档或服务器。首次启动模组会生成 `config/blockpilot-bridge.json`。

   ```powershell
   py -3 mod/build.py --install-here
   ```

4. **启动运行时。** 仍在同一窗口执行以下命令。首次启动会在仓库根目录创建 `.venv`，从 `runtime/requirements.txt` 安装依赖，并把游戏路径保存到 `runtime/blockpilot-settings.json`。看到 MCP 地址后保持窗口开启。下次直接运行同一个脚本即可。已有配置的用户继续使用配置文件里的 `game_dir`，更换实例时修改该字段并重启运行时。

   ```powershell
   .\start-runtime.cmd
   ```

5. **用 Codex 验证。** 在另一个窗口用 Codex CLI 注册本地服务，然后新开一个 Codex 对话，输入「调用 BlockPilot 的 `get_briefing`」。已配过相同地址的用户直接验证即可。

   ```powershell
   codex mcp add blockpilot --url http://127.0.0.1:8765/mcp
   ```

   只用 Codex 桌面应用时，也可以在本项目的 `.codex/config.toml` 中添加下面两行，然后在 Codex 中打开并信任这个项目。

   ```toml
   [mcp_servers.blockpilot]
   url = "http://127.0.0.1:8765/mcp"
   ```

   返回的 `player.in_world` 为 `true` 且有 `player.pos` 表示已连上游戏。如果只想先验证 MCP，也可以先完成第 2、4、5 步。返回简报且 `player.error` 为 `BRIDGE_NOT_CONFIGURED` 表示 Codex 已连上运行时，请核对简报里的实例路径并完成模组安装。`GAME_NOT_RUNNING` 表示运行时读到了桥接配置，但未找到对应的游戏客户端。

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
