# Hermes-Native Ultracode Runtime — Design

**Date:** 2026-07-31
**Status:** Implemented and verified; private beta 2026-08-01
**Target:** `gpt56-ultracode` / `/ultracode`
**Boundary:** user plugin + skill only; no changes under `~/.hermes/hermes-agent`

## 1. Decision

Implement a finite declarative workflow runtime as a user plugin over existing Hermes Profiles and Kanban.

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

1. Generate the smallest sufficient topology for each durable request.
2. Route physical nodes to the configured `codexluna`, `codexterra`, `codexsolwriter`, and `codexsolreviewer` profiles.
3. Enforce dependencies and fan-in with existing Kanban task links.
4. Persist the immutable workflow spec, node attempts, structured outputs, artifacts, and control events.
5. Support `status`, `pause`, `resume`, `approve`, `cancel`, and idempotent `reconcile`.
6. Enforce task-proportional finite budgets, bounded check→fix loops, no-progress termination, and stale-result isolation.
7. Survive Main/gateway/worker restart without rerunning completed nodes or duplicating materialized nodes.
8. Leave zero actionable child cards and zero owned live workers after terminal success or verified cancellation.
9. Keep external writes, destructive actions, deploys, money, secrets, and LIVE actions behind existing human approval boundaries.

## 3. Non-goals

- Claude JavaScript Workflow syntax or binary compatibility.
- Arbitrary JavaScript, Python expressions, `eval`, or shell execution by the controller.
- A new scheduler, queue, daemon, dashboard, or workflow database.
- Cross-workflow result caching.
- Mid-run mutation of an approved workflow graph. A changed graph starts a new workflow.
- Forcing durable Kanban execution for small direct tasks.
- Universal Git/worktree/full-suite/release policy; those remain conditional node policy.
- Replacing project tests or deterministic acceptance with LLM verdicts.

## 4. Existing Hermes primitives reused

| Requirement | Native primitive |
|---|---|
| durable queue and retries | Kanban `tasks` / dispatcher |
| profile model and effort | task `assignee` profile |
| DAG and fan-in | `task_links` |
| attempt history | `task_runs` |
| structured handoff | completion `metadata` |
| audit and replay | `task_events` |
| artifacts | task attachments / completion artifacts |
| time bound | `max_runtime_seconds` |
| retry breaker | `max_retries` and failure counter |
| worker termination | `kanban_db.reclaim_task` |
| human approval | plugin `pre_tool_call` approval directive |
| policy veto | plugin `pre_tool_call` block directive |
| lifecycle observation | `kanban_task_claimed/completed/blocked` hooks |
| custom agent surface | plugin `register_tool` / `register_command` |

The existing `workflow_template_id` and `current_step_key` columns are forward-compatible placeholders that the dispatcher does not use. The plugin does not modify or depend on their dormant semantics.

## 5. Components

### 5.1 Slim Main skill

The skill owns:

- when to stay direct, use ephemeral delegation, or compile a durable workflow;
- inspection → brainstorm/debug/discover → PLAN ordering;
- capability-based profile selection;
- task-proportional budget selection;
- approval and completion truth.

It does not implement state transitions in prose. Git/worktree closure and long examples move to conditional references. Target main-body size: approximately 8–9 KB.

### 5.2 User plugin

Minimum files:

```text
~/.hermes/plugins/gpt56-ultracode-runtime/
├── plugin.yaml
├── __init__.py          # registration only
├── runtime.py           # schema, compiler, reconciler, controls
└── tests/test_runtime.py
```

No third-party dependency is added; use Python stdlib and installed Hermes APIs.

### 5.3 Tool surface

Main/default profile gets one tool:

```text
ultracode_workflow(action, workflow_id?, spec?)
action = create | status | pause | resume | approve | cancel | reconcile
```

Managed worker profiles get one tool:

```text
ultracode_node(action, verdict?, summary?, outputs?, artifacts?, reason?)
action = complete | block
```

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

```json
{
  "schema": "hermes.ultracode/v1",
  "name": "short workflow name",
  "request": "self-contained goal",
  "budget": {
    "max_physical_nodes": 12,
    "max_active": 3,
    "max_elapsed_seconds": 3600
  },
  "nodes": []
}
```

Every workflow must provide explicit finite budgets. Plugin configuration supplies only absolute runaway ceilings; it does not silently enlarge a requested budget.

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

Independent runnable nodes are parallel. A task with several `needs` entries is a fan-in/reducer. No separate `parallel` or `pipeline` runtime object is needed; the graph already expresses both.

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
  "until": {"field": "verdict", "equals": "pass"},
  "check": {
    "profile": "codexsolreviewer",
    "mode": "review",
    "prompt": "Review the current candidate.",
    "max_runtime_seconds": 900,
    "outputs": ["verdict", "candidate_revision", "findings"]
  },
  "fix": {
    "profile": "codexterra",
    "mode": "write",
    "prompt": "Repair only verified current findings.",
    "max_runtime_seconds": 1200,
    "outputs": ["candidate_revision", "changed"]
  }
}
```

The logical loop materializes physical cards such as `quality.check.0`, `quality.fix.0`, and `quality.check.1`. It terminates on:

- `until` satisfied;
- repeated identical `progress_key` after a fix → `NO_PROGRESS`;
- `max_iterations` exhausted → `SAFETY_CAP`;
- worker block or total budget exhaustion.

A failed correctness gate never becomes PASS because a budget ended.
`progress_key` names a declared output value, but the controller compares its
own canonical digest of that value plus declared artifact bytes. A worker's
self-supplied hash string is not treated as independent proof of progress.

### 7.5 Data references

Prompts and declared inputs may reference only:

```text
${request}
${nodes.<node_id>.outputs.<declared_key>}
```

Resolution is pure string/data substitution over validated structured outputs. Missing, skipped, undeclared, cyclic, or oversized references fail closed before card creation.

## 8. Validation

Before any card is created, the plugin rejects:

- unknown schema version, node kind, field, or profile;
- duplicate/invalid node IDs;
- unknown dependency, self-link, or cycle outside a declared loop;
- unbounded loop or missing progress key;
- missing/zero/over-ceiling budget;
- missing per-node runtime cap;
- leaf profile with nested-spawn authority;
- read-only reviewer configured as a writer;
- relative or malformed persistent workspace path;
- potentially concurrent write nodes targeting the same resolved `dir`
  workspace without an ordering dependency;
- condition or data reference to an undeclared output;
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
uc_node_materialized
uc_node_skipped
uc_paused / uc_resumed
uc_approval_granted
uc_cancel_requested
uc_terminal
uc_reconcile_error
```

No new table or database is created. A small cross-process lock file serializes reconcile/materialization; it stores no workflow data.

Hermes exposes public task/run/reclaim functions but no public arbitrary-event
append function. The plugin therefore contains one narrow Kanban adapter that
uses the existing `write_txn` and `task_events` schema. It checks the required
columns at startup and fails closed on schema drift; the coupling is not spread
through the reconciler.

## 10. Reconciliation algorithm

Every reconcile runs under the per-workflow lock:

1. Read and hash the immutable root spec.
2. Read all plugin events and physical cards for the workflow.
3. Verify every completed managed node's current run metadata and input digest.
4. Derive logical node state and loop iteration state.
5. Apply elapsed/node/active budgets. A new card's runtime is clamped to the
   smaller of its declared cap and the workflow's remaining elapsed budget.
6. If paused, waiting approval, cancelling, or terminal, create nothing.
7. Mark condition-false nodes skipped.
8. Materialize every dependency-satisfied node up to `max_active`.
9. Use deterministic idempotency keys and re-read after creation to prevent duplicate cards.
10. Create fan-in cards with every physical parent link.
11. Close the root only when every required logical node is successful/skipped and deterministic acceptance is satisfied.

Reconcile is idempotent. Repeating it after a crash creates no duplicate card and reruns no completed node.

Triggers:

- workflow creation;
- managed task completion/block hooks;
- session start recovery;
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

## 12. Pause and resume

`pause` atomically records `uc_paused` and places currently `ready` managed cards into a plugin pause hold. Cards already `running` are allowed to finish; their completion hook records output but materializes no successor.

`resume` releases only cards held by that exact pause event, preserves attempts and budgets, then reconciles the same immutable graph. Worker-blocked or human-blocked cards are not silently unblocked.

## 13. Approval

A node with `approval != none` is not materialized until `approve` records the exact workflow, node, risk, scope, and spec digest. Approval becomes stale if those bound values change; because the spec is immutable, a changed scope requires a new workflow.

The plugin also uses `pre_tool_call` to fail closed if an unapproved managed node somehow reaches a side-effecting tool.

## 14. Cancellation

Cancellation is bounded and honest:

1. Record `uc_cancel_requested` under the workflow lock.
2. Remove assignees from managed cards to fence redispatch.
3. Mark non-running descendants `cancelled` with events.
4. Terminate each current run through existing `kanban_db.reclaim_task`.
5. CAS reclaimed cards from `ready` to `cancelled` while still unassigned.
6. Verify `current_run_id` is null and no managed card is `ready` or `running`.
7. Record `uc_terminal: cancelled` only after zero owned live workers is proven.

If termination is uncertain or a worker survives, state remains `cancel_pending`/BLOCKED. The plugin never reports successful cancellation from a status write alone.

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

## 17. Status model

Workflow status is one of:

```text
RUNNING
PAUSED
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
- elapsed/node/active/loop budgets;
- declared output keys and artifact references;
- blockers/approval needs;
- terminal reason;
- orphan/actionable counts.

It distinguishes policy configuration, materialized cards, active workers, and semantic acceptance. `status` is read-only: if reconstruction finds missed work, it reports `reconcile_needed`; only `resume`, `reconcile`, hooks, or Main session-start recovery create cards.

## 18. Failure and recovery

| Failure | Recovery |
|---|---|
| validation error | fail before mutation |
| duplicate reconcile | deterministic key + lock + re-read |
| worker crash/timeout | native Kanban retry within node budget |
| hook missed | next status/session-start/reconcile reconstructs state |
| worker blocks | workflow BLOCKED; no blind auto-unblock |
| stale late completion | reject by run/input digest |
| loop unchanged | `NO_PROGRESS` |
| node/workflow budget | `SAFETY_CAP`, never PASS |
| cancellation uncertainty | `CANCEL_PENDING`, never claim zero orphans |
| plugin disabled | existing cards remain durable; no new successors until re-enabled/reconciled; skill reports policy-only mode |

## 19. Tests and acceptance

### 19.1 Isolated deterministic tests

Use a temporary `HERMES_HOME` and Kanban DB. No network or model calls.

1. valid task graph compiles; malformed/cyclic/unbounded graph mutates nothing;
2. independent nodes materialize in parallel up to `max_active`;
3. pipeline and all-parent fan-in are enforced by native links;
4. condition false skips; true materializes once;
5. loop executes check→fix→check and ends on PASS;
6. unchanged progress ends `NO_PROGRESS`;
7. iteration/node/time caps end `SAFETY_CAP`;
8. stale task/run/input completion is blocked;
9. pause creates no successor; resume preserves completed nodes and attempts;
10. high-risk node waits for exact approval;
11. two concurrent reconciles create one physical card;
12. cancel reclaims a fake/live bounded worker, fences redispatch, and proves zero actionable children;
13. managed leaf cannot spawn or bypass structured completion;
14. restart reconstruction produces the same status and no duplicate side effect.

### 19.2 Real Hermes canary

On a dedicated temporary board/workspace:

```text
Luna read nodes (parallel)
→ Terra synthesis/write fixture
→ Sol reviewer check
→ bounded Terra repair only if the fixture intentionally fails
→ Sol recheck
→ Main status/fan-in
```

The canary must prove:

- actual dispatched profile/model/effort route from runtime evidence;
- dependency and fan-in ordering;
- structured metadata and digest binding;
- pause/resume on the same workflow;
- one bounded repair and finite termination;
- final zero `ready`/`running` managed cards and zero owned worker processes.

A separate cancellation canary uses a harmless sleeper and verifies native reclaim/cleanup. No project repo, external service, deploy, broker, or live action is touched.

### 19.3 Regression and boundary proof

- existing `gpt56-ultracode/tests/test_contract.py` remains green;
- plugin tests are green with one canonical command;
- current Hermes repo HEAD remains `b4f8c491d3452926deb7628edbdb6fe2a85ff576`;
- pre-existing untracked `tests/tools/test_delegate_dynamic_routing.py` remains untouched;
- before/after `git status --short` under `~/.hermes/hermes-agent` is identical;
- rollback restores the 2026-07-31 backup and removes only new plugin/profile links.

## 20. Configuration ceilings

The spec always supplies task-proportional budgets. Plugin configuration contains conservative absolute safety ceilings only:

```yaml
max_physical_nodes: 32
max_active: 8
max_loop_iterations: 3
max_node_runtime_seconds: 3600
max_workflow_elapsed_seconds: 7200
```

These ceilings stop runaway execution; reaching one is not acceptance. Main normally chooses smaller values. Increasing a ceiling requires explicit operator configuration, not model self-escalation.

## 21. Delivery boundary

Implementation may modify only:

- the new user plugin directory;
- the existing `gpt56-ultracode` skill and its tests/references;
- plugin activation/symlinks for default and the four named profiles;
- local backup/test artifacts.

Any discovered requirement for a Hermes core modification stops implementation and is reported as a blocker for separate approval.

Runtime claims remain layered:

1. skill without an active plugin: policy-level approximation only;
2. active plugin with passing E2E evidence: Hermes-native near-equivalence;
3. Claude JavaScript runtime compatibility: not implemented and never implied.
