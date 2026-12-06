# SINTEF用例集

> SINTEF地址: https://www.sintef.no/projectweb/top

## VRPTW

因为优化目标优先考虑最少的用车，其次考虑最小化总距离。于是所有`instance`建模设置极大的`cost constraint`固定成本=`100000`,
次目标设置`distance soft constraint`其距离系数为`0.001`。

`sintef`的`BKS`信息表见 [SINTER_VRPTW_INSTANCE_BKS.csv](SINTER_VRPTW_INSTANCE_BKS.csv)。
表字段如下：

| 字段            | 说明           | 示例      |
|---------------|--------------|---------|
| `Instance`    | 实例           | c1_2_1  |
| `BksVehicle`  | sintef最优的车辆数 | 20      |
| `BksDistance` | sintef最优的总距离 | 2704.57 |

项目`yun`对比`BKS`的汇总表见 [SINTER_VRPTW_INSTANCE_SUMMARY.csv](SINTER_VRPTW_INSTANCE_SUMMARY.csv)。 表字段如下：

| 字段                    | 说明                                                        | 示例      |
|-----------------------|-----------------------------------------------------------|---------|
| `Instance`            | 实例                                                        | c1_2_1  |
| `BksVehicle`          | sintef最优的车辆数                                              | 20      |
| `BksDistance`         | sintef最优的总距离                                              | 2704.57 |
| `YunVersion`          | yunpyopt的版本                                               | v0.5.0  |
| `YunBksSeed`          | 已知最优解的随机数种子                                               | 37      |
| `YunBksVehicle`       | 项目yun已知最优解的车辆数                                            | 20      |
| `YunBksDistance`      | 项目yun已知最优解的距离                                             | 2704.57 |
| `BksGapVehicle`       | yun Bks对应的 `GapVehicle`                                   | 0       |
| `BksGapDistance`      | yun Bks对应的 `GapDistance`，保留3位小数                           | 0.000   |
| `SampleSize`          | 项目yun的计算样本数（当前版本、种子37..46）                                | 10      |
| `BksVehicleYieldRate` | 项目yun达成`BksGapVehicle=0`的样本数 / `SampleSize`，保留2位小数        | 1.00    |
| `AvgGapDistance`      | 项目yun达成`BksGapVehicle=0`的样本的平均`GapDistance`，保留3位小数；无样本时留空 | 0.010   |
| `AvgRunTime(s)`       | 项目yun有效样本的平均`RunTime(s)`，四舍五入到整数秒                         | 40      |

其中，`BksGapVehicle` 大于 0 时，`BksGapDistance` 留空。

项目`yun`对比`BKS`的样本明细表见 [SINTER_VRPTW_INSTANCE_LIST.csv](SINTER_VRPTW_INSTANCE_LIST.csv)。 表字段如下：

| 字段            | 说明                                                             | 示例      |
|---------------|----------------------------------------------------------------|---------|
| `Instance`    | 实例                                                             | c1_2_1  |
| `BksVehicle`  | sintef最优的车辆数                                                   | 20      |
| `BksDistance` | sintef最优的总距离                                                   | 2704.57 |
| `YunVersion`  | yunpyopt的版本                                                    | v0.5.0  |
| `YunSeed`     | 种子                                                             | 37      |
| `YunVehicle`  | 车辆数                                                            | 20      |
| `YunDistance` | 距离                                                             | 2704.57 |
| `GapVehicle`  | 和Bks车辆数差 `YunVehicle-BksVehicle`                               | 0       |
| `GapDistance` | 和Bks的距离差与Bks的比例 `(YunDistance-BksDistance)/BksDistance`，保留3位小数 | 0.000   |
| `RunTime(s)`  | 计算时长，取 `PlanSummary.RunningTimeSecond`，四舍五入到整数秒                | 40      |

其中，`GapVehicle` 大于 0 时，`GapDistance` 留空。

稳定性测试对每个实例使用种子 `37..46` 各求解一次，共 10 个样本；`SUMMARY` 只汇总当前版本、种子在 `37..46` 内的有效样本，
`LIST` 保存全部样本明细。`BKS` 表只读，求解脚本只写入 `LIST` 和 `SUMMARY`。

## 复现命令

```bash
# 只跑指定实例（手动执行；精确名或前缀）
python sintef/vrptw/solve_sintef_vrptw.py --yun-version v0.5.0 --only c1_2_1 c1_2_2

# 前缀选择：c1_ 表示所有 c1_ 开头的实例
python sintef/vrptw/solve_sintef_vrptw.py --yun-version v0.5.0 --only c1_

# 全量 60 个实例 × 种子 37..46
python sintef/vrptw/solve_sintef_vrptw.py --yun-version v0.5.0 --jobs 4

# 中断后续跑，只补 LIST 中缺的 (实例, 种子, 版本)
python sintef/vrptw/solve_sintef_vrptw.py --yun-version v0.5.0 --skip-filled
```

未指定 `--strategy-lua` 时直接使用压缩包自带的 `Strategy.lua`；如需统一覆盖，传 `--strategy-lua <path>`。
