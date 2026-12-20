# RideWeave · 网约公交动态调度与仿真

一辆车离乘客最近，但车上还有几位快到站的乘客。另一辆车稍远，却刚好顺路。新订单该派给谁？

这是我在网约公交算法实习中参与解决的问题。RideWeave 把派车、接送顺序优化和离线仿真放在同一个项目里。对每辆候选车，算法分别计算维持原路线和插入新订单的成本，再从可行方案中选择**新增成本最低**的车辆。

**Python 3.10 · FastAPI · NumPy · PuLP / CBC · Leaflet**

## 仿真回放

![仿真页面实拍，展示两辆车的位置、行驶轨迹、回放时间轴和订单状态](docs/images/simulation.jpg)

回放到 **08:11:06** 时，24 单中有 7 单已完成，6 单乘客已上车，另有 11 单已分配、等待上车。图中的数字是车号。演示使用合成订单和六站简化路网，轨迹按模拟路段绘制。底图来自 [© OpenStreetMap 贡献者](https://www.openstreetmap.org/copyright)。

## 一次早高峰模拟

6 个站点，2 辆车，每车限载 6 人。24 笔订单在前 10 分钟内陆续到达。下图按车辆和上车时间排列，同一辆车的彩色条段重叠，表示这些订单共享了一段行程。

![按车辆分组的订单时间线，灰色为匹配后候车，绿色与蓝色为乘车](docs/images/journeys.svg)

看 2 号车的第 4 单。它最终完成了，但乘客到 08:27 左右才上车。单看 **24 单全部完成**，很容易忽略这类长时间等待。

![仿真报告导出的候车散点图，24 单平均候车 6.74 分钟](docs/images/waiting.svg)

上图来自[项目的 HTML 报告组件](simulator/tianjin_sim/wait_chart.py)。候车从匹配成功算到上车，每单等权。时间线根据同一次仿真的订单记录绘制。

## 实习中参与的工作

| 调度问题 | 实现与代码入口 |
| --- | --- |
| 如何在有限时间内选车？ | [并行评估候选车](algorithms/current/cruise_execution.py)，给各车分配共同截止时间。[派车模块](algorithms/current/cruise_planner.py)比较插单前后的成本差，并记录车辆被排除的原因。 |
| 拼车如何兼顾原有乘客？ | [路线求解器](algorithms/current/cruise_solver.py)尝试插入接送任务，检查先接后送、容量和指定下一站等约束。合并同站接客，按乘客人数计算时间成本，用二次罚分提高长绕行的代价。 |
| 站杆叫车时还不知道目的地怎么办？ | [先按上车站选车](algorithms/current/station_call_selection.py)，暂时无车时返回等待匹配。乘客补齐目的地后，[再生成接送计划](algorithms/current/station_call_dispatch.py)。 |
| 如何比较策略？ | [仿真引擎](simulator/tianjin_sim/engine.py)在同一批订单和路网上回放车辆行程，记录匹配、上下车和里程。对照算法与当前算法在独立进程中运行。 |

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
