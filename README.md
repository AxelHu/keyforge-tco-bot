# KeyForge TCO Bot

这个 KeyForge 打牌机器人可以在福州服等 Keyteki 兼容牌桌上对战。它根据自己的手牌和公开场面，从合法动作里选择这一手怎么打。

- **手写策略（纯代码）** 用卡牌效果和局面估值来选动作。默认的 Engine V3 注重建立场面，也可以试试偏重过牌、抢速或干扰对手的打法。[选择手写策略](docs/strategy-guide.md)
- **KF-RP Mica** 是通过自对局强化学习训练的神经网络，从选势力到选目标都由模型决策。可以下载检查点直接试玩，也可以用随附的裁判生成新对局、继续训练。[试玩与训练 Mica](mica/README.md)

[配置机器人并开房](docs/operations.md) · [文档目录](docs/README.md) · [English](README.en.md)

非官方项目。原创代码和模型采用 [MIT 许可](LICENSE)，游戏资料的来源见 [NOTICE](NOTICE.md)。
