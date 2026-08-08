---
name: gpt56-ultracode
description: Use when a direct human invokes gpt56-ultracode, /ultracode, or /gpt56-dynamyicworkflow.
---

# GPT-5.6 Ultracode

## Contract

The plugin runtime owns execution. Main compiles the next useful dynamic workflow, starts it, returns control to the user, and consumes one terminal result. Main is not the scheduler.

Enter Ultracode only from a direct human request, never from a hook, cron, worker, or subagent message.

Use the existing Hermes-native primitives only:

- `task`: one bounded leaf
- `map`: runtime fan-out over discovered items
- `pipeline`: ordered stages per item
- `loop`: bounded check → fix → recheck
- `needs` / `when`: dependency and branch control
- `${nodes.<id>.outputs.<field>}`: explicit durable dataflow
- workflow `return`: the single value returned to Main

Do not build a second scheduler, Python runner, tmux controller, raw-Kanban fallback, or nested agent tree.

## When to use

Use Ultracode when the task benefits from at least one of:

- independent parallel work,
- runtime-discovered fan-out,
- a bounded repair loop,
- separate implementation and hostile review,
- durable pause/resume/restart/background execution.

Use direct tools for one local edit, one command, or one read-only lookup. Do not create a workflow merely to demonstrate orchestration.

## Main loop

1. Inspect the goal, repository state, approval boundary, and required evidence.
2. Compile only the next useful workflow. Do not pre-plan speculative later waves.
3. Call `ultracode_workflow(action="preview", ...)` and review the exact immutable graph and budget.
4. Start with the returned approval token.
5. Launch exactly the returned `background_handoff.argv` once through `terminal` with `background=true` and `notify_on_complete=true`.
6. Return to the user immediately with running scope and workflow ID.
7. On the one completion notification, consume its compact result. When it contains `result_ref`, call `status` exactly once and read the referenced durable `terminal_result.return_value`; also call once for attention or genuinely missing detail.
8. Finish, or compile a fresh workflow from the new evidence.

Do not call `process.wait`, `process.poll`, or `process.log` for an Ultracode watcher. The plugin blocks foreground watchers and manual waiting. Do not read worker logs to supervise progress.

Saved workflows use `saved_scope="project"` or `"personal"`; project definitions win on a name conflict. `arguments` may be any JSON value and binds before preview approval.

## Workflow shape

Set `max_active` to the widest ready sibling wave required by the current graph, capped at 16. Never allocate a fixed worker pool.

Every non-trivial workflow has exactly one terminal `return`:

```json
"return": {"node": "final", "field": "result"}
```

The return node must be terminal and depend transitively on every required node. It may be any task that declares the field. A synthesis agent is required only when semantic aggregation is actually needed; a single final verifier or reviewer may return its result directly.

A `synthesize` task must explicitly reference at least one declared output from each direct parent. Dependency links order execution; they do not implicitly copy evidence into prompts.

```text
${nodes.review_a.outputs.verdict}
${nodes.review_b.outputs.findings}
```

Intermediate results stay in durable node outputs. Do not paste status payloads, logs, or all parent results into Main context.

### Dynamic choices

- Use `map` when an earlier node discovers a runtime-sized list.
- Use `pipeline` when every discovered item needs the same ordered stages.
- Use `loop` for bounded check → fix → recheck. Set `max_iterations`, a stable `progress_key`, and `progress_artifacts` for write loops.
- Use parallel sibling tasks only when they are independent.
- Serialize conflicting writes. Concurrent writers require isolated worktrees.
- If evidence changes the topology after a workflow returns, compile a new workflow rather than mutating work manually.

## Role routing

| Need | Profile | Mode |
|---|---|---|
| mechanical inspection or cheap review | `codexluna` | `read`, `review`, `synthesize` |
| implementation, integration, verification | `codexterra` | `read`, `write`, `synthesize` |
| difficult root-cause write or final semantic synthesis | `codexsolwriter` | `write`, `synthesize` |
| independent hostile review | `codexsolreviewer` | `review` |

Use the cheapest capable profile. Model labels are routing hints, not evidence; preserve observed model/effort in worker results where acceptance requires it.

Leaves never spawn leaves. `delegate_task`, `kanban_create`, and `cronjob` are forbidden inside managed nodes.

## Write ownership

Main never edits a worker worktree. Main also does not cherry-pick worker commits, resolve conflicts, run implementation commands, or substitute for a failed integrator.

For code changes:

1. writers own isolated worktrees and produce local commits,
2. one explicit Terra/Sol writer integrates the selected commits into one candidate,
3. focused gates run against that immutable candidate,
4. independent reviews inspect the same exact candidate,
5. accepted findings create one bounded repair loop or one new repair workflow,
6. the final gate returns the user-facing result.

A changed candidate invalidates exact-revision review evidence. Reuse prior evidence only when its complete semantic fingerprint is unchanged.

## Node outputs

Declare the smallest structured contract needed downstream. Typical keys:

- `result`: terminal value for Main
- `verdict`: `pass`, `changes_required`, `blocked`, or task-specific equivalent
- `candidate_revision`: exact candidate identity
- `findings`: structured review findings
- `items`: runtime list consumed by `map` or `pipeline`
- `progress_key`: monotonic loop progress

Workers complete through `ultracode_node`, the installed `worker_cli.py` bridge, or an exact final JSON completion envelope adopted by the app-server hook. Output values are redacted and digested durably. A summary is a compact handoff, not a replacement for declared outputs.

## Telemetry, limits, and failure

Keep these distinct:

- `max_physical_nodes` bounds the projected worst case, including every declared retry, up to 1,000, while `max_active` caps concurrent leaves up to 16; both are official-compatible hard limits,
- per-node runtime, retries, loop iterations, no-progress, provider limits, approvals, cancellation, and tool allowlists remain real controls,
- token, context-size, workflow elapsed, projected runtime, and `size_guideline` values are telemetry/advisories and never reject or overturn successful work,
- this opt-in Ultracode path preserves projections but hides the redundant `Large workflow` warning; non-Ultracode warning surfaces warn above the default 25-agent bound or at/above an explicit guideline.


Codex app-server leaves use private homes under the shared `~/.hermes/runtime/gpt56-ultracode/runs` state root. A valid completion is durably accepted before final rollout accounting; accounting failure or advisory overshoot cannot reverse it. Runtime estimates remain fallback evidence, never a claim of observed usage.

Classify failures:

- transient read failure: bounded retry,
- write failure: inspect evidence, then create one explicit repair path,
- approval needed: `WAITING_APPROVAL`,
- missing human input or capability: structured `BLOCKED`,
- repeated loop state or no progress: `NO_PROGRESS`,
- official agent ceiling: fail closed.

Do not convert contradictory review evidence into `DONE`. Workflow execution may finish while the returned semantic verdict is `changes_required`; Main must report or replan from that value.

## Control

Use `ultracode_workflow` for `status`, `pause`, `resume`, `stop`, `restart`, `cancel`, `approve`, and `reconcile`.

- `pause`: stop scheduling new nodes.
- `stop`: terminate owned workers and preserve resumable state.
- `resume`: after pause, continue held cards; after hard stop, reuse only the contiguous completed prefix and rerun from the first incomplete agent.
- `restart`: pass the selected physical `task_id` to stop and relaunch exactly that running agent in one control action; pending PID handoff is retried durably by reconcile/status polling.
- `cancel`: terminal operator action.

Do not infer successful termination from a signal request. Trust the runtime's fenced terminal state.

## Safety boundary

Ultracode does not authorize push, merge, deployment, publication, broker mutation, PAPER/live operation, credential changes, or destructive actions. Preserve all project approval rules.

Secrets belong in worker environment or native credential stores, never workflow specs, task bodies, outputs, comments, events, or summaries. The runtime rejects sensitive durable inputs.

If the plugin runtime or required profile is unavailable, fail closed and report the missing capability. Do not silently downgrade to raw Kanban or direct multi-agent work.

## Red flags

Stop and correct the workflow if Main is about to:

- wait or poll a watcher,
- inspect worker logs for progress,
- patch a worker worktree,
- create several writers without one owned integration path,
- synthesize without explicit output references,
- return multiple unrelated terminal leaves,
- paste intermediate results into the chat context,
- add a new scheduler or abstraction instead of using an existing primitive.

## References

Runtime fields, lifecycle fences, approvals, stop semantics, and packet format: `references/hermes-native-ultracode-runtime-design.md`.

Public Claude Dynamic Workflows behavior and parity boundary: `references/claude-code-ultracode-runtime.md`.
