# 手写策略指南

手写策略针对当前合法动作打分。比如一只生物既能战斗又能收获，有的策略更看重清掉对面的威胁，有的更看重这一颗琥珀能否让自己进入造钥匙的范围。选策略，就是选择这些机会怎样计价。[卡牌知识与支持的效果](card-knowledge.md)

## 选一种打法

| 策略 | 主要考虑 | CLI 标识 |
| --- | --- | --- |
| Engine V3（默认） | 建立场面，兑现已入场卡牌的能力和资源收益 | `tactical-style-engine-v3` |
| ToC V2 | 衍生物经济、收获限制，以及所选势力本回合能做的事 | `tactical-toc-v2` |
| Cycle V2 | 过牌、档案和补手，为下一回合安排手牌 | `tactical-style-cycle-v2` |
| Effects V4 | 公开效果、同势力卡牌的配合和收获顺序 | `tactical-card-effects-v4` |
| Control V2 | 干扰对手的琥珀与场面，同时权衡放弃收获的代价 | `tactical-style-control-v2` |

在仓库根目录运行以下命令。默认菜单显示上表五项。`--all` 可查看全部 92 项，包括专项打法、开局实验、旧版本和随机基线。

```sh
node bin/kf-auto.mjs strategies list
node bin/kf-auto.mjs strategies list --all
node bin/kf-auto.mjs strategies show tactical-style-engine-v3
```

建房时可用 `init --policy ID` 指定策略，也可以用 `--choose-policy` 交互选择。两者均省略时使用 Engine V3。已有席位可以在启动前修改 `self.codePolicy` 并重新运行预检查。已准备的连续对局使用自己的配置副本。[配置席位与开房](operations.md)

## 怎样读 Elo

两次固定牌组联赛都报告了参赛策略的 Elo。每张榜的候选、对手和冻结版本各自固定，跨榜比较应回到具体交手记录。Mica 的模型强度另用固定对手和检查点直接对打评估。[Mica 检查点评测](../mica/README.md#从哪个模型开始)

### 2026-11-18 七策略联赛

冻结版本 0.6.5。七种打法共完成 1,008 局，ToC V2 的 Elo 点估计最高，前三名的区间重叠。[全部 21 组直接交手和评级方法](calibration-and-strategy-elo.md) · [评级数据](data/strategy-elo-20261118.json)

| 名次 | 策略 ID | Elo | 名义 95% 区间 | 胜–负 | 计分局数 |
| --- | --- | --- | --- | --- | --- |
| 1 | `tactical-toc-v2` | 1533.3 | 1493.8–1586.4 | 160–128 | 288 |
| 2 | `tactical-style-cycle-v2` | 1522.9 | 1493.8–1550.6 | 155–133 | 288 |
| 3 | `tactical-card-effects-v4` | 1512.5 | 1475.0–1559.9 | 150–138 | 288 |
| 4 | `tactical-card-effects-v3` | 1504.2 | 1481.2–1525.6 | 146–142 | 288 |
| 5 | `tactical-style-engine-v3` | 1495.9 | 1464.4–1532.0 | 142–146 | 288 |
| 6 | `tactical-ladder-balanced-v2` | 1470.9 | 1399.2–1535.7 | 130–158 | 288 |
| 7 | `tactical-style-control-v2` | 1460.4 | 1413.0–1504.4 | 125–163 | 288 |

### 2026-11-13 六策略联赛

12 套牌，涵盖 6 个系列，SAS 55–84。864 局中有 720 局跨策略对战用于评级，另 144 局为同策略镜像。评级使用正则化 Bradley–Terry 模型，按 12 个牌组配对与种子区组重采样 1,000 次估计区间。[冻结版本与完整数据](data/strategy-elo-20261113.json)

| 历史名次 | 策略 | 精确 ID | Elo 点估计 | 名义 95% 区间 | 跨策略胜–负 | 胜率 |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| 1 | Token 与收获限制 V2 | `tactical-toc-v2` | **1534.1** | 1502.5–1569.8 | 134–106 | 55.8% |
| 2 | 循环抢速 V2 | `tactical-style-cycle-v2` | **1524.4** | 1485.5–1559.0 | 130–110 | 54.2% |
| 3 | 公开效果 V4 | `tactical-card-effects-v4` | **1517.1** | 1483.0–1554.2 | 127–113 | 52.9% |
| 4 | 场面引擎 V3 | `tactical-style-engine-v3` | **1500.1** | 1460.7–1544.7 | 120–120 | 50.0% |
| 5 | 干扰控制 V2 | `tactical-style-control-v2` | **1485.5** | 1442.9–1529.1 | 114–126 | 47.5% |
| 6 | 均衡战术 V2 | `tactical-ladder-balanced-v2` | **1438.8** | 1373.4–1492.8 | 95–145 | 39.6% |

## 专项策略与版本实验

完整选单包含预言、Token 和其他机制的专项打法。DoK 系列可使用调用方提供的评分缓存。三个 ToC 开局候选探索首回合选势力和起手调度，均未参加上面两次联赛。[开局候选的用法和评测范围](opening-policy-candidates.md)

各版本修改过的手牌估值、牌区转移和短出牌顺序，以及它们各自的对照结果，收录在[验证记录](validation.md)。
