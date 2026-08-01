---
name: gpt56-ultracode
description: Use when gpt56-ultracode is invoked or durable profile-bound execution materially helps.
version: 0.1.0-beta.1
author: Chan Park
license: MIT
metadata:
  hermes:
    tags: [ultracode, kanban, multi-agent, workflow]
---

# GPT-5.6 Ultracode Dynamic Workflow

## Identity and boundary

This is a **repo-agnostic behavioral emulation of Claude Code Ultracode** built on Hermes primitives.

Keep three layers distinct:

1. Skill without an active plugin: **policy-level behavioral approximation, not runtime parity**.
2. Skill with the active plugin: a finite **Hermes-native workflow executor** over existing Kanban tasks, links, runs, and events.
3. Claude JavaScript Workflow syntax, binary, or API compatibility: not implemented.

`agent()`, `parallel()`, `pipeline()`, and `loop()` are **planning notation, not executable functions**. Main either acts directly, uses `delegate_task`, or compiles a validated JSON graph through `ultracode_workflow`. The plugin—not prose—then enforces dependencies, fan-in, bounded loops, stale guards, and terminal state.

Main is the only top-level orchestrator. Leaves never spawn. Project policy comes from the assigned context and applicable leaf skills, not this global skill.

## Start order

Scale the plan to the request; a small request needs only a micro-plan.

1. **PLAN SKELETON** — objective, completion evidence, constraints, assumptions, approvals, likely route.
2. **BRAINSTORM / DISCOVER** — inspect enough current state to choose safely. Use brainstorming for new or ambiguous behavior and systematic debugging for deterministic failures.
3. **EXECUTION PLAN** — freeze phases, dependencies, generated roles, profile routes, outputs, checks, finite budgets, approvals, and stop conditions.
4. **EXECUTE** — materialize only the next useful direct, ephemeral, or durable path.
5. **VERIFY** — run the smallest authoritative checks against the current artifact.
6. **SYNTHESIZE** — return one conclusion with evidence, residual risk, and genuine blockers.

Apply the matching Superpowers skill, Karpathy Guidelines, and Ponytail full. Implementation uses test-driven-development; completion uses verification-before-completion.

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

Kanban is optional. Never turn a small request into a board merely because the runtime exists.

## Dynamic topology

Generate the smallest sufficient graph from actual dependencies:

- `agent()` — one bounded packet;
- `parallel()` — independent packets without shared mutation;
- `pipeline()` — a child consumes declared parent outputs;
- `loop()` — check → repair → recheck until pass, verified no-progress, blocker, or safety cap;
- `synthesize()` — Main produces the only user-facing conclusion.

Common shapes:

```text
small fix: PLAN -> direct -> check
independent inspection: PLAN -> parallel readers -> fan-in synthesis
implementation: PLAN -> writer -> deterministic check -> risk-based review
failure repair: reproduce -> root fix -> check -> bounded recheck only while evidence improves
```

Do not add standing roles or profiles for labels such as researcher or tester. Generate the role inside each packet and reuse existing capability profiles.

## Compile a durable workflow

Before `create`, inspect the current state and make the request self-contained. Every graph must have explicit finite budgets and every physical node must have a runtime cap.

Minimum shape:

```json
{
  "schema": "hermes.ultracode/v1",
  "name": "short workflow name",
  "request": "self-contained requested outcome",
  "budget": {
    "max_physical_nodes": 8,
    "max_active": 2,
    "max_elapsed_seconds": 1800
  },
  "nodes": [
    {
      "id": "inspect",
      "kind": "task",
      "needs": [],
      "profile": "codexluna",
      "mode": "read",
      "prompt": "Inspect ${request} and return declared evidence.",
      "workspace": {"kind": "scratch"},
      "max_runtime_seconds": 300,
      "max_retries": 1,
      "outputs": ["findings", "candidate_revision"],
      "approval": "none"
    }
  ]
}
```

Use `needs` for pipelines and all-parent fan-in. Independent runnable nodes become parallel automatically. Conditions support only `equals`, `in`, and `exists`. Data references are limited to `${request}` and declared `${nodes.<id>.outputs.<key>}` values. Use `kind: "loop"` only for a bounded check/fix cycle with `max_iterations`, `progress_key`, `until`, `check`, and `fix`.

Call:

```text
ultracode_workflow(action="create", spec=<validated JSON>)
```

The returned root task ID is the `workflow_id`. Do not separately create/link managed Kanban cards; the executor owns lowering and idempotency.

Controller actions:

```text
ultracode_workflow(action="status", workflow_id=...)
ultracode_workflow(action="reconcile", workflow_id=...)
ultracode_workflow(action="pause", workflow_id=...)
ultracode_workflow(action="resume", workflow_id=...)
ultracode_workflow(action="approve", workflow_id=..., node_id=..., approval_scope=...)
ultracode_workflow(action="cancel", workflow_id=..., reason=...)
```

`status` is read-only. `reconcile` is the explicit recovery trigger. `pause` holds ready cards while running cards may finish; `resume` releases only plugin-held cards in the same workflow. `approve` must bind the exact node and declared scope. `cancel` is complete only after actionable managed cards and owned live workers are zero.

At session start, reconcile unfinished workflows that the user explicitly resumes; do not silently revive unrelated or terminal work.

## Managed leaf contract

Each physical card already contains its workflow identity, resolved prompt, declared outputs, input digest, runtime limit, and profile route. A leaf performs only that packet and never creates siblings or delegates.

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

**Codex app-server compatibility:** its Hermes MCP bridge exposes core Kanban tools but not arbitrary plugin tools. When `ultracode_node` is absent, follow the task packet and call `kanban_complete(summary=..., metadata={"ultracode_submission": {"verdict": ..., "outputs": {...}, "artifacts": [...]}})` or `kanban_block(reason=..., kind=...)`. The plugin `pre_tool_call` bridge performs the runtime-owned transition and suppresses the duplicate core mutation. Never call bare `kanban_complete` without `metadata.ultracode_submission`, and never call `kanban_create`, `kanban_link`, `delegate_task`, or recursive scheduling.

## Profile routes

| Profile | Runtime route | Use |
|---|---|---|
| visible Main | Sol `max` | topology, approvals, fan-in, final synthesis |
| `codexluna` | Luna `max` | clear low-cost reading or mechanical work |
| `codexterra` | Terra `xhigh` | implementation, integration, balanced verification |
| `codexsolwriter` | Sol `max` | hard design/debugging/mutation when justified |
| `codexsolreviewer` | Sol `max`, read-only | independent hostile review |

Profile names and effective model/effort routes are installation concerns. The plugin validates profile existence, not model identity; verify each worker's live runtime argv when exact routing matters.

Route by the hardest reasoning in the packet, not prestige. A failed packet first triggers diagnosis of context, scope, permissions, environment, provider, and timeout—not automatic model escalation.

Every generated packet still follows:

```text
ROLE, MISSION, INPUT, OUTPUT, METHOD, CHECK, BOUNDS, EXIT
```

Leaves receive the applicable Superpowers phase skill, Karpathy Guidelines, and Ponytail full. They may make a packet-local micro-plan but may not redesign the global graph.

## Finite convergence and safety

Declare useful phases, active width, physical-node ceiling, loop iterations, elapsed time, and per-node runtime before execution. Ceilings are not targets and never turn a failed correctness gate into PASS.

Stop on the first terminal truth:

- requested outcome plus authoritative checks pass;
- two successive rounds show verified no-progress;
- an actual dependency, input, capability, approval, provider, or safety cap blocks progress;
- cancellation completes or the user changes the task.

A persistent `/goal` is allowed only when the accepted task genuinely must continue across turns; it is not the default and the alias does not authorize it.

External writes, destructive actions, deploys, money, secrets, and LIVE operations still require their existing approval boundaries. Runtime approval is an additional dispatch fence, not replacement authorization.

Bind every result to its workflow, run, input digest, candidate revision, and declared artifact evidence. A stale result cannot reopen current work unless its concrete finding is reproduced against the current artifact. Worker prose and self-supplied hash strings are not independent proof.

## Completion truth

Runtime states are `RUNNING`, `PAUSED`, `WAITING_APPROVAL`, `BLOCKED`, `DONE`, `NO_PROGRESS`, `SAFETY_CAP`, `CANCEL_PENDING`, or `CANCELLED`.

Main reports:

- `DONE` only when semantic acceptance and required evidence are complete;
- `PARTIAL` for a useful bounded result with optional work deferred;
- `BLOCKED` for missing required evidence, authority, capability, or progress;
- `STALE` for superseded evidence not reproduced on the current artifact.

Distinguish policy configuration, materialized tasks, active workers, test evidence, and semantic acceptance. If `ultracode_workflow` is unavailable, say the plugin is inactive and use only the policy-level fallback; never imply executor enforcement.

Detailed IR, lifecycle, recovery, and acceptance rules: `references/hermes-native-ultracode-runtime-design.md`. Product comparison and parity boundary: `references/claude-code-ultracode-runtime.md`.
