# GPT-5.6 Ultracode

Private beta of a finite, profile-bound dynamic workflow controller for [Hermes Agent](https://github.com/NousResearch/hermes-agent). Main generates a fresh task-sized graph for each request; the plugin validates and lowers that graph onto Hermes Kanban instead of choosing a canned worker pool or adding another process scheduler.

This is Hermes-native behavioral emulation. It does **not** implement Claude Code's JavaScript workflow API, binary, or syntax.

## Requirements

- Hermes Agent `v0.19.0` or newer with Kanban lifecycle hooks
- Python 3.11+
- macOS or Linux (`fcntl` is used for controller locking)
- Existing Hermes worker profiles referenced by each workflow
- Codex authentication at `~/.codex/auth.json`; credentials are linked at install time and are never shipped

The bundled policy examples use `codexluna`, `codexterra`, `codexsolwriter`, and `codexsolreviewer`. The plugin does not create profiles, install models, or ship credentials.

## Private beta install

```bash
hermes plugins install ChanPark03/gpt56-ultracode --no-enable
hermes plugins enable gpt56-ultracode-runtime
python "${HERMES_HOME:-$HOME/.hermes}/plugins/gpt56-ultracode-runtime/scripts/install_runtime.py"
for profile in codexluna codexterra codexsolwriter codexsolreviewer; do
  hermes -p "$profile" plugins enable gpt56-ultracode-runtime
done
```

Start a fresh Hermes session after enabling it. The plugin registers the bundled skill so requests such as `gpt56-ultracode로 이 작업 해줘` can make Main compute the execution surface and topology from the current task.

The optional `desktop/plugin.js` installs under `$HERMES_HOME/desktop-plugins/gpt56-ultracode-runtime/plugin.js`; `after-install.md` contains the profile-aware copy command. It remains off until enabled in Desktop Settings → Plugins.

The plugin registers `/ultracode` and the spelling-preserved `/gpt56-dynamyicworkflow` alias.
`hermes ultracode watch <workflow_id> --board <board>` emits one compact terminal/attention notification for a background run; a bounded watcher deadline is attention that callers reconcile and re-arm. Pair it with the terminal tool's completion notification instead of polling from the conversation.

## Execution policy

- Main partitions the current request by real dependencies and write conflicts, then calculates `max_active` from the widest ready wave; the runtime only enforces the 16-concurrent/1,000-total ceilings.
- The official-compatible default size guideline is `medium` (aim below 15 agents), not a fixed allocation. Two independent units create two workers; twelve create twelve.
- Small deterministic work may stay in Main, short bounded reasoning may use normal delegation, and durable dependency/fan-in work uses `ultracode_workflow`.
- Every multi-agent graph finishes through one generated synthesis node; intermediate worker output stays in durable state.
- Parallel write nodes use isolated worktrees. Start probes Git admin write capability before creating the workflow root, and parallel dynamic writers cannot share one `dir` workspace.
- Named skills are checked with each target profile's native resolver before any cards are created; Main omits unverified skills and keeps packets self-contained.
- Write nodes are never retried automatically.
- Managed leaves cannot create nested work, delegate, or schedule recursive jobs.
- Stale completions are rejected by workflow, run, input, revision, and digest fences.

## Security, privacy, and cost

The plugin is opt-in and registers lifecycle plus pre/post tool hooks. Review the source before enabling third-party code. It contains no credentials, telemetry, broker integration, or network client. Model/API cost comes from the worker profiles you configure; `max` and `xhigh` reasoning can increase latency and token use.

Existing Hermes approval boundaries still apply to external writes, deploys, destructive operations, money, secrets, and LIVE systems.

On hosts without OS job containment, a vanished worker root with no provable descendant inventory remains `STOP_PENDING`; the runtime never reports successful stop/cancel from an empty scan.

## Development

```bash
python3 -m pytest -q
node --experimental-vm-modules tests/desktop_plugin_smoke.mjs
```

The package suite covers schema validation, DAG/fan-in, bounded loops, approvals, cancellation, reconciliation, stale-run fencing, plugin registration, and portability.

## License

MIT
