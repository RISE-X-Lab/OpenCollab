# IO2Code 黑盒程序重建

[English](README.md)

只凭输入输出行为重建一个隐藏程序。benchmark 是 FromIO 论文
（[arXiv 2605.15334](https://arxiv.org/abs/2605.15334)，代码
[JiaruQian/IO2Code](https://github.com/JiaruQian/IO2Code)）的 IO2CodeBench：125
个小型 Python 函数，每题 8 个可见样例和 15 个隐藏测试，15 个全部通过才算解出。

benchmark 相关的内容全部在本目录；探索协议是 OpenCollab 内置的
[`reconstruct` workflow](../../docs/reconstruct.md)，OpenCollab 同时提供 agent
会话、工具、Docker 环境、预算和轨迹。

```text
main.py        把一道 IO2Code 任务绑定到 reconstruct workflow，用隐藏测试判分，写 result.json
tasks.py       从 IO2Code 检出读取任务（oracle 和隐藏测试留在本进程）
tools.py       query_oracle、check_candidate，候选程序在容器内执行
workflow.py    朴素的"探测、写代码、自检"workflow 和 benchmark 的固定模式（非协议模式）
tests/         离线单元测试（不调模型、不用 Docker、不需要检出）
```

## 前置条件

- Linux 或 macOS，装有 Docker。agent 及其候选检查使用无网络的 `python:3.12-slim` 容器。
- 本示例验证过的 IO2Code 版本：

  ```bash
  git clone https://github.com/JiaruQian/IO2Code.git
  git -C IO2Code checkout ef15827
  export IO2CODE_ROOT=$PWD/IO2Code
  ```

  检出只被本进程读取（oracle 函数、隐藏测试、输入生成器），不会挂载进容器。
- 在 `configs/.env` 里配置好模型（见 [configs/README.md](../../configs/README.md)）：
  `OPENCOLLAB_MODEL`、`OPENCOLLAB_API_KEY`、`OPENCOLLAB_BASE_URL`，只支持 Responses
  接口的模型加 `OPENCOLLAB_WIRE_PROTOCOL=responses`。推理模型请把
  `OPENCOLLAB_MAX_OUTPUT_TOKENS` 调高（下文结果用的是 65536）。会在终端事件里重新加密
  推理内容的模型（gpt-6-luna）需要在进程环境里设
  `OPENCOLLAB_TRUST_STREAMED_OUTPUT_ON_TERMINAL_MISMATCH=1`。

## 运行

在仓库根目录：

```bash
uv run python examples/io2code_oc/main.py --list
uv run python examples/io2code_oc/main.py Abs_Current Extra_PolishRPN \
  --random-share 0.5 --coverage-gate --docker python:3.12-slim
```

每个任务在 `examples/io2code_oc/runs/<run-name>/<task>/` 下拥有独立的
git 工作区和容器，产出 `result.json`（状态、隐藏测试得分、查询数、token、最终程序）、
`oracle_queries.json`（agent 拿到的每一对输入输出及其来源）和 OpenCollab 的
`artifacts/` 轨迹。崩溃或被跳过的题同样会写 `result.json`（状态为
`crashed`/`skipped`），`summary.json` 从运行目录里的全部 `result.json` 重建，
分母不会缩小。`--concurrency N` 并行跑多题，`--resume` 跳过已完成的题，
崩溃或被跳过的题会重试。provider 调用失败且候选与有效输出均为空时，记录为
`infrastructure_error` 并保留 `agent_failures`，恢复时会重试。旧结果中初始提案失败、
候选为空却标成已完成的记录也会重试。
每道留出测试都需要一条结果。评估启动或结果交付出错时会保留本轮用量，
并在 `--resume` 时重试。

## 模式

| `--mode` | agent 拿到的证据 | 谁查询 oracle |
|---|---|---|
| `paper-active`（默认） | 开始 2 个样例；候选程序过了全部已知样例才发下一批（每批加 2）；连续 5 次晋级提前停止；最多 50 轮 | 内置的 `reconstruct` workflow 按论文 4.6 节协议查询，agent 负责提议输入 |
| `fixed` | benchmark 的 8 个可见样例 | 没有人 |
| `active` | 一开始没有 | agent 通过 `query_oracle` 自己查，上限 `--max-queries` |

`paper-active` 就是内置的 `reconstruct` workflow，对应论文仓库里的
`run_active_dio_agent.py`（批大小、晋级规则、早停、被拒提议的重试、选最终程序的阶段分）。
写程序的那一步是 OpenCollab 的 agent 会话，不是论文的进化式 DIO-Agent。`main.py` 只负责绑定：
oracle、benchmark 的输入生成器、容器内执行候选程序、工具，以及结束后的隐藏测试判分。

工作区中出现指向 `/workspace` 内部的绝对符号链接时，归档评估与隐藏测试会将工作区
复制到独立容器中的同一路径。评估镜像保留 agent 容器内的文件变更，例如运行过程中安装的依赖。
Git 保留原始链接内容和索引。每次评估结束后清理独立容器和镜像。

## 可选的验证纪律（reconstruct workflow 的参数）

| 开关 | 规则 |
|---|---|
| `--random-share 0.5` | 每批一半输入来自 benchmark 自带的生成器而不是 agent，让一部分证据独立于 agent 的假设 |
| `--coverage-gate` | 已知输入覆盖了 workflow 定义的结构性类别（空、单元素、边界值、重复……）后，晋级才计入早停；缺的类别会明确要求 agent 补 |
| `--memorisation-gate` | 把已知输入原样写进程序的候选不算通过验证 |
| `--complexity-gate` | 过于复杂的候选通过时需要更多证据才计入 |
| `--domain-check` | agent 提议的输入超出题目数值范围则拒绝 |
| `--rea` | 以上全部，且 `--random-share 0.5` |

## 结果

结果与复现条件已合并到[英文 README 的结果部分](README.md#results)：
覆盖 115 道非多模态题，模型 `gpt-6-luna`，每题每种设置各跑一次；全部 15 个隐藏测试
通过才计为解决。固定协议为 90/115（2.3M tokens），论文协议为 104/115（12.7M），
加入随机输入与覆盖检查为 113/115（18.4M），全部五项纪律仍为 113/115（30.4M）。
英文结果部分保留版本、失败任务和 DeepSeek 复测，避免多处维护同一份数据。
10 道多模态题需要运行时的视觉模型，未覆盖。

## 信任边界

oracle 和隐藏测试不离开本进程。agent 容器和评估容器均禁用网络。
候选程序在容器内执行，超时 30 秒，输出按 IO2Code 评测器的规则比较。任务名不会给
agent 看（很多任务名直接写出了规则）。
