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

Ask “See how experiment A is doing.” As soon as you receive the queue receipt, you can ask “Check tomorrow’s forecast for Hangzhou” in the same chat. Each assignment runs in a visible worker. The lead can discuss other questions while both are running. Reports are delivered in completion order when the lead is idle.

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

- The lead keeps its tab and focus. Select the new `Tasks-…` tab to watch workers and reviewers. PaneFlock halves the largest task pane to form rows and columns. Up to eight task panes share the tab. Further assignments wait for a free slot and their dependencies or reserved resources. The lead uses session-scoped tools to dispatch tasks, list receipts, read reports and record decisions. The launcher prints the local ledger directory.
- The lead uses a read-only Codex backend with the shell disabled. The TUI and notifier share a private Unix socket. Workers run separate Codex processes with their own configuration.
- The lead reads the complete worker report, verifies the output, and records its decision and evidence. Cleanup records exit, archive and pane closure separately. A worker with a surviving job stays open.
- Closing a Herdr client detaches it from the running server. Exiting the lead ends its bridge. The local ledger and surviving workers can be inspected before recovery.

Existing chats bound with `super-agent-activate` keep the single-goal workflow. Start `paneflock` in a fresh Herdr shell to open an asynchronous dispatcher.

In an existing chat, ask Codex to run `super-agent-activate --check`. A verified foreground returns `ready_to_activate`; an active bridge returns `confirmed`. For a hookless shared backend, run `super-agent-activate --request-pair` in the chat, then submit its exact `message` as your next user message. Activation checks both Codex input history and that pane's recent submitted prompt. Activate while the prompt is still in the transcript.

If the tool shell also lacks Herdr context, use `/status` in the original TUI, press **Ctrl+Z**, and run `super-agent-activate --pair UUID` at its shell. Copy the returned message, run `fg`, then send the message in the same chat. Pairing requires Linux, a shared local Codex home and enabled input history. It is scoped to that frontend process and the lifetime of the original thread writer file.


## Platform coverage

| Environment | Coverage |
| --- | --- |
| Linux | The interactive lead/worker lifecycle has been exercised with a live provider. Linux can identify an existing foreground Codex by its resume UUID or exclusive thread writer lock. |
| macOS | The new-conversation launcher uses the system `ps` for process ancestry. For an existing lead, bind from a shell in the same Herdr instance using its verified session UUID. Lost pane-creation receipts without an ownership proof require operator reconciliation. |
| Windows | Run the Linux tools together inside WSL2. Native Windows terminals are outside the supported runtime. |

The [compatibility workflow](https://github.com/harrytea/PaneFlock/actions/workflows/compatibility.yml) installs the built wheel on Ubuntu and macOS. It also exercises the upstream tools with an empty user profile. The Codex integration test uses a loopback Responses fixture so it can check a real persisted thread and archive receipt without a paid model account.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `paneflock check` reports a missing command | Install the CLI in the same environment as Herdr. Run `herdr --version` and `codex --help` in that shell. Codex needs `archive`, `app-server` and `--no-daemon`. |
| A CLI wrapper adds `--no-daemon` to a remote TUI | Set `PANEFLOCK_CODEX=/path/to/native/codex` for the launcher, or symlink `~/.config/paneflock/codex` to the native executable. |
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

With the upstream tools on PATH, run `python tests/integration/herdr_panes.py`, `python tests/integration/codex_roundtrip.py` and `python tests/integration/dispatcher.py` for the isolated real-tool checks. Python runtime dependencies are all from the standard library.
