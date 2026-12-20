# RideWeave · 网约公交动态调度与仿真

一辆车离乘客最近，但车上还有几位快到站的乘客。另一辆车稍远，却刚好顺路。新订单该派给谁？

这是我在网约公交算法实习中参与解决的问题。RideWeave 把派车、接送顺序优化和离线仿真放在同一个项目里。对每辆候选车，算法分别计算维持原路线和插入新订单的成本，再从可行方案中选择**新增成本最低**的车辆。

**Python 3.10 · FastAPI · NumPy · PuLP / CBC · Leaflet**

## 仿真回放

![仿真页面实拍，展示两辆车的位置、行驶轨迹、回放时间轴和订单状态](docs/images/simulation.jpg)

回放到 **08:11:06** 时，24 单中有 7 单已完成，6 单乘客已上车，另有 11 单已分配、等待上车。图中的数字是车号。演示使用合成订单和六站简化路网，轨迹按模拟路段绘制。底图来自 [© OpenStreetMap 贡献者](https://www.openstreetmap.org/copyright)。

## 实习中参与的工作

实习中，我围绕一个问题开展工作。**接一笔新订单，会让其他乘客多等多久、多坐多久？** 我参与了以下四个环节的开发与验证。

| 工作 | 具体实现 |
| --- | --- |
| 动态派车 | [并行评估候选车辆](algorithms/current/cruise_execution.py)，比较接单前后的路线成本，记录排班冲突、位置缺失、求解超时等原因，方便排查未派单问题。 |
| 合乘与路线重排 | [合并同站接客任务](algorithms/current/cruise_solver.py)，减少重复回站。重排时保留已上车乘客的原始上车时间，让已经发生的绕行继续计入评分。 |
| 站杆叫车 | 将流程拆为[按上车站选车](algorithms/current/station_call_selection.py)和[补齐目的地后重排](algorithms/current/station_call_dispatch.py)两个阶段。暂时无车时返回等待匹配，目的地未知时计入等待成本，暂不增加车内人数。 |
| 仿真与回归验证 | 用[仿真引擎](simulator/tianjin_sim/engine.py)回放同一批订单，检查车辆轨迹、候车分布和行驶里程。用[小规模穷举测试](algorithms/current/test/test_cruise_quadratic.py)独立核算路线得分，验证罚分公式。 |

## 核心算法 · 混合启发式调度

**先为每辆车找路线，再比较哪辆车接单更合适。** [巡游求解器](algorithms/current/cruise_solver.py#L472)在同一次搜索中组合三种策略：

1. **贪心构造**　优先选择最近的可行站点，尝试合并同站接客。
2. **保序插入**　保持旧任务顺序，寻找新订单上下车点的合适位置。
3. **多起点随机搜索**　从邻近任务中随机选择，重建路线后再插单，探索不同的接送顺序。

所有候选路线都要满足先接后送和车辆核载等约束。成本 J 综合行驶、候车和乘车时间，对过长绕行施加二次罚分。[派车模块](algorithms/current/cruise_planner.py)并行比较各车插单前后的成本，选择增量最小的车辆。

$$
v^* = \arg\min_{v\in V} \bigl[J(R'_v)-J(R_v)\bigr]
$$

[两单测试](algorithms/current/test/test_cruise_heuristic.py#L97)中，近处的乘客要到第 15 分钟才能上车。先接送远处已就绪的乘客，仍能准时回来接人，路线成本从 **25 分降至 14 分**。

## 一次早高峰模拟

6 个站点，2 辆车，每车限载 6 人。24 笔订单在前 10 分钟内陆续到达。下图按车辆和上车时间排列，同一辆车的彩色条段重叠，表示这些订单共享了一段行程。

![按车辆分组的订单时间线，灰色为匹配后候车，绿色与蓝色为乘车](docs/images/journeys.svg)

看 2 号车的第 4 单。它最终完成了，但乘客到 08:27 左右才上车。单看 **24 单全部完成**，很容易忽略这类长时间等待。

![仿真报告导出的候车散点图，24 单平均候车 6.74 分钟](docs/images/waiting.svg)

上图来自[项目的 HTML 报告组件](simulator/tianjin_sim/wait_chart.py)。候车从匹配成功算到上车，每单等权。时间线根据同一次仿真的订单记录绘制。

## 复现实验

安装 uv 后，在项目根目录运行以下命令。内置演示使用合成订单和小型路网，无需数据库、地图密钥或业务服务。

```bash
uv sync --locked
uv run python scripts/compare_ride_penalties.py --seed 20261118 --output .local-reports/demo
```

打开输出目录中的 `quadratic.html` 或 `linear.html` 查看报告。两次运行使用同一套当前算法，分别采用线性和二次绕行罚分。脚本只在两种方案都完成的订单上比较乘客总耗时，以免把少接单误判为节省时间。

| 本次合成场景 | 完成订单 | 共同订单总耗时（人·分钟） | 总里程 |
| --- | ---: | ---: | ---: |
| 线性罚分 | 24 / 24 | 346.07 | 16.68 km |
| 二次罚分 | 24 / 24 | 346.07 | 16.68 km |

本次两组结果相同。这个小场景用于复现实验流程，无法据此判断哪种策略在真实运营中更好。可更换随机种子和输出目录继续比较。

### 查看回放与运行测试

```bash
uv run python scripts/dev.py simulator
# 在另一个终端运行离线测试
uv run python scripts/dev.py test all
```

在浏览器中打开终端显示的本机地址，导入上一步生成的 `scenario.json`，选择算法并运行。网页底图使用 OpenStreetMap，加载底图需要联网。

### 接入自有服务

[当前算法](algorithms/current/)与[对照算法](algorithms/baseline/)分别提供 `config_local.example.py`。需要联调时，将对应模板复制为同目录的 `config_local.py`，按需填写 MySQL、Redis、地图密钥及业务服务地址。仿真读取自有站点时另用 `simulator/database_local.example.py` 创建 `simulator/database_local.py`。

运行 `uv run python scripts/dev.py algorithm` 后可访问 [FastAPI 接口文档](http://127.0.0.1:8003/docs)。完整业务流程依赖外部服务和对应的数据表。请勿提交本机配置、实际订单或运行报告。
