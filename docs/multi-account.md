# 多账号运行

每个角色使用一个运行时 profile。首次创建 profile 时，运行时为它分配本地端口和独立的 SQLite 数据库，分别保存任务、仓库索引与笔记。

在项目根目录运行下面的命令，把 `ExamplePlayer` 换成实际游戏角色名。

```powershell
.\start-runtime.cmd --profile ExamplePlayer
```

实例共用基础配置。角色使用另一个游戏目录时，在 `runtime/blockpilot-settings.ExamplePlayer.json` 中设置该实例的 `game_dir`，然后重新启动对应的运行时。MCP 客户端连接这个运行时在启动时打印的地址。

桥接配置和运行中的实例登记表保存在所选游戏目录的 `config` 下。设置了 `account` 的运行时会核对角色身份。玩家进入世界后，调用 `get_briefing`，核对 `account`、`player.player_name` 和当前任务。
