# 体素快照与寻路

客户端采集方块的碰撞、流体和危险信息。运行时根据玩家体积计算可通行位置，用 A* 搜索路径，再以视线和身体净空检查简化航点。接近待操作方块时，还要检查交互距离和朝向。相关实现见 runtime/blockpilot/pathing.py。

## 参考

- Baritone：[FEATURES.md](https://github.com/gaucho-matrero/baritone/blob/master/FEATURES.md)、[分段计算的提交说明](https://git.psf.lt/0xf8/baritone/commit/5ed40ff50d1e4e12f28ef9aef98a21c7b1a45f6c)、[RayTraceUtils](https://git.psf.lt/0xf8/baritone/commit/559f575db5228be7f796b001b33cd984014f31c1)
- mineflayer-pathfinder：[GitHub](https://github.com/Karang/mineflayer-pathfinder)、[npm](https://npmjs.org/package/mineflayer-pathfinder)
- Lazy Theta\*：[AAAI 2010](https://ojs.aaai.org/index.php/AAAI/article/view/7566)、[SoCS 3D 路径长度分析](https://ojs.aaai.org/index.php/SOCS/article/download/18152/17943)、[ROSCon 2018](https://roscon.ros.org/2018/presentations/ROSCon2018_lazy_theta_Star.pdf)
- 八叉树无人机规划：[Faria 等，Sensors 2019](https://www.mdpi.com/1424-8220/19/1/174/html)
- Amanatides & Woo 1987：[论文 PDF](https://www.eecs.yorku.ca/~amana/research/grid.pdf)
- D\* Lite：[CMU](https://www.ri.cmu.edu/publications/d-lite)
- XaeroNav：[Modrinth](https://modrinth.com/mod/xaeronav)
- 3D 体素寻路基准：[SoCS](https://ojs.aaai.org/index.php/SOCS/article/view/18464)
