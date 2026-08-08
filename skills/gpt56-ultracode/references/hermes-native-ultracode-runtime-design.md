# Hermes-Native Ultracode Runtime — Design

**Date:** 2026-08-05
**Status:** Runtime v2.5.3 implemented; exact-candidate verification required for acceptance
**Target:** `gpt56-ultracode` / `/gpt56-dynamyicworkflow`
**Boundary:** plugin-only runtime + skill over stock Hermes public plugin and Kanban surfaces

## 1. Decision

Implement a dynamic declarative workflow runtime as a user plugin over existing Hermes Profiles and Kanban.

```text
request
→ Main inspection / brainstorm / debug routing
→ Main PLAN
→ validated workflow IR
→ plugin reconciler
→ existing Kanban tasks, links, runs, events, workspaces, dispatcher
→ structured node outputs
→ branch / fan-in / bounded loop
→ verified terminal state
```

The plugin is not a second scheduler. Kanban remains the only task executor and durable task ledger. The plugin supplies only the unsupported invariants: whole-workflow validation, structured dataflow, conditional materialization, bounded loops, stale-result guards, lifecycle controls, and reconciliation.

## 2. Goals

1. Have Main generate a fresh task-sized topology, role set, active width, and dynamic expansion guidance from each durable request; the plugin never supplies a canned worker count.
2. Route physical nodes to the configured `codexluna`, `codexterra`, `codexsolwriter`, and `codexsolreviewer` profiles.
3. Enforce dependencies and fan-in with existing Kanban task links.
4. Persist the immutable workflow spec, node attempts, structured outputs, artifacts, and control events.
5. Support mutation-free preview, immutable save/start approval, `status`, event journal, `pause`, `stop`, `resume`, `restart`, node approval, idempotent `cancel`, and `reconcile`.
6. Enforce tool/approval boundaries, documented agent caps, explicit per-node liveness controls, bounded dynamic map/pipeline/loops, no-progress termination, and stale-result isolation. Preserve token, context-size, projected runtime, elapsed, and graph-size estimates as advisory telemetry.
7. Survive Main/gateway/worker restart without rerunning completed nodes or duplicating materialized nodes.
8. Leave zero actionable child cards and zero owned live workers after terminal success or verified cancellation.
9. Keep external writes, destructive actions, deploys, money, secrets, and LIVE actions behind existing human approval boundaries.

## 3. Non-goals

- Claude JavaScript Workflow syntax or binary compatibility.
- Arbitrary JavaScript, Python expressions, `eval`, or shell execution by the controller.
- A new scheduler, queue, daemon, or workflow database. The Desktop pane is a read/control view over existing authenticated plugin APIs and Kanban events.
- Cross-workflow result caching.
- Mutation of the approved declarative definitions. Runtime map/pipeline/loop expansion remains output-driven; materially changed topology starts the next generated workflow.
- Forcing durable Kanban execution for small direct tasks.
- Universal Git/worktree/full-suite/release policy; those remain conditional node policy.
- Replacing project tests or deterministic acceptance with LLM verdicts.
- Claiming a provider-hard cumulative token cutoff: plugin accounting is telemetry and cannot stop subsequent tools, reject a graph, or reverse completion.

## 4. Existing Hermes primitives reused

| Requirement | Native primitive |
|---|---|
| durable queue and retries | Kanban `tasks` / dispatcher |
| profile model and effort | task `assignee` profile |
| DAG and fan-in | `task_links` |
| attempt history | `task_runs` |
| structured handoff | completion `metadata` |
| audit and replay | plugin-owned `gpt56_ultracode_events` plus public stock lifecycle reads |
| artifacts | task attachments / completion artifacts |
| time bound | `max_runtime_seconds` |
| retry breaker | `max_retries` and failure counter |
| worker termination | plugin-local `psutil` process-tree inventory bound to task/run/claim, birth handoff, and run-fenced `block_task` |
| human approval | plugin `pre_tool_call` approval directive |
| policy veto | plugin `pre_tool_call` block directive |
| lifecycle observation | `kanban_task_completed/blocked` hooks |
| custom agent surface | plugin `register_tool` / `register_command` |

The existing `workflow_template_id` and `current_step_key` columns are forward-compatible placeholders that the dispatcher does not use. The plugin does not modify or depend on their dormant semantics.

## 5. Components

### 5.1 Slim Main skill

The skill owns:

- when to stay direct, use ephemeral delegation, or compile a durable workflow;
- inspection → brainstorm/debug/discover → PLAN ordering;
- capability-based profile selection;
- task-generated conflict partitioning, profile routes, active width, and expansion budgets;
- approval and completion truth.

It does not implement state transitions in prose. Git/worktree closure and long examples move to conditional references. Target main-body size: approximately 8–9 KB.

### 5.2 User plugin

Minimum files:

```text
~/.hermes/plugins/gpt56-ultracode-runtime/
├── plugin.yaml
├── __init__.py
├── runtime.py
├── dashboard/
│   ├── manifest.json
│   ├── plugin_api.py
│   └── dist/index.js
└── tests/
    ├── test_runtime.py
    └── e2e_profile_canary.py

~/.hermes/desktop-plugins/gpt56-ultracode-runtime/plugin.js
```

No third-party dependency is added; use Python stdlib and installed Hermes APIs.

### 5.3 Tool surface

Main/default profile gets one tool:

```text
ultracode_workflow(action, workflow_id?, spec?, saved_name?, arguments?, approval_token?, node_id?, task_id?)
action = preview | save | load | list_saved | start | list | events | health |
         status | pause | stop | resume | restart | approve | cancel | reconcile
```

Managed worker profiles get one tool:

```text
ultracode_node(action, verdict?, summary?, outputs?, artifacts?, reason?)
action = complete | block
```

Codex app-server workers do not always expose Hermes plugin/Kanban tools. Their isolated worker home therefore provides `worker_cli.py show|complete|block`, a terminal bridge into the same run-fenced runtime functions. Every command requires the task, current run, and dispatcher claim-lock capability from the worker environment and rechecks all three against the board before reading or mutating; task/run IDs alone are insufficient. It is not a raw Kanban or SQL fallback.

One `/ultracode` slash command delegates to the same controller functions. It is a convenience surface, not a second implementation.

## 6. Routing rule

The runtime is used only when at least one is required:

- cross-turn durability;
- profile-bound model/effort routing;
- dependency or fan-in enforcement;
- bounded conditional repair;
- pause/resume/cancel;
- restart recovery.

Otherwise Main acts directly or uses bounded `delegate_task` when inherited-model ephemeral work is sufficient.

## 7. Workflow IR

### 7.1 Top-level shape

Every workflow declares `schema`, `name`, `request`, optional `size_guideline`, an advisory `budget`, and generated `nodes`. A non-trivial graph also declares one `return: {"node": ..., "field": ...}`. Main calculates `budget.max_active` as the smaller of the documented ceiling and the widest conflict-free ready wave. It calculates `budget.max_physical_nodes` from the worst-case static, map, pipeline, retry, and loop expansion. The default official size guideline is `medium` (aim below 15 agents), but guidance is not allocation and creates no minimum worker count. Plugin configuration exposes only the official-compatible 16-concurrent/1,000-total hard agent ceilings; it does not choose the run's topology or silently shrink its requested token/time/context guidance.

### 7.2 Task node

```json
{
  "id": "inspect",
  "kind": "task",
  "needs": [],
  "profile": "codexluna",
  "mode": "read",
  "prompt": "Inspect the named surfaces and return structured findings.",
  "skills": ["systematic-debugging"],
  "workspace": {"kind": "dir", "path": "/absolute/path"},
  "max_runtime_seconds": 600,
  "max_retries": 1,
  "outputs": ["findings", "candidate_revision"],
  "approval": "none"
}
```

Independent runnable nodes are parallel. A task with several `needs` entries is a fan-in/reducer. A `synthesize` reducer explicitly references a declared output from every unconditional direct parent; dependency edges order execution but never inject evidence implicitly. Conditional parents may skip and therefore cannot supply a required reference. Runtime-produced lists use bounded `kind: "map"`; item-streaming stages use bounded `kind: "pipeline"`, where each item advances as soon as its own preceding stage is done. Both require `max_items`, immutable item-digest events, and `fail_fast|continue` policy; worst-case physical size is admitted before mutation.

### 7.3 Conditional node

A task may have one narrow condition:

```json
"when": {
  "node": "review",
  "field": "verdict",
  "in": ["changes_required"]
}
```

Supported operators are `equals`, `in`, and `exists`. There is no general expression language. False conditions produce a durable `skipped` logical result; skipped dependencies count as terminal but provide no undeclared output.

### 7.4 Bounded loop node

```json
{
  "id": "quality",
  "kind": "loop",
  "needs": ["implement"],
  "max_iterations": 2,
  "progress_key": "candidate_revision",
  "progress_artifacts": ["candidate_path"],
  "until": {"field": "verdict", "equals": "pass"},
  "check": {
    "profile": "codexsolreviewer",
    "mode": "review",
    "prompt": "Review the current candidate.",
    "max_runtime_seconds": 900,
    "outputs": ["verdict", "candidate_revision", "candidate_path", "findings"]
  },
  "fix": {
    "profile": "codexterra",
    "mode": "write",
    "prompt": "Repair only verified current findings.",
    "max_runtime_seconds": 1200,
    "outputs": ["candidate_revision", "candidate_path", "changed"]
  }
}
```

The logical loop materializes physical cards such as `quality.check.0`, `quality.fix.0`, and `quality.check.1`. It terminates on:

- `until` satisfied;
- unchanged runtime-hashed `progress_artifacts`, or substitution of a different resolved path for the same output key, after a write fix → `NO_PROGRESS`;
- `max_iterations` exhausted → `SAFETY_CAP`;
- worker block.

A failed correctness gate never becomes PASS because a budget ended. Both check
and fix must declare `progress_key`; a write-mode fix must also declare one or
more `progress_artifacts` output keys. Those outputs resolve to submitted
artifact paths. The controller binds the same resolved path identity across check/fix completions and hashes its bytes at each completion. Only changed bytes at that stable path—not path substitution or a worker-supplied revision string—authorize another write iteration; the revision remains descriptive. Non-write loops without designated artifacts
fall back to the canonical digest of `progress_key`.

### 7.5 Data references

Prompts and declared inputs may reference only:

```text
${request}
${args} / ${args.<key>}
${nodes.<node_id>.outputs.<declared_key>}
${item} / ${index}                 # map/pipeline templates
${previous}                        # later pipeline stages and loop check/fix
```

Resolution is one lexical pass over references authored in the original validated template. Run arguments may be any JSON value; `${args}` binds the whole value and an untyped object may use `${args.*}`. Optional typed inputs remain a Hermes extension. Arguments bind into approval identity in the same pass; the top-level `request` is separately resolved once from its own original text and then inserted opaquely. Argument, request, dynamic `item`/`index`/`previous`, and output-derived strings are never rescanned as template syntax. One canonical lowercase identifier grammar, including `_` and `-`, governs declared outputs, validation, and runtime reference parsing. A condition or direct `${nodes.*}` prompt reference may read only a transitive `needs` ancestor; map/pipeline list sources remain direct dependencies. An authored prompt, `when`, or map/pipeline list-source output reference requires durable completed/adopted producer metadata and a present declared key before consumer-card creation; the same rail accepts completed dynamic aggregate events and fences archived continue-failure task identities separately. Missing or skipped data fails closed, while an explicitly produced JSON `null` is a valid reference value (and still fails the list type check). Undeclared, non-ancestor, cyclic, secret-bearing, oversized, or runtime-overflow references fail closed. Secret argument names are rejected; credential-looking durable values are serialized as `[REDACTED]`.

The declared return node is unconditional, terminal, transitively depends on every required node, and names one declared output field. The bounded terminal notification carries compact identity/verdict/digest metadata plus a selective status reference; Main fetches only the durable return value once when that reference is present. A map or pipeline exposes aggregate `results` and a fail-closed aggregate `verdict`; a synthesis agent is not mandatory when another terminal verifier can return the result directly.

## 8. Validation

Before any card is created, the plugin rejects:

- unknown schema version, node kind, field, or profile;
- duplicate/invalid node IDs;
- unknown dependency, self-link, or cycle outside a declared loop;
- unbounded loop or missing progress key;
- missing/non-positive budget or documented agent-cap overflow;
- missing per-node runtime cap;
- leaf profile with nested-spawn authority;
- read-only reviewer configured as a writer;
- relative or malformed persistent workspace path;
- potentially concurrent write nodes targeting the same resolved `dir`
  workspace without an ordering dependency;
- condition or data reference to an undeclared/non-ancestor output, including a node output laundered through top-level `request`;
- synthesis missing an explicit declared-output reference from any unconditional direct parent, or dynamic stage-zero synthesis missing `${item}` for its concrete mapped value;
- return field undeclared, non-terminal, or unable to reach every workflow node;
- approval-bearing node without a named risk and approval scope;
- spec or field size above configured limits.

Validation is all-or-nothing: no root or child card exists after rejection.

## 9. Durable representation

### 9.1 Root card

The workflow ID is the root Kanban task ID. The root:

- has no assignee;
- starts `blocked` so it is never dispatched;
- stores the canonical immutable JSON spec in its body;
- records its spec SHA-256 in a `uc_created` event;
- reaches `done` only on semantic workflow success;
- remains visibly blocked for real unresolved blockers;
- reaches a plugin terminal `cancelled`, `no_progress`, or `safety_cap` state through an auditable root event and non-actionable descendants.

### 9.2 Physical node cards

Each card has a deterministic idempotency key:

```text
ultracode:<workflow_id>:<logical_node>:<iteration>:<input_digest>
```

The body contains the resolved packet, expected input digest, logical identity, completion contract, and required `ultracode_node` lifecycle call. Existing Kanban links bind every materialized node to its physical parent cards.

### 9.3 Node outputs

`ultracode_node(complete)` writes generated completion metadata:

```json
{
  "ultracode": {
    "workflow_id": "t_...",
    "logical_node": "inspect",
    "physical_node": "inspect.0",
    "iteration": 0,
    "input_digest": "sha256:...",
    "output_digest": "sha256:...",
    "verdict": "pass",
    "outputs": {},
    "candidate_revision": "..."
  }
}
```

The plugin computes canonical digests. Worker prose or self-supplied hashes are not accepted as runtime identity.

### 9.4 Workflow events

Machine state is reconstructed from root/node tasks, runs, and plugin-namespaced events:

```text
uc_created
uc_node_materialized / uc_node_skipped
uc_completion_adopted
uc_terminal_recovered
uc_dynamic_expanded / uc_dynamic_item_failed / uc_dynamic_done
uc_paused / uc_resumed
uc_stop_requested / uc_worker_birth / uc_stop_held / uc_stop_pending / uc_stopped / uc_restarted
uc_approved
uc_usage
uc_background_event
uc_cancel_requested / uc_cancel_held / uc_cancel_pending
uc_terminal
uc_reconcile_error
```

The plugin creates one namespaced `gpt56_ultracode_events` table through the
public board connection and `write_txn` surface. It never reads or writes stock
Hermes tables directly. Legacy `uc_*` task events remain readable through the
public `list_events` function. A small cross-process lock file serializes
reconcile/materialization; it stores no workflow data.

## 10. Reconciliation algorithm

Every reconcile runs under the per-workflow lock:

1. Read and hash the immutable root spec.
2. Read all plugin events and physical cards for the workflow.
3. Adopt and verify every completed managed node's current run metadata and input digest. A protocol-only terminal caused by absent structured metadata may be cleared by `uc_terminal_recovered` only when valid metadata later commits; semantic blockers remain terminal.
4. Derive logical node state and loop iteration state.
5. Apply Claude's active/total agent limits, the independent serialization
   bounds, and explicit per-node runtime. Workflow elapsed is advisory.
6. If paused, waiting approval, cancelling, or terminal, create nothing.
7. Mark condition-false nodes skipped.
8. Materialize every dependency-satisfied node up to `max_active`.
9. Use deterministic idempotency keys and re-read after creation to prevent duplicate cards.
10. Create fan-in cards with every physical parent link.
11. Close the root only when every required logical node is successful/skipped and deterministic acceptance is satisfied.

Reconcile is idempotent. Repeating it after a crash creates no duplicate card and reruns no completed node. Stock card archive and plugin failure evidence cannot share one transaction; an archived row missing that evidence is repaired idempotently on the next reconcile.

Triggers:

- workflow creation;
- managed task completion/block hooks;
- `post_tool_call` after an explicit core `kanban_complete`, covering late metadata visibility;
- every-turn pre-LLM recovery, enumerating persisted boards for Main even when its CLI board environment is set, while an explicit worker DB pin stays isolated;
- explicit `resume` or `reconcile`.

There is no polling daemon.

## 11. Stale-result isolation

A physical node's `input_digest` covers:

- root spec digest;
- logical node and iteration;
- resolved prompt/input bytes;
- each parent output digest;
- each parent candidate revision when declared.

`ultracode_node` rechecks that digest against current workflow state before terminalization. A late result from an old task/run/input is blocked and recorded as stale. It cannot reopen, repair, or complete the current logical node.

For Git/external candidates, project policy may require independently observed SHA/tree/artifact hashes. The generic runtime provides causal workflow freshness; it does not pretend an LLM-provided candidate label proves external state.

## 12. Pause, stop, resume, and restart

`pause` records `uc_paused` and places currently `ready` managed cards into a hold with stock public `block_task`. Cards already `running` are allowed to finish; their completion records output but materializes no successor. Stock Hermes exposes no public atomic ready-only claim/spawn fence, so a dispatcher claim racing this transition may briefly start before the next reconcile observes and holds it.

`resume` after pause releases only cards held by that exact pause event. Resume after a hard stop follows Claude's cache rule: materialization order defines agent start order, the completed prefix before the first incomplete card is reused, and that card plus every later card is archived and rematerialized through native dependencies. Worker- or human-blocked cards outside that stop are not silently unblocked.

`stop` is distinct from pause: queued cards use stock public `block_task`; a dispatcher claim racing that public transition is handled on the next reconcile. For a running card, stop proves a plugin-owned local worker was terminated, then uses public run-fenced `block_task` before recording a durable stopped hold. A `running` card with no registered PID is an unresolved claim→spawn barrier and remains `STOP_PENDING`; status/reconcile automatically retries that durable request after PID registration. Pending stops are keyed by logical-node scope, so an unrelated node's `uc_stopped` event cannot clear a workflow-wide or different-node stop. Before app-server launch, the exclusive per-run wrapper home atomically records the parent worker PID in a mode-0400 birth handoff marker. The plugin opens the private directories and marker with no-follow descriptors, verifies ownership/mode/link count, binds marker time and PID to durable claim/spawn events plus exact `psutil` create-time and task/run/claim identity, then persists `uc_worker_birth` for that run. Missing or conflicting birth evidence remains pending. Control freezes and terminates only exact birth-bound process handles, repeatedly adopts marker-authenticated descendants, and rechecks birth identity before every escalation; bare numeric PID or process-group signaling is never an ownership proof. `AccessDenied` or other same-user inventory uncertainty is not an empty tree and therefore cannot authorize terminal status. Only a complete inventory with every captured identity extinct and the private per-run home removed permits the run-fenced hold and `STOPPED`. PID reuse, marker mismatch, a surviving/detached descendant, cleanup failure, or hold uncertainty remains pending. `restart` accepts a physical `task_id`, retries PID handoff durably when needed, and hold→unblocks only that selected attempt to create a fresh task run.

## 13. Approval

A node with `approval != none` is not materialized until `approve` records the exact workflow, node, risk, scope, and spec digest. Approval becomes stale if those bound values change; because the spec is immutable, a changed scope requires a new workflow.

The plugin also uses `pre_tool_call` to fail closed if an unapproved managed node somehow reaches a side-effecting tool.

## 14. Cancellation

Cancellation is bounded, result-preserving, and idempotent:

1. Record `uc_cancel_requested` under the workflow lock.
2. Leave every `done` card and its output/artifact digests unchanged.
3. Record the cancellation request so reconciliation creates no successor.
4. Prove running workers terminated, run-fence every unfinished card into a hold, then archive only unfinished descendants.
5. Preserve a completion that wins the termination/hold race.
6. Remain `CANCEL_PENDING` when termination cannot be proven; emit terminal `CANCELLED` only when no actionable descendant remains.
7. Archive the non-dispatched control root and record `uc_terminal: CANCELLED`.
8. Repeated cancellation returns the same terminal state without changing completed results.

If native termination fails, the controller records `uc_cancel_pending` and does not append terminal cancellation. It never reports successful cancellation from a status write alone.

## 15. Managed leaf guard

For a managed node, `pre_tool_call` blocks direct:

- `kanban_complete` / `kanban_block` — use `ultracode_node`;
- `kanban_create` / `kanban_link` — graph ownership stays with Main/plugin;
- `delegate_task` and cron creation — leaves never spawn;
- unapproved high-risk side effects.

Read, implementation, and verification tools remain profile/toolset constrained. The guard applies only when the current task is positively identified as a managed workflow card.

## 16. Profile/process placement

- Default/Main plugin instance registers the workflow tool and slash command.
- Gateway/dispatcher instance observes claim events.
- Luna/Terra/Sol profile instances register the node tool and completion/block guards.
- `kanban_task_completed` runs in the worker process; each worker profile therefore receives the same plugin by symlink/config activation.
- Hook exceptions cannot corrupt Kanban transitions. Missed hook work is recovered by idempotent reconciliation.
- The worker wrapper rejects caller attempts to override `model` or `model_reasoning_effort`; fixed profile pins are the only effective route values.
- Each task/run gets a newly created `CODEX_HOME` under shared external state at `~/.hermes/runtime/gpt56-ultracode/runs` (`HERMES_GPT56_RUN_ROOT` overrides it). Main and isolated profiles resolve the same root. Before app-server launch the wrapper atomically writes its parent worker PID as an owned mode-0400 birth handoff marker. Config is copied, `AGENTS.md` points to the immutable template, and authentication is copied as a mode-0600 regular file—never symlinked to standalone `~/.codex/auth.json`. A valid bridge or exact final app-server JSON envelope is durably accepted first; the fenced worker bridge then records the latest Codex rollout token-count telemetry. Telemetry failure cannot reverse completion, and the wrapper removes the run home when app-server exits, including handled termination.

## 17. Status model

Workflow status is one of:

```text
RUNNING
PAUSED
STOP_PENDING
STOPPED
WAITING_APPROVAL
BLOCKED
DONE
NO_PROGRESS
SAFETY_CAP
CANCEL_PENDING
CANCELLED
```

`status` returns:

- root/spec identity;
- logical and physical node states;
- profile routes and current run IDs;
- elapsed/node/active/loop/dynamic budgets and progress;
- per-leaf declared context/tool/token guidance plus separately reported observed and estimated token usage and graph/runtime projections; this opt-in Ultracode surface hides the redundant large-workflow warning, and accounting never blocks or reverses completion;
- preserved completed results and output digests;
- terminal reason; the authenticated events endpoint returns the append-only journal used by Desktop;
- orphan/actionable counts.

It distinguishes policy configuration, materialized cards, active workers, and semantic acceptance. `status` is read-only: if reconstruction finds missed work, it reports `reconcile_needed`; only `resume`, `reconcile`, hooks, or the every-turn pre-LLM recovery sweep create cards.

## 18. Failure and recovery

| Failure | Recovery |
|---|---|
| validation error | fail before mutation |
| duplicate reconcile | deterministic key + lock + re-read |
| worker crash/timeout | native Kanban retry within node budget |
| hook missed | next pre-LLM sweep or explicit reconcile reconstructs state |
| root completion committed without an effective terminal event, including after recovery of an older terminal | watcher reports nonterminal `reconcile_needed`; watcher or the every-turn pre-LLM sweep across all discovered boards restores the durable terminal only after recomputing every logical-node acceptance condition, never from the user-controlled root summary |
| structured completion metadata arrives after protocol block | post-commit reconcile adopts it and clears only that recoverable terminal |
| worker blocks | workflow BLOCKED; no blind auto-unblock |
| stale late completion | reject by run/input digest |
| loop unchanged | `NO_PROGRESS` |
| documented agent cap | `SAFETY_CAP`, never PASS |
| cancellation uncertainty | `CANCEL_PENDING`, never claim zero orphans |
| plugin disabled | existing cards remain durable; no new successors until re-enabled/reconciled; skill reports policy-only mode |

## 19. Tests and acceptance

### 19.1 Isolated deterministic tests

Use a temporary `HERMES_HOME` and Kanban DB. No network or model calls.

1. valid task graph compiles; malformed/cyclic/unbounded graph mutates nothing;
2. independent nodes materialize in parallel up to `max_active`;
3. pipeline and all-parent fan-in are enforced by native links; synthesis cannot omit a direct parent's declared evidence;
4. condition false skips; true materializes once;
5. loop executes check→fix→check and ends on PASS;
6. unchanged artifact bytes with a changed worker revision, or substitution of a different path, end `NO_PROGRESS`, while changed designated bytes at the same path with the same revision authorize recheck;
7. loop/physical-node caps end `SAFETY_CAP`; elapsed overshoot remains advisory state;
8. stale task/run/input completion is blocked;
9. pause differs from hard stop; reload preserves `STOPPED`; hard-stop resume reuses only the contiguous completed prefix, and selected-agent restart gives that agent a fresh run;
10. high-risk node waits for exact approval;
11. bounded map/pipeline expansion streams each item without a global stage barrier, enforces failure policy, requires synthesis templates to consume each item/direct parent/previous physical stage, resolves loop `${previous}` from check↔fix outputs, treats argument/item/previous/output-derived reference text as opaque, blocks a consumer of skipped/missing producer output while preserving explicit JSON null, and uses one identifier grammar for admission and resolution;
12. arbitrary JSON saved arguments bind before immutable plan approval; project definitions precede personal definitions on name conflict;
13. tool allowlists and credential redaction fail closed; completion outputs retain the 64 KiB/depth-20/item-count caps before and after redaction, verdict and summary are raw-bounded then redacted before digesting or persistence, and summary plus metadata, raw/semantic digest envelopes, and persisted metadata are each capped at 64 KiB; block reasons are raw-bounded, redacted, re-bounded, and persisted only in normalized form; dynamic aggregate output is capped at 256 KiB before persistence; token/context/elapsed overshoot remains visible telemetry and cannot stop tools or accepted completion;
14. two concurrent reconciles create one physical card;
15. ready hold uses stock public `block_task`; a dispatcher claim racing that transition is observed and handled on the next reconcile. Stop/cancel then requires a durable birth-bound worker identity and complete descendant/marker inventory; PID reuse, wrong claim, or `AccessDenied` stays pending, while a proven live tree terminates, preserves completed output digest, and leaves zero actionable children;
16. managed leaf cannot spawn or bypass structured completion;
17. restart/continued-session reconstruction through the production-shaped pre-LLM hook discovers custom boards, isolates malformed workflows and broken boards so later candidates still reconcile, produces the same status with no duplicate side effect, and rejects a forged root completion summary as semantic `DONE` evidence;
18. static and dynamic terminal returns persist exactly the declared value and preserve non-pass dynamic verdicts; the one bounded background notification carries a selective fetch reference and blocks foreground/manual wait-poll-log supervision.

### 19.2 Real Hermes canary

On a dedicated temporary board/workspace:

```text
Luna read nodes (parallel)
→ Terra synthesis/write fixture
→ Sol reviewer check
→ bounded Terra repair only if the fixture intentionally fails
→ Sol recheck
→ one declared terminal return to Main
```

The canary must prove:

- actual dispatched profile/model/effort route from every native vendor Codex app-server descendant; a shell wrapper or Node launcher is never accepted as route evidence;
- dependency, parallel fan-in, dynamic fan-out, and item-streaming pipeline ordering;
- structured metadata, immutable plan approval, and digest binding;
- pause/resume on the same cards;
- hard stop of a live worker and its captured app-server descendants, fresh-process `STOPPED`, and restart of only the interrupted leaf;
- one bounded repair and deterministic termination;
- scoped approval plus cancellation that preserves a completed result and kills the in-flight worker;
- app-server leaves read and terminalize through native tools when exposed or the fenced worker CLI bridge when they are not;
- final zero actionable managed cards and zero owned worker processes without test cleanup signals;
- one notification-owned watcher, zero Main wait/poll/log calls, and one declared return value;
- per-run regular auth copies and mode-0400 worker-parent birth handoff markers are isolated and removed, each marker PID matches the registered worker, while standalone Codex config/instructions/auth hashes remain unchanged;
- exact candidate file hashes and unchanged Hermes-core HEAD/status.

### 19.3 Regression and boundary proof

- existing `gpt56-ultracode/tests/test_contract.py` remains green;
- plugin tests are green with one canonical command;
- exact candidate SHA-256 hashes are captured before and after the live canary;
- before/after Hermes repo HEAD and `git status --porcelain=v1` are byte-identical; pre-existing worktree state is preserved;
- the verification artifact is written only after workers are quiescent and the temporary board is removed.

## 20. Configuration ceilings

The only plugin hard ceilings are 1,000 worst-case agents (including every declared retry) and 16 active leaves, configurable downward through `HERMES_ULTRACODE_MAX_PHYSICAL_NODES` and `HERMES_ULTRACODE_MAX_ACTIVE`. The spec still supplies positive per-node runtime/retry/loop controls and task-proportional token/context/elapsed guidance. Those guidance values have no ambient plugin maximum and never imply acceptance failure. `HERMES_GPT56_RUN_ROOT` changes only the shared private runtime-state location.

## 21. Delivery boundary

Implementation may modify only:

- the new user plugin directory;
- the existing `gpt56-ultracode` skill and its tests/references;
- plugin activation/symlinks for default and the four named profiles;
- local backup/test artifacts.

The runtime is plugin-only and activates against stock Hermes public plugin,
hook, Profile, and Kanban surfaces. It neither patches nor requires a companion
Hermes core build.

Runtime claims remain layered:

1. skill without an active plugin: policy-level approximation only;
2. active plugin with passing E2E evidence: Hermes-native near-equivalence;
3. Claude JavaScript runtime compatibility: not implemented and never implied.
