# PaneFlock

[English](README.md) · 简体中文

在 Herdr 里把目标交给 Codex 主对话。主控留在原标签页，Worker 和 Reviewer 各自使用独立的 Codex 对话。切到同一窗口里的 `Tasks-…` 标签页就能看到它们的进展。任务、报告和清理回执保存在本机。

## 安装

需要 Python 3.11+、Herdr 和已配置模型的 Codex CLI。端到端模型协作已在 Linux 上验证。macOS 的新会话入口使用系统 `ps` 核对进程身份，兼容性工作流可在 GitHub Actions 查看。Windows 用户可把三个工具都装在同一个 WSL2 Linux 环境。已联调版本为 Herdr 0.9.5 和 Codex CLI 0.172.0。

用 pipx 从 GitHub 安装。在虚拟环境中也可以使用 pip 安装。

```bash
pipx install git+https://github.com/harrytea/PaneFlock.git
paneflock check
```

空用户目录中，Herdr 默认还未安装 Codex 集成。如果检查提示缺少 hook，请运行 `herdr integration install codex` 并重新检查。先在目标项目中打开一次 Codex，确认自己的模型能回复，按界面提示审阅项目或新安装的 hook。

## 使用

在已信任项目的 Herdr Shell 里直接输入：

```bash
paneflock
```

它会打开一个空白 Codex 主对话。直接说想办的事，例如“帮我查一下杭州明天的天气，再看看实验 A 的进度”。主控判断两项工作能否独立进行，并决定如何分工；派单后可以切到任务页看进展。闲聊、讨论想法和简单问题由主对话直接回应。如果你明确要求“只在当前对话做”，主控会遵从。

如果启动时已经有明确目标，也可以把目标写在命令里：

```bash
paneflock run '修复 CSV 导出丢失表头的问题，并验证修复结果'
```

已经有明确分工时，用 `--task` 交给程序派发。每个参数对应一个 Worker。新任务会平分任务页中面积最大的任务窗格，按行列排列。每页最多 8 格，Worker 和 Reviewer 共用；满员时，后续任务等到有空位且满足依赖和资源条件后启动。派单时焦点留在当前标签页。下面的任务只读。

```bash
paneflock run '核对 CSV 导出的修复方案' \
  --task '查看导出函数，定位表头丢失的条件' \
  --task '查看现有测试，列出缺少的断言'
```

单个初始 Worker 需要写文件时，用 `--write-path PATH` 指定范围。需要不同写入范围的多个 Worker 可由主控分别派单。`--criterion` 可重复指定验收条件。主控负责核实产物并判断是否通过。程序核对身份、记录决定、执行清理。Reviewer 可用 `enqueue --role reviewer` 派到任务页，启动参数为 `--ask-for-approval never --sandbox read-only`。

如果项目自己的 Codex 配置设置了 `developer_instructions`，按 Codex 的优先级，它可以覆盖 PaneFlock 的会话配置。这个项目会优先遵循自己的分工约定。

## 已打开的 Codex 对话

Linux 支持自动发现已有对话。macOS 推荐从 Herdr Shell 用 `paneflock run` 新建主对话，已有对话可使用下文的同实例 Shell 手动绑定。在主对话的命令执行环境中运行 `super-agent-activate --check`。返回 `ready_to_activate` 时，可用项目中的目标文件启动本次调度。已绑定的对话返回 `confirmed`。

```json
{"objective":"核对 CSV 导出修复","criteria":[{"id":"header","description":"已验证表头只写入一次"}],"limits":{"max_watchdogs":0}}
```

```bash
super-agent-activate --goal-file goal.json
super-agent enqueue --role worker --request-id csv-review --prompt-file assignment.txt
super-agent status
```

如果当前执行环境无法确认主对话属于哪个 Pane，可在同一 Herdr 实例的另一个 Shell 进入项目目录，运行 `super-agent --thread-id UUID start --goal-file goal.json`。UUID 必须来自要接管的主对话。Herdr 也必须能确认对应关系。

## 验收与关闭

主控按下列步骤处理每个 Worker。状态目录在启动时打印。`run` 会把含有该目录的完整 CLI 命令交给主控。

1. 用 `status` 查看任务 ID、Pane 和 Session。使用相同 request ID 重试同一派单可以去重。
2. 窄 Pane 把 JSON 折断时，程序会用 Codex 的 `thread/read` 读取同一 Worker 最近一个已完成回合的原文，再校验任务 ID 和报告标记。用 `read-report --task-id ID` 读完整报告，核验任务产物。报告自带 `report_path` 和 SHA-256。
3. 用 `decide --task-id ID --decision accepted --evidence FILE` 记录通过的依据。确认该任务没有存留作业后，运行 `cleanup --task-id ID --confirm-no-background`。
4. 查看 `exit`、`archive`、`close` 三项回执。过渡状态如 `exit_pending` 可以继续查询。归档失败会留在账本，修复后可对该任务执行 `retry-archive`。
5. 主目标的每项验收条件都有对应证据时，使用 `finish --evidence-file FILE`。文件格式如 `{"c1":["/path/to/verified-result"]}`。

主控正常退出后，`run` 随之结束。中途退出会保留账本和仍在运行的 Worker。接管前先核对原对话、实例及状态目录。若绑定失败，原因记录在该目录的 `launch-error.txt`。Herdr 负责终端显示，本项目负责派单与回收。对话如何拆分、报告是否充分，仍取决于主控判断。

## 本地开发

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
python -B -m unittest discover -s tests
```

Python 运行时仅使用标准库。状态目录应位于支持文件锁的本机文件系统。包中不包含模型、网关配置或登录凭据。
