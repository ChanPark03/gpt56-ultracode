# GPT-5.6 Ultracode v2.5.1

Private beta of a profile-bound dynamic workflow controller for [Hermes Agent](https://github.com/NousResearch/hermes-agent). Main generates a fresh task-sized graph for each request; the plugin validates and lowers that graph onto Hermes Kanban instead of choosing a canned worker pool or adding another process scheduler.

This is Hermes-native behavioral emulation. It does **not** implement Claude Code's JavaScript workflow API, binary, or syntax.

## Requirements

- Stock Hermes Agent with plugins, hooks, Profiles, and Kanban enabled. No
  companion core patch is required.
- Python 3.11+
- macOS or Linux (`fcntl` is used for controller locking)
- Existing Hermes worker profiles referenced by each workflow
- Codex authentication at `~/.codex/auth.json`; credentials are linked at install time and are never shipped

The bundled policy examples use `codexluna`, `codexterra`, `codexsolwriter`, and `codexsolreviewer`. The plugin does not create profiles, install models, or ship credentials.

## Private beta install

```bash
export HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
hermes plugins install ChanPark03/gpt56-ultracode --no-enable
hermes plugins enable gpt56-ultracode-runtime
python "$HERMES_HOME/plugins/gpt56-ultracode-runtime/scripts/install_runtime.py"
for profile in codexluna codexterra codexsolwriter codexsolreviewer; do
  hermes -p "$profile" plugins enable gpt56-ultracode-runtime
done
```

Start a fresh Hermes session after enabling it. The plugin registers the bundled skill so requests such as `gpt56-ultracode로 이 작업 해줘` can make Main compute the execution surface and topology from the current task.

Registration is profile-selective: Main/default receives only `ultracode_workflow`,
controller commands, and the skill; managed Luna/Terra/Sol worker profiles receive
only `ultracode_node`. Required lifecycle and completion hooks remain enabled in both.

The `desktop/plugin.js` run pane installs under `$HERMES_HOME/desktop-plugins/gpt56-ultracode-runtime/plugin.js`; `after-install.md` contains the profile-aware copy command. It is enabled on first discovery while respecting an existing user-disabled preference.

The installer replaces only a recognized legacy compatibility wrapper under the Hermes bin directory with a symlink to the packaged wrapper. An unrelated executable at that path fails closed.

The plugin registers `/ultracode` and the spelling-preserved `/gpt56-dynamyicworkflow` alias.
Saved definitions support project and personal scopes with project-first lookup, and run arguments may be any JSON value.
`start` returns one guarded background watcher handoff. Run it once with the terminal tool's completion notification. The guard recognizes concrete `hermes ultracode watch` commands through common shell/env/precommand wrappers and substitutions it can prove, without blocking unresolved dynamic commands that may be unrelated; manual wait/poll/log of the registered watcher remains blocked. A committed root completion without its effective terminal event remains `RUNNING + reconcile_needed` until the watcher or the every-turn pre-LLM recovery sweep restores the event across all discovered boards after independently proving every logical node accepted. Its bounded terminal notification carries compact identity/verdict/digest metadata and a selective status reference that returns only the durable workflow `return` value when fetched once.

## Execution policy

- Main partitions the current request by real dependencies and write conflicts, then calculates `max_active` from the widest ready wave; validation enforces Claude's 16-concurrent/1,000-total-agent ceilings, including every declared retry.
- The official-compatible default size guideline is `medium` (aim below 15 agents), not a fixed allocation. Two independent units create two workers; twelve create twelve. Projection telemetry remains visible, while this opt-in Ultracode runtime hides Claude's redundant `Large workflow` warning; a non-Ultracode warning surface warns only above the default 25-agent bound, while an explicit guideline warns at or above its bound.
- Token, context-size, workflow elapsed, projected runtime, and graph-size values are advisory telemetry. They never reject a graph, block a tool, or overturn accepted completion. Independent serialization bounds and the 16-concurrent/1,000-total-agent caps remain hard.
- The notification watcher has no implicit elapsed deadline; only an explicitly supplied watcher timeout ends observation early.
- Small deterministic work may stay in Main, short bounded reasoning may use normal delegation, and durable dependency/fan-in work uses `ultracode_workflow`.
- Every non-trivial graph declares one terminal `return`; use a synthesis agent only when semantic aggregation is required. Intermediate worker output stays in durable state and moves through explicit `${nodes.*.outputs.*}` references.
- Synthesis templates must consume every physical parent: each map/pipeline stage-zero synthesis must use `${item}` for its concrete mapped value, reference every other unconditional direct parent, and subsequent pipeline/loop stages use `${previous}`.
- Map/pipeline aggregates expose `results` plus a fail-closed semantic `verdict`; every completed pipeline stage is considered even before a continued failure, and any non-pass child remains non-pass at the terminal result. Continue-policy archive uses the stock public transition, then journals failure evidence; an interruption between those operations is repaired idempotently because stock Hermes exposes no cross-store transaction.
- Completion outputs retain the 64 KiB/depth-20/item-count bounds before and after redaction; verdict and summary are also raw-bounded then redacted before digesting or persistence, while summary plus metadata, the raw/semantic digest envelopes, and persisted metadata are each capped at 64 KiB. Block reasons are likewise raw-bounded, redacted, re-bounded, and only the normalized form is persisted. Dynamic aggregate output is bounded to 256 KiB before durable persistence.
- Parallel write nodes use isolated worktrees. Start probes Git admin write capability before creating the workflow root, and parallel dynamic writers cannot share one `dir` workspace.
- Named skills are checked with each target profile's native resolver before any cards are created; Main omits unverified skills and keeps packets self-contained.
- Write nodes are never retried automatically.
- Managed leaves cannot create nested work, delegate, or schedule recursive jobs.
- Stale completions are rejected by workflow, run, input, revision, and digest fences. Persisted v2.3 dynamic events reconstruct missing verdicts from durable child/failure-event evidence, and only their exact legacy input binding bypasses the v2.4 failed-task identity field.

## Security, privacy, and cost

The plugin is opt-in and registers lifecycle plus pre/post tool hooks. Review the source before enabling third-party code. It contains no credentials, external telemetry, broker integration, or network client. Managed Codex leaves durably accept valid completion before recording final local rollout totals; accounting cannot reverse completion. `max` and `xhigh` reasoning can increase latency and token use.

Private per-run Codex homes live outside the plugin package at `~/.hermes/runtime/gpt56-ultracode/runs` and are removed after worker exit. `HERMES_GPT56_RUN_ROOT` can override that shared Main/worker path.

Existing Hermes approval boundaries still apply to external writes, deploys, destructive operations, money, secrets, and LIVE systems.

Stop/cancel freezes and terminates only exact birth-bound process handles plus marker-authenticated descendants. Every escalation rechecks birth identity instead of signaling a numeric PID or process group, and verified forced termination removes the private per-run Codex home. A vanished worker root with no provable descendant inventory remains `STOP_PENDING`; the runtime never reports successful stop/cancel from an empty scan.

## Development

```bash
python3 -m pytest -q
node --experimental-vm-modules tests/desktop_plugin_smoke.mjs
```

The package suite covers schema validation, DAG/fan-in, bounded loops, approvals, cancellation, reconciliation, stale-run fencing, plugin registration, and portability.

## License

MIT
