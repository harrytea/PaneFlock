# PaneFlock

English · [简体中文](README.zh-CN.md)

Give a goal to one Codex conversation and watch it delegate work to independent Codex sessions in a dedicated Herdr task tab. Each worker gets a visible pane, its own conversation ID and a saved report. The lead checks the result before the runtime exits the worker, archives the conversation and closes its pane.

## Install

Install Python 3.11 or later, [Herdr](https://github.com/herdrdev/herdr) and [Codex CLI](https://github.com/openai/codex) on the machine where the work will run. Configure Codex with your own account or model provider. PaneFlock uses the commands on your PATH. The reference versions are Herdr 0.9.5 and Codex 0.172.0.

```sh
pipx install git+https://github.com/harrytea/PaneFlock.git
paneflock check
```

If the check reports a missing Herdr Codex hook, run the following once for your user.

```sh
herdr integration install codex
paneflock check
```

Open Codex in the intended project. Verify it can answer a message and review any project or hook trust prompts. The setup check inspects the local tools and integration. A successful model reply verifies your provider separately.

## Run a team

In a trusted project's Herdr shell, open a blank Codex conversation with:

```sh
paneflock
```

Describe what you need, for example “Check tomorrow’s forecast for Hangzhou and see how experiment A is doing.” The lead chooses which investigations can run independently and dispatches them to the task tab. It handles conversation and simple questions directly. If you explicitly ask to work in one conversation, the lead follows that preference.

To open with a goal already in mind, run:

```sh
paneflock run 'Find out why CSV export drops the header and verify the fix'
```

For known independent assignments, pass one `--task` per worker. The runtime dispatches them after it identifies the lead conversation.

```sh
paneflock run 'Review the CSV export change' \
  --task 'Read the exporter and identify when the header goes missing' \
  --task 'Read the export tests and list missing header assertions'
```

Use `--criterion` to record acceptance conditions. For an initial task that edits files, pass a single `--task` with its `--write-path` arguments. The lead can assign different paths to additional workers. These declarations coordinate work. Codex enforces the configured sandbox. The existing `super-agent` command also works.

## What to expect

- The lead keeps its tab and focus. Select the new `Tasks-…` tab to watch workers and reviewers. PaneFlock halves the largest task pane to form rows and columns. Up to eight task panes share the tab. Further assignments wait for a free slot and their dependencies or reserved resources. The lead receives a CLI command with the state directory for this run. Its `status` output includes each task, pane and session ID.
- The lead reads the complete worker report, verifies the output, and records its decision and evidence. Cleanup records exit, archive and pane closure separately. A worker with a surviving job stays open.
- Closing a Herdr client detaches it from the running server. Exiting the lead ends its bridge. The local ledger and surviving workers can be inspected before recovery.

## Platform coverage

| Environment | Coverage |
| --- | --- |
| Linux | The interactive lead/worker lifecycle has been exercised with a live provider. Linux can also discover an existing foreground Codex resume process through `/proc`. |
| macOS | The new-conversation launcher uses the system `ps` for process ancestry. For an existing lead, bind from a shell in the same Herdr instance using its verified session UUID. Lost pane-creation receipts without an ownership proof require operator reconciliation. |
| Windows | Run the Linux tools together inside WSL2. Native Windows terminals are outside the supported runtime. |

The [compatibility workflow](https://github.com/harrytea/PaneFlock/actions/workflows/compatibility.yml) installs the built wheel on Ubuntu and macOS. It also exercises the upstream tools with an empty user profile. The Codex integration test uses a loopback Responses fixture so it can check a real persisted thread and archive receipt without a paid model account.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `paneflock check` reports a missing command | Install the CLI in the same environment as Herdr. Run `herdr --version` and `codex --help` in that shell. Codex needs `archive`, `app-server` and `--no-daemon`. |
| A project always answers in the main chat | A trusted project that defines its own Codex `developer_instructions` can override a named profile. Include the desired routing in those instructions if you want that project to delegate automatically. |
| Binding times out | Check `paneflock check`, review the Codex hook and project trust prompts, and read `launch-error.txt` in the state directory printed at launch. |
| Worker opens but receives no assignment | Check the worker pane for a trust, sign-in or approval prompt. The runtime waits for a recognized empty Codex input before submitting work. |
| The lead cannot reach the local bridge | The lead needs access to its local state and Unix socket. Check its specific sandbox diagnostic and relevant permissions. Choose a local state filesystem with file locking. |

## Development

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
python -B -m unittest discover -s tests
```

With the upstream tools on PATH, run `python tests/integration/herdr_panes.py` and `python tests/integration/codex_roundtrip.py` for the isolated real-tool checks. Python runtime dependencies are all from the standard library.
