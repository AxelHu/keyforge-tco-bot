# KeyForge TCO Bot 文档

## 使用机器人

| 想做什么 | 从哪里开始 |
| --- | --- |
| 了解手写策略，选一种打法 | [手写策略指南](strategy-guide.md) |
| 在本机试用 Mica，下载权重或继续训练 | [Mica 模型与运行指南](../mica/README.md) |
| 在福州服开房、加入已有对局或连续打牌 | [牌桌操作指南](operations.md) |
| 安装浏览器、检查运行环境或排查恢复问题 | [运行环境与边界](runtime-notes.md) |
| 在国际服运行 | [国际服适配、聊天与验证范围](international-tco.md) |
| Follow setup instructions in English | [English quick start](quickstart.en.md) |

## 理解实现

[架构图](architecture.md)说明同一个玩家视角怎样接入两种决策方式，以及动作怎样送回牌桌。[卡牌知识](card-knowledge.md)介绍手写策略能读到的卡牌字段、效果和估值边界。[Mica 的模型结构](../mica/README.md#训练和模型结构)介绍循环记忆、动作评分、局面估值和 PPO 更新。

## 查看实验

- **比较手写打法。** 七种策略在同一批套牌上打联赛，报告列出评级、区间和两两交手结果。[手写策略联赛](calibration-and-strategy-elo.md)
- **比较 Mica 检查点。** 模型卡分别列出对固定手写对手和新旧模型直接交手的结果，并标明各自的对局数。[检查点评测](../mica/README.md#从哪个模型开始)
- **查某次修改或线上测试。** 历次手牌估值、效果处理、福州服和国际服的专项报告按版本索引。[验证记录](validation.md)
