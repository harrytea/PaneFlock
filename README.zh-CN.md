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

它会打开一个空白 Codex 主对话。先说“看看实验 A 跑得怎么样”，收到派单回执后，就可以接着说“查一下杭州明天的天气”。两项工作可以同时进行，谁先完成就先回报。你也可以继续和主控讨论其他问题。

查资料、操作文件、运行命令和验证都由任务页里的独立 Worker 执行。主窗口保留焦点，负责分发、答疑和验收。Worker 完成时，程序等主对话空闲，将通知送回这个对话。主控读取完整报告，验收后由程序分别退出 Worker、归档对话和关闭窗格。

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

每次启动会创建私有 Unix socket，让前端和通知程序连接同一个 Codex 后端。主控使用只读配置，禁用 Shell，Worker 沿用自己的 Codex 配置。如果本机的 `codex` 包装器总是追加 `--no-daemon`，可用 `PANEFLOCK_CODEX=/path/to/native/codex paneflock` 指定主控的原生 CLI，也可将 `~/.config/paneflock/codex` 链接到该程序。

## 已打开的 Codex 对话

已经在运行的 Codex 对话可以绑定单目标工作流。这种绑定保留原对话的工具和执行方式。需要异步调度主窗口时，在新的 Herdr Shell 中运行 `paneflock`。

Linux 可通过 Herdr 的会话记录、显式 resume UUID，或前台 Codex 独占的对话写锁确认已有对话。macOS 推荐从 Herdr Shell 用 `paneflock run` 新建主对话，已有对话可使用下文的同实例 Shell 手动绑定。在主对话的命令执行环境中运行 `super-agent-activate --check`。返回 `ready_to_activate` 时，可用项目中的目标文件启动本次调度。已绑定的对话返回 `confirmed`。

```json
{"objective":"核对 CSV 导出修复","criteria":[{"id":"header","description":"已验证表头只写入一次"}],"limits":{"max_watchdogs":0}}
```

```bash
super-agent-activate --goal-file goal.json
super-agent enqueue --role worker --request-id csv-review --prompt-file assignment.txt
super-agent status
```

没有会话记录的共享后端（例如已打开的 `icodex`）可以原地配对。让当前 Codex 执行 `super-agent-activate --request-pair`，将返回的 `message` 原样作为下一条用户消息发送。PaneFlock 会核对 Codex 的用户输入记录、该 Pane 中显示的同一条消息和前台进程，再允许激活。此路径需要 Linux、同一个本地 Codex home，以及已启用的 Codex 输入历史。请在配对消息仍在近期终端记录中时激活。

如果工具进程连 Herdr 环境也没有，先在原 Codex 中用 `/status` 查看 Session UUID，按 **Ctrl+Z** 回到启动它的 Shell，执行 `super-agent-activate --pair UUID`。复制返回的 `message`，执行 `fg` 回到原对话，再将消息发出。原进程退出或对话写锁被替换后，配对失效。

如果当前执行环境无法确认主对话属于哪个 Pane，可在同一 Herdr 实例的另一个 Shell 进入项目目录，运行 `super-agent --thread-id UUID start --goal-file goal.json`。UUID 必须来自要接管的主对话。Herdr 也必须能确认对应关系。

## 验收与关闭

新主窗口通过本次会话专属的 `dispatch_task`、`list_tasks`、`read_report` 和 `settle_task` 派单和验收。启动时会打印保存回执的状态目录。已有单目标会话可使用以下 CLI 操作。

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
