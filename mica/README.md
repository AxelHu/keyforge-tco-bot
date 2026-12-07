# KF-RP Mica v1.4

Mica 是一项 KeyForge 循环策略研究。模型从当前玩家能看到的牌、公开事件和合法动作中学习如何打完一局，包括起手调度、选势力、出牌、选目标和结束回合。可以先在本机试打一手，再接入 Keyteki 牌桌或生成自对局继续训练。[下载权重、裁判与示例对局](https://github.com/AxelHu/keyforge-tco-bot/releases/tag/mica-v1.4-50824)

## 从哪个模型开始

| 检查点 | 用途 | 固定评测 |
| --- | --- | --- |
| 主线 @50789 | 推荐试玩，有完整评测，也是训练示例的起点 | 对手写策略 872 胜 / 1,408 局，61.93% |
| 主线 @50824 | 发布时截取的最新续训快照，保留优化器状态 | 暂无独立胜率评测 |
| 主线 @49857 | v1.4 迁移起点，可以对照新模块开始学习后的表现 | 同一批开局对手写策略 834 胜 / 1,408 局，59.23% |
| 独立线 @6630 | 从随机初始化独立训练，用来比较不同起点 | 对手写策略 183 胜 / 352 局，51.99% |

表中的手写对手是冻结的 ToC V2（`tactical-toc-v2`）。检查点编号按各自谱系的训练更新轮次计算。@49857 到 @50789 之间完成了 104,335 局自对局和 932 轮更新。两者交换座位直接对打时，@50789 赢了 688 / 1,408 局（48.86%），按套牌对分组计算的区间为 46.79%–50.83%。对手写策略的进步在这一组直接对打中尚未显示出优势。独立线的 352 局使用另一套评测安排。

每个模型要搭配本谱系的 `parent.pt` 文件，里面保存模型使用的编码规格和基础策略状态。主线三个检查点共用一个 parent。Git 中保存代码和校验清单，Release 保存权重及示例对局；日常训练快照单独归档。

## 离线试打一手

先克隆仓库，以下命令均在仓库根目录运行。验证环境为 Linux x86-64、Node.js 22.22.3、Python 3.11 和 PyTorch 2.8。推理与示例训练均可使用 CPU。

```sh
git clone https://github.com/AxelHu/keyforge-tco-bot.git
cd keyforge-tco-bot
npm ci
npm run build
npm ci --prefix mica/prepared/training/node
python3.11 -m venv mica/.local/venv
. mica/.local/venv/bin/activate
python -m pip install -r mica/requirements.txt
gh release download mica-v1.4-50824 -R AxelHu/keyforge-tco-bot \
  -p main-50789.pt -p main-parent.pt -D mica/.local/assets
python mica/run.py serve --socket /tmp/mica.sock
```

在另一个终端运行下面的命令。示例向服务发送一个三选一的势力菜单，检查返回的动作属于该菜单。服务启动时会检查权重 SHA-256、卡牌词表和动作编码版本。

```sh
node mica/demo.mjs /tmp/mica.sock
```

要试用续训快照，下载 `main-50824.pt`，启动时使用 `python mica/run.py --model main-50824 serve --socket /tmp/mica.sock`，示例命令末尾也传入 `main-50824`。独立线配对文件见 [release.json](release.json)。

## 接入 Keyteki 和福州服

按仓库的单席流程生成配置，保留自己的站点、账号、套牌和房间设置。在配置的 `self` 对象下设置 `mode` 和 `localActor`。应先启动上面的服务，再用原有 `preflight`、`seat create` 或加入已有房间的入口。[单席操作指南](../docs/operations.md)

```json
{
  "mode": "local-actor",
  "localActor": {
    "socket": "/tmp/mica.sock",
    "sha256": "a6502dee25dc2d7a7b1d0b3e0528e4c4de979b77097f009aeb40be65cc72ae39"
  }
}
```

桥接按座位和修订号提交玩家视角，推理服务为这一席保留循环状态。模型在服务器提供的动作菜单中选择，桥接核对动作身份后发送服务器命令。对手私有手牌或档案出现在输入时，客户端会拒绝该帧。

## 重做一次 PPO 更新

Release 中的四局由 @50789 双方自对局生成，保留两个座位的公开观察历史、己方私有信息、合法动作、行为策略概率和终局结果。下列命令会恢复优化器，把八条玩家轨迹送入正式更新程序，并写出新权重。输出目录须为新目录。

```sh
gh release download mica-v1.4-50824 -R AxelHu/keyforge-tco-bot \
  -p example-rollouts.zip -D mica/.local/assets
python mica/run.py replay-update --out mica/.local/first-update
```

这批数据包含 721 次决策，其中 90 次是选势力。更新日志在 `first-update/learner/progress.jsonl`，权重在 `first-update/learner/1.pt`，两者均位于 `mica/.local/`。这组固定样本适合检查更新能否复现；胜率需要另外安排对局。

## 用冻结裁判生成新的自对局

Release 另附规则裁判和参考对手。裁判在本机推进游戏，策略只看到对应座位的观察。示例池包含 11 个系列的 88 套牌，每个系列有 4 套训练、2 套验证和 2 套测试牌。下面的命令会核对发行包的 SHA-256 及运行文件清单，生成全新的四局双席轨迹，再用它们更新模型。下一次独立实验可以更换 `--seed` 及输出目录。

```sh
gh release download mica-v1.4-50824 -R AxelHu/keyforge-tco-bot \
  -p referee-v1.4.tar.gz -D mica/.local/assets
node mica/prepare.mjs
python mica/run.py train --out mica/.local/selfplay --games 4 --rounds 1 --workers 1
```

要用示例测试牌组评测已发布的检查点，可以运行下面的命令。这里显式选择 @50789。

```sh
python mica/run.py --model main-50789 evaluate --out mica/.local/eval --workers 2
```

自对局使用 [裁判加载接口](prepared/training/node/runtime.mjs) 与 [双席会话](prepared/training/node/session.mjs)。更新可以指定 `--device cuda`，采集进程数由 `--workers` 控制。上述示例课表与生产训练的 2,308 套牌分开维护，正式胜率请以模型卡中注明的评测为准。

## 训练和模型结构

v1.4 主线可训练参数为 **5,167,814**，循环状态宽度为 **416**。动作打分同时读取历史状态、候选动作的语义和该动作所关注的可见牌。估值头还可以读取当前合法菜单。发布的对战入口每次直接用策略选一步。

| 实现 | 负责的部分 |
| --- | --- |
| [policy.py](scripts/policy.py)、[decision_context.py](scripts/decision_context.py) | 循环策略、按动作读取可见牌、菜单估值 |
| [decision-observation.mjs](scripts/decision-observation.mjs)、[adapter](adapter/) | 玩家视角、候选动作和牌桌推理接口 |
| [self_play.py](scripts/self_play.py)、[async_key_ppo.py](scripts/async_key_ppo.py) | 双席采集、行为策略版本、异步队列与更新 |
| [recurrent_ppo.py](scripts/recurrent_ppo.py)、[fit.py](scripts/fit.py) | 全网络 PPO、过期采样修正、钥匙辅助信号 |
| [migrate_decision_context.py](scripts/migrate_decision_context.py) | 扩充输入及模型，保留原策略输出和 Adam 历史 |
| [prepared/training](prepared/training/) | 各代编码的兼容依赖、Protobuf 协议、原始帧重放 |

主线每批安排 112 局，同时训练两个座位。采集端保存实际出牌时的策略概率，学习端利用 V-trace 修正策略版本差异。目标 KL 为 0.01，学习率随实测策略变化调整。辅助信号用公开的钥匙差校正优势估计，价值头仍学习终局胜负。推理、回放更新和牌桌演示均可直接用上述发布物运行。
