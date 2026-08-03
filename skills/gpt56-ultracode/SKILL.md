---
name: gpt56-ultracode
description: Use when gpt56-ultracode or /gpt56-dynamyicworkflow is invoked, or durable profile-bound execution materially helps.
---

# GPT-5.6 Ultracode Dynamic Workflow

## Identity and boundary

`/gpt56-dynamyicworkflow` is the spelling-preserved alias. This is a **repo-agnostic Hermes implementation of Claude Code's public Ultracode Dynamic Workflow behavior**.

Keep three layers distinct:

1. Skill without an active plugin: **policy-level behavioral approximation, not runtime parity**.
2. Skill with runtime v2 plus its Desktop extension: a finite **Claude-style lifecycle executor** over existing Kanban tasks, links, runs, and events, implemented entirely outside the Hermes repo.
3. Claude JavaScript syntax, binary, or API compatibility: intentionally not claimed.

`hermes.ultracode/v1` is the workflow IR protocol identifier, not the plugin release version. Report both separately when version identity matters.

Main generates a new workflow IR from the current request and evidence; the plugin never chooses a fixed worker count or canned topology. `agent()` and `parallel()` remain planning notation. `kind: "task"`, `kind: "map"`, `kind: "pipeline"`, and `kind: "loop"` are executable JSON IR compiled through `ultracode_workflow`. The plugin enforces the generated dependencies, item-streaming pipelines, bounded fan-out/loops, stop/restart, stale guards, and terminal state.

Main is the only top-level orchestrator. Leaves never spawn. Project policy comes from the assigned context and applicable leaf skills, not this global skill.

Superpowers plans are specification and acceptance input, not an execution schedule. Ultracode owns DAG compilation, dependency ordering, fan-out, and scheduling. Plan task numbering or written order never creates a `needs` edge.

## Start order

Scale the plan to the request; a small request needs only a micro-plan.

1. **PLAN SKELETON** — objective, completion evidence, constraints, assumptions, approvals, likely route.
2. **BRAINSTORM / DISCOVER** — inspect enough current state to choose safely. Use brainstorming for new or ambiguous behavior and systematic debugging for deterministic failures.
3. **GENERATE WORKFLOW** — Main computes phases, dependencies, generated roles, profile routes, outputs, checks, finite budgets, approvals, and stop conditions from the current task. Never copy a previous topology merely because it worked once.
4. **EXECUTE** — materialize only the next useful direct, ephemeral, or durable path.
5. **VERIFY** — run the smallest authoritative checks against the current artifact.
6. **SYNTHESIZE** — return one conclusion with evidence, residual risk, and genuine blockers.

Apply the matching Superpowers skill, Karpathy Guidelines, and Ponytail full. Implementation uses test-driven-development; completion uses verification-before-completion.

A direct user status, task-list, or “why?” question has priority over workflow execution. Perform at most one read-only status/list lookup, then give the user a visible answer before any preview, start, reconcile, or control action. Do not defer that reply behind background work.

## Pick the first sufficient execution surface

1. `direct()` — Main handles a small deterministic task.
2. `agent()` via `delegate_task` — short, bounded, ephemeral reasoning where inherited routing is sufficient. `delegate_task children inherit Main's model`; it cannot provide per-node Luna/Terra/Sol effort separation.
3. Durable executor — use `ultracode_workflow` when any of these materially matters:
   - cross-turn recovery;
   - profile-bound Kanban model/effort routing;
   - dependency or fan-in enforcement;
   - conditional bounded repair;
   - pause/resume/cancel;
   - restart reconciliation.

This matches `/effort ultracode`: Main decides per request whether to work directly, use ephemeral subagents, or generate a durable workflow. Kanban is optional. Never turn a small request into a board merely because the runtime exists.

Under an explicit Ultracode invocation, do not use subagent-driven-development's blanket sequential implementer executor. Compile the requested work into Ultracode's dependency graph instead.

## Dynamic topology

Main computes a fresh graph from actual dependencies. Do not hardcode an agent count, fixed role roster, or fixed `max_active`:

1. Inspect enough current state to identify concrete work units, output dependencies, mutation ownership, and verification barriers.
2. Partition only conflict-free units into the same ready wave. Shared files, migrations, mutable services, and producer outputs create dependencies; labels such as "researcher" do not.
   Compile real `needs` edges from each plan task's `Files`, `Consumes`, and `Produces`: a consumer depends on its producers, and overlapping mutation ownership is ordered. Numbering and prose order alone do not create dependencies.
3. Compute `max_active = min(configured runtime ceiling, widest conflict-free ready wave)`. The official-compatible ceiling is 16; it is a ceiling, never a target.
4. Compute `max_physical_nodes` from the worst-case generated expansion: static tasks, map items, pipeline stages, retries, and bounded loop iterations. Do not copy a stock number.
5. Use the official size guideline as advice, not allocation: `small` aims below 5 agents, default `medium` below 15, `large` below 50, and `unrestricted` has no guideline. Never create filler agents to reach a range.
6. Recompile later work from durable outputs when discovery changes the topology. Main may run several successive workflows for understanding, change, and verification instead of pretending the first graph knew everything.

Generated primitives:

- `agent()` — one bounded packet;
- `parallel()` — independent packets without shared mutation;
- `map()` — bounded runtime fan-out over one declared list output;
- `pipeline()` — item-streaming stages; each item advances without a global stage barrier;
- `loop()` — check → repair → recheck until pass, verified no-progress, blocker, or safety cap;
- `synthesize()` — one final fan-in node produces the result Main uses for the only user-facing conclusion.

Illustrative shapes only; never copy their width without recalculating:

```text
small fix: PLAN -> direct -> check
independent inspection: PLAN -> parallel readers -> fan-in synthesis
implementation: PLAN -> writer -> deterministic check -> risk-based review
failure repair: reproduce -> root fix -> check -> bounded recheck only while evidence improves
```

Do not add standing roles or profiles for labels such as researcher or tester. Generate the role inside each packet and reuse existing capability profiles.

## Compile a durable workflow

Before `preview`, inspect the current state and make the request self-contained. Generate the JSON IR from that state; do not start from a fixed example budget or node count. Set `size_guideline` (`medium` when omitted), calculate `budget.max_active` from the widest conflict-free wave, and calculate `budget.max_physical_nodes` from bounded expansion. Every graph has explicit finite budgets; every agent template has a runtime cap. Optional `inputs` declare typed saved-workflow arguments. Agent templates may set exact `tools`, `max_context_chars`, and `max_tokens`; the runtime adds only task inspection/attachment reads plus its completion/block/heartbeat controls. Status separates provider/Codex-observed tokens from a conservative runtime-packet estimate when Codex emits no usage notification. The packet estimate is checked before dispatch, and observed usage stops subsequent work once the budget is exhausted; one already in-flight model call may finish.

Every multi-agent graph ends in one fan-in `synthesize` task that depends on all required terminal producers. Intermediate worker output remains in the durable workflow and does not become user-facing Main context. Write, review, and synthesize nodes must set `goal_mode: false`; only read nodes may use goal mode for genuinely open-ended discovery. Review nodes declare narrow finding/verdict evidence outputs, never broad implementation payloads or copied intermediate outputs.

Before parallel write nodes, preflight workspace and Git capabilities. Give concurrent writers distinct worktrees or non-overlapping owned paths. If a linked worktree's external gitdir is not writable, have the leaf produce a patch/artifact and route application through one trusted integrator instead of letting several workers fail on the same lock.

Treat skills as profile-scoped capabilities. Main's loaded skill catalog is not evidence that an isolated Luna/Terra/Sol profile has the same skill. Attach a named `skills` entry only after the target profile's native resolver confirms it; otherwise omit it and put the complete role/acceptance contract in the packet prompt. Start performs this capability preflight before creating the workflow root, so an unknown skill is a plan error rather than a wave of crashed cards.

Use `needs` for dependencies and all-parent fan-in. Independent runnable nodes become parallel automatically. Conditions support `equals`, `in`, and `exists`. Conditions and `${nodes.<id>.outputs.<key>}` references may read only transitive `needs` ancestors; map/pipeline list sources remain direct dependencies. One canonical lowercase identifier grammar (including `_` and `-`) governs declared outputs and references. An authored prompt, `when`, or map/pipeline list-source output reference requires durable completed/adopted producer metadata and the declared key before materialization: missing/skipped data blocks, while an explicitly produced JSON `null` remains a valid referenced value (and still fails the list type check). The top-level `request` is opaque workflow input and may interpolate only typed `${args.<name>}` values, so it cannot launder a node output into an unrelated branch. Typed argument values are bound into immutable approval identity, but prompt `${args.*}` tokens resolve only during the same one-pass traversal of the original validated template; argument bytes are never rescanned as template syntax. Prompts may also use `${request}` and dynamic `${item}`, `${index}`, `${previous}` inside map/pipeline templates. Only references authored in the validated template are resolved; request, item, previous, and output-derived strings are inserted opaquely and never receive a second reference-expansion pass. `kind: "map"` expands a bounded runtime list; `kind: "pipeline"` starts each item's next stage as soon as that item's parent stage finishes; `kind: "loop"` is a bounded check/fix cycle. Both loop agents must declare `progress_key`; a write-mode fix must also declare `progress_artifacts` output keys. Another iteration requires changed runtime-hashed bytes at the same resolved artifact path; path substitution and worker revision prose are not progress.

Always use the mutation-free approval sequence:

```text
preview = ultracode_workflow(action="preview", spec=<validated JSON>, arguments=<optional typed args>)
# Explicit Ultracode invocation authorizes local, non-external execution in this request;
# start immediately after the immutable preview instead of asking a second time.
ultracode_workflow(action="start", spec=<same JSON>, arguments=<same args>, approval_token=preview.approval_token)
```

Show the generated preview in tool progress. A node with `approval: "required"`, or any external/destructive/money/LIVE boundary, still waits for its existing explicit approval. Reusable definitions use `save`, `load`, `list_saved`, then `start(saved_name=..., arguments=..., approval_token=...)`. The approval token binds the exact immutable definition plus arguments. The returned root task ID is the `workflow_id`. Do not separately create/link managed Kanban cards; the executor owns lowering, attempts, and idempotency.

### Background handoff and terminal return

Immediately after `start`, launch exactly one `hermes ultracode watch <workflow_id> --board <board>` process with `terminal(background=true, notify_on_complete=true)`, then return control to the conversation. Do not call `process.wait`, manually poll status, or stream intermediate worker results into Main. A user message that arrives while the watcher runs is answered normally; the workflow remains independent.

The watcher exits once with a terminal or attention envelope. Attention means approval/pause or the watcher's bounded safety deadline; on a deadline, call `ultracode_workflow(action="reconcile", workflow_id=...)` once and re-arm the same watcher only if the workflow remains nonterminal. Otherwise call `status` once, then either compile the next evidence-driven workflow and arm its watcher or produce the final synthesis. Never leave a terminal watcher notification as the last turn without a concise user-visible result. This matches the public workflow behavior: background execution, a responsive session, intermediate state outside conversation context, and one report at the end.

### Hard fail: never downgrade a named workflow to raw Kanban

Loading this skill proves policy availability only; it does **not** prove that the current Main process loaded the active plugin implementation. Before the first mutating node, require one read-only live `ultracode_workflow(status|reconcile)` probe through the registered tool handler. A plugin listed as enabled on disk is insufficient because an already-running Main may retain a stale module or tool-handler signature.

If a live plugin call fails with a registration, handler-signature, injected-context, schema, or stale-code error:

- classify the executor as inactive/stale for this Main process;
- do **not** call raw `kanban_create` for would-be managed nodes;
- do **not** direct-import the runtime as a production workflow substitute;
- preserve the plan and current artifact, then reload/restart the owning Main process and repeat the live read-only probe;
- only after the probe passes may the executor materialize nodes.

Raw Kanban lacks the executor's per-node retry fence, current-run binding, output schema, reconciliation, and cancellation semantics. Silently falling back therefore stops being Ultracode even when profiles and card prose look identical.

Main inspects managed workflows with `ultracode_workflow` `status`/`events`; leaves use their injected packet context. `ultracode_node` is only for `complete`/`block`.

Controller actions:

```text
ultracode_workflow(action="health")
ultracode_workflow(action="list")
ultracode_workflow(action="status", workflow_id=...)
ultracode_workflow(action="events", workflow_id=..., after_event_id=...)
ultracode_workflow(action="reconcile", workflow_id=...)
ultracode_workflow(action="pause", workflow_id=...)
ultracode_workflow(action="stop", workflow_id=..., node_id=<optional>)
ultracode_workflow(action="resume", workflow_id=...)
ultracode_workflow(action="restart", workflow_id=..., node_id=<optional>)
ultracode_workflow(action="approve", workflow_id=..., node_id=..., approval_scope=...)
ultracode_workflow(action="cancel", workflow_id=..., reason=...)
```

`status`, `events`, `list`, `load`, `preview`, and `health` are read-only. `reconcile` is the explicit recovery trigger. `pause` blocks new dispatch while in-flight leaves may finish. Ready cards are held with an atomic ready-only/no-run/no-claim CAS; if a dispatcher claim wins, control rereads the running card and stays pending until the birth/termination rail is proven. `stop` terminates selected/all in-flight leaves, records a checkpointed attempt boundary, and preserves completed result digests. A `running` card without a registered PID remains `STOP_PENDING` across the claim→spawn barrier. The per-run wrapper then records its parent PID in an owned mode-0400 birth handoff marker before app-server launch; the plugin opens that marker without following symlinks, binds it to durable claim/spawn events and the exact process create-time, and persists the identity for the run. Control also requires exact task/run/claim-lock process markers, snapshots that worker and its descendants, and proves both a complete process inventory and every captured birth identity extinct before recording `STOPPED`; marker mismatch, PID reuse, `AccessDenied`/inventory uncertainty, surviving descendants, or hold-CAS uncertainty remains pending. `resume` releases a pause; `restart` creates a fresh attempt only for stopped work while reusing completed nodes and workspaces. `approve` binds the exact node and scope. `cancel` preserves completed results and archives only unfinished cards; an uncertain live worker stays `CANCEL_PENDING`, and `CANCELLED` is idempotent only after actionable cards and owned workers are zero.

The Desktop `Ultracode Runs` pane polls the authenticated plugin API every two seconds, displays node/progress/token/event state, exposes pause/stop/resume/restart/cancel, and raises terminal notifications. Main uses the separate one-shot CLI watcher above rather than polling inside the model turn. The append-only Kanban event journal survives process and Desktop reloads.

At session start, reconcile unfinished workflows that the user explicitly resumes; do not silently revive unrelated or terminal work.

## Managed leaf contract

Each physical card already contains its workflow identity, resolved prompt, declared outputs, input digest, runtime limit, and profile route. A leaf performs only that packet and never creates siblings or delegates. Codex app-server workers may not receive native Kanban/plugin tools even when those names are in the packet allowlist. Their isolated worker `AGENTS.md` therefore uses the plugin-local `worker_cli.py show|complete|block` terminal bridge, which requires and rechecks the exact task, current run, and dispatcher claim-lock capability before every read or mutation; task/run IDs alone are not authority. It then calls the same run-fenced runtime transitions; never substitute raw `hermes kanban` or direct SQL.

Success must use:

```text
ultracode_node(
  action="complete",
  verdict="pass|changes_required|...",
  summary="concrete handoff",
  outputs={<exactly every declared output>},
  artifacts=[<existing paths>]
)
```

A genuine blocker must use:

```text
ultracode_node(
  action="block",
  reason="specific missing dependency/evidence/capability/input",
  kind="dependency|needs_input|capability|transient"
)
```

Managed leaves do not create nested work or recursive schedules. Normally they use `ultracode_node`; that path computes output/artifact digests, applies the current-run fence, records structured metadata, and triggers reconciliation.

**Codex app-server compatibility:** its Hermes MCP bridge exposes core Kanban tools but not arbitrary plugin tools. When `ultracode_node` is absent, follow the task packet and call `kanban_complete(summary=..., metadata={"ultracode_submission": {"verdict": ..., "outputs": {...}, "artifacts": [...]}})` or `kanban_block(reason=..., kind=...)`. The plugin `pre_tool_call` bridge normally performs the runtime-owned transition and suppresses the duplicate core mutation. If Codex instead invokes the equivalent `hermes kanban complete --metadata` shell command, reconciliation adopts only a schema-valid `ultracode_submission`, recomputes all digests, and records `uc_completion_adopted`; bare or malformed CLI completion fails closed. Never call bare completion, create/link nested work, delegate, or recursively schedule.

## Profile routes

| Profile | Runtime route | Use |
|---|---|---|
| visible Main | Sol `max` | topology, approvals, fan-in, final synthesis |
| `codexluna` | Luna `max` | clear low-cost reading or mechanical work |
| `codexterra` | Terra `xhigh` | implementation, integration, balanced verification |
| `codexsolwriter` | Sol `max` | hard design/debugging/mutation when justified |
| `codexsolreviewer` | Sol `max`, read-only | independent hostile review |

On an installed profile, worker app-server model/effort is physically pinned by the plugin's source-contained `runtime-assets/bin/gpt56-codex/codex`; changing profile YAML alone is insufficient. The agreed routes are Luna `max`, Terra `xhigh`, and both Sol workers `max`; generic guidance to use lower effort must not silently rewrite this explicit operator contract. Update its router self-test together with the profile contract, then verify the live worker's native vendor Codex app-server descendant argv; a Node launcher or shell wrapper is not route evidence.

Codex instruction provenance is deliberately split:

- Standalone Codex, Codex App/IDE, and non-Kanban sessions keep the user's normal `~/.codex` config, memories, skills, and global `AGENTS.md`; Ultracode must not edit or replace them.
- Only a process with `HERMES_KANBAN_TASK` routed through the dedicated worker wrapper receives a per-attempt `CODEX_HOME` under the installed plugin's `runtime-assets/codex-ultracode-home/runs/<task>-<run>`. The wrapper rejects caller `model`/`model_reasoning_effort` overrides, creates a fresh run directory, writes the parent worker PID through an atomic mode-0400 birth handoff marker, copies config, links only the immutable bounded-leaf `AGENTS.md`, and copies authentication as a mode-0600 regular file—never a symlink to standalone `~/.codex/auth.json`. The source template disables Codex memories, native multi-agent spawning, goals, hooks, apps, and remote plugins; installation creates only a template-level auth symlink, while every run receives a private regular copy. Per-run files absorb Codex trust/session/auth-refresh writes without mutating the template, standalone Codex, or another worker; the wrapper removes the run home when app-server exits or handles termination.
- Codex then applies OpenAI's official instruction chain: worker-home `AGENTS.md`, followed by project files from repository root down to cwd, with nearer project guidance later. Project guidance supplies repository conventions and safety; the managed task packet remains the scope/output contract and runtime guards enforce no-spawn.
- Packet prompts follow OpenAI's Codex guidance: name the requested behavior, point to relevant code or reproduction evidence, preserve constraints, define exact outputs, and state the verification command. Sol packets that are narrower than open-ended design must explicitly define what done means.

Route by the hardest reasoning in the packet, not prestige. A failed packet first triggers diagnosis of context, scope, permissions, environment, provider, and timeout—not automatic model escalation.

**Post-tool silence watchdog:** if a profile repeatedly retires its Codex app-server with the exact `codex went silent for 90s after a tool result` error while the workspace diff remains byte-identical, classify it as runtime incompatibility rather than a code verdict. Check the installed source, supported config, and current upstream before changing anything. Do not maintain a local Hermes fork or downgrade to raw Kanban merely to increase the hard-coded timeout. Cancel the managed workflow, verify and stop its owned worker PIDs, preserve the clean/WIP hash, then recompile the same work into smaller native stages or a faster appropriate profile such as Terra. Keep retries bounded and do not interpret an app-server session restart inside one run as a successful task retry.

Every generated packet still follows:

```text
ROLE, MISSION, INPUT, OUTPUT, METHOD, CHECK, BOUNDS, EXIT
```

Leaves receive the applicable Superpowers phase skill, Karpathy Guidelines, and Ponytail full. They may make a packet-local micro-plan but may not redesign the global graph.

## Finite convergence and safety

Generate useful phases, active width, physical-node ceiling, loop iterations, elapsed time, and per-node runtime from current evidence before execution. Recompute a later workflow when evidence changes. Ceilings are not targets and never turn a failed correctness gate into PASS.

Stop on the first terminal truth:

- requested outcome plus authoritative checks pass;
- two successive rounds show verified no-progress;
- an actual dependency, input, capability, approval, provider, or safety cap blocks progress;
- cancellation completes or the user changes the task.

A persistent `/goal` is allowed only when the accepted task genuinely must continue across turns; it is not the default and the alias does not authorize it.

External writes, destructive actions, deploys, money, secrets, and LIVE operations still require their existing approval boundaries. Runtime approval is an additional dispatch fence, not replacement authorization.

Bind every result to its workflow, run, input digest, candidate revision, and declared artifact evidence. A stale result cannot reopen current work unless its concrete finding is reproduced against the current artifact. Worker prose and self-supplied hash strings are not independent proof.

## Completion truth

Runtime states are `RUNNING`, `PAUSED`, `STOPPED`, `WAITING_APPROVAL`, `BLOCKED`, `DONE`, `NO_PROGRESS`, `SAFETY_CAP`, or `CANCELLED`. Physical node views additionally distinguish `pending`, `ready`, `running`, `paused`, `stopped`, `done`, `blocked`, `skipped`, `failed`, and `cancelled`.

Main reports:

- `DONE` only when semantic acceptance and required evidence are complete;
- `PARTIAL` for a useful bounded result with optional work deferred;
- `BLOCKED` for missing required evidence, authority, capability, or progress;
- `STALE` for superseded evidence not reproduced on the current artifact.

Distinguish policy configuration, materialized tasks, active workers, test evidence, and semantic acceptance. If `ultracode_workflow` is unavailable, say the plugin is inactive and use only the policy-level fallback; never imply executor enforcement.

Detailed IR, lifecycle, recovery, and acceptance rules: `references/hermes-native-ultracode-runtime-design.md`. Product comparison and parity boundary: `references/claude-code-ultracode-runtime.md`.
