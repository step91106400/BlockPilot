# 配置服务器仓库

使用提供菜单式仓库的服务器时，先确认玩家允许 agent 打开菜单。用 `open_server_menu` 打开，用 `view_container` 读取标题和格子，再关闭界面。

在运行时设置中核对以下字段。

| 字段 | 用途 |
| --- | --- |
| `menu_command` | 打开主菜单的命令。空字符串使用潜行加副手键。 |
| `warehouse.menu_title_contains` | 识别主菜单的标题片段 |
| `warehouse.menu_slot` | 主菜单中进入仓库的格子编号，从 0 开始 |
| `warehouse.index_title` | 仓库首页标题 |
| `warehouse.sub_title` | 子仓库标题模板，`{n}` 代表分仓编号 |
| `warehouse.sub_slots` | 仓库首页中各子仓库入口的格子编号 |
| `empty_box_sub` | 用于存放空潜影盒的子仓库编号，0 表示不指定 |

修改设置后重启对应的运行时。玩家同意后可通过 `warehouse_scan` 建立本地索引，通过 `warehouse_find` 查询材料所在位置。玩家手动调整仓库后可重新扫描。
