# Claude Code Ultracode: behavior to emulate

Authoritative public reference: <https://code.claude.com/docs/en/workflows>.

## Claude runtime behavior

Claude Code `ultracode` combines high reasoning effort with automatic dynamic workflows. For each substantive task, Claude decides whether a workflow helps and generates a plain-JavaScript program from the task rather than selecting a fixed employee pipeline.

The generated program can use `phase()`, `agent()`, `parallel()`, `pipeline()`, and bounded check/fix loops. One user request may run successive understand, change, and verification workflows. Intermediate results live in workflow variables instead of flooding the parent conversation. Different stages may use different models. Independent items may run concurrently; dependent work streams through a pipeline as soon as its own input is ready.

A workflow has no ordinary mid-run user conversation. If a design or approval gate is needed, finish the current workflow, obtain the decision, and generate the next one. Runs are inspectable, pausable, resumable, and stoppable. Runtime concurrency, agent, token, permission, and resource limits are ceilings against runaway execution, not goals to consume.

Official examples terminate when the check passes or progress stops. Advisory workflow-size guidance does not justify skipping required correctness evidence, but neither does correctness authorize an unbounded automatic loop.

The public runtime allows up to 16 concurrent agents and 1,000 agents total. Its size guideline is advisory (`small` <5, default `medium` <15, `large` <50, `unrestricted`), so Claude still derives the actual agent count from the task. These numbers are ceilings/guidance, not a fixed pool.

## Hermes behavioral mapping

Hermes does not provide Claude's generated JavaScript runtime. `gpt56-ultracode` reproduces the observable orchestration behavior with existing native surfaces:

| Claude behavior | Hermes runtime v2 mapping |
| --- | --- |
| task-generated workflow | Main generates fresh JSON IR from current state; explicit Ultracode invocation permits immutable preview/start for local work without a second confirmation |
| `agent()` | one bounded profile worker |
| stage-specific model | Luna, Terra, or Sol profile route with explicit effort |
| `parallel()` | independent ready sibling cards |
| `map()` | bounded runtime list expansion with item digests and failure policy |
| `pipeline()` | per-item stage dependencies; no global stage barrier |
| workflow variables | one lexical pass over the original template resolves typed args and direct ancestor outputs with one shared identifier grammar; argument/request/item/previous/output-derived bytes remain opaque; prompt, `when`, and map/pipeline list-source references require completed/adopted or aggregate output metadata, with skipped/missing output blocked and explicit JSON null preserved before type checks |
| script `return` | one terminal `{node, field}` value; synthesis is used only when semantic aggregation is required |
| check/fix loop | bounded current-artifact verification; write loops advance only when runtime-hashed bytes change at the same designated resolved path |
| plan approval / save / rerun | mutation-free preview token plus typed saved definitions and arguments; risky/external nodes retain explicit approval |
| pause / stop / resume / restart | distinct durable controls; ready hold is an atomic no-run/no-claim CAS, and claim→PID/birth-handoff gaps, incomplete/`AccessDenied` process inventory, or unverified process-tree extinction remain pending while completed results survive hard stop/reload |
| background run view | authenticated Desktop pane plus one notification-owned CLI watcher; Main cannot foreground-watch or manually wait/poll/log |
| leaf permissions and budgets | hard tool/context and finite-runtime bounds; exact Codex rollout usage is recorded at completion and cannot abort the already-finished provider call |

Kanban is an optional executor for model routing, isolation, dependencies, or durability; it is not the workflow semantics and is not required for a small task. The plugin interprets Main's generated finite IR but never owns a fixed employee roster, worker count, or release pipeline.

When Codex app-server omits native Hermes Kanban/plugin tools, the isolated worker home uses the plugin-local `worker_cli.py` bridge into the same task/run/claim-lock-fenced node runtime. Its per-run auth is a regular isolated copy, its mode-0400 worker-parent birth handoff binds lifecycle control to the registered process create-time, and its wrapper rejects model/effort overrides; standalone Codex files are not worker state. Route acceptance requires each native vendor app-server descendant, never the shell wrapper or Node launcher. This is an implementation adapter, not an additional scheduler or raw-Kanban fallback.

Behavioral equivalence requires: Main plans first, brainstorms when design choices exist, generates roles, dependencies, conflict sets, active width, and expansion budgets from the task, preserves intermediate evidence outside the visible context where useful, and stops on success, verified no-progress, a real blocker, or a declared safety ceiling. Two independent units produce two agents; twelve may produce twelve; neither case is padded or clamped to a canned topology below the configured 16-concurrent ceiling.

Never claim that a Hermes run is an actual Claude Code Workflow run. Verify changing Claude limits and flags against the installed runtime and current official documentation rather than copying old numeric defaults.
