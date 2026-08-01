# GPT-5.6 Ultracode

Private beta of a finite, profile-bound workflow controller for [Hermes Agent](https://github.com/NousResearch/hermes-agent). It lowers validated workflow graphs onto Hermes Kanban instead of adding another scheduler.

This is Hermes-native behavioral emulation. It does **not** implement Claude Code's JavaScript workflow API, binary, or syntax.

## Requirements

- Hermes Agent `v0.19.0` or newer with Kanban lifecycle hooks
- Python 3.11+
- macOS or Linux (`fcntl` is used for controller locking)
- Existing Hermes worker profiles referenced by each workflow

The bundled policy examples use `codexluna`, `codexterra`, `codexsolwriter`, and `codexsolreviewer`. The plugin does not create profiles, install models, or ship credentials.

## Private beta install

```bash
hermes plugins install ChanPark03/gpt56-ultracode --no-enable

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
mkdir -p "$HERMES_HOME/skills"
test ! -e "$HERMES_HOME/skills/gpt56-ultracode"
ln -s "$HERMES_HOME/plugins/gpt56-ultracode/skills/gpt56-ultracode" \
  "$HERMES_HOME/skills/gpt56-ultracode"

hermes plugins enable gpt56-ultracode
```

Start a fresh Hermes session after enabling it. The symlink exposes the skill under its bare name so requests such as `gpt56-ultracode로 이 작업 해줘` can select the smallest sufficient execution surface automatically.

The plugin also registers `/ultracode` for explicit workflow control. It does not expose the old dynamic-workflow alias.

## Execution policy

- Small deterministic work stays in Main.
- Short bounded reasoning may use normal delegation.
- Cross-turn recovery, profile routing, dependency fan-in, bounded repair, or pause/resume/cancel uses `ultracode_workflow`.
- Write nodes are never retried automatically.
- Managed leaves cannot create nested work, delegate, or schedule recursive jobs.
- Stale completions are rejected by workflow, run, input, revision, and digest fences.

## Security, privacy, and cost

The plugin is opt-in and registers a `pre_tool_call` hook. Review the source before enabling third-party code. It contains no credentials, telemetry, broker integration, or network client. Model/API cost comes from the worker profiles you configure; `max` and `xhigh` reasoning can increase latency and token use.

Existing Hermes approval boundaries still apply to external writes, deploys, destructive operations, money, secrets, and LIVE systems.

## Development

```bash
python -m pytest -q
```

The package suite covers schema validation, DAG/fan-in, bounded loops, approvals, cancellation, reconciliation, stale-run fencing, plugin registration, and portability.

## License

MIT
