# Claude Code Ultracode: behavior to emulate

Authoritative public reference: <https://code.claude.com/docs/en/workflows>.

## Claude runtime behavior

Claude Code `ultracode` combines high reasoning effort with automatic dynamic workflows. For each substantive task, Claude decides whether a workflow helps and generates a plain-JavaScript program from the task rather than selecting a fixed employee pipeline.

The generated program can use `phase()`, `agent()`, `parallel()`, `pipeline()`, and bounded check/fix loops. One user request may run successive understand, change, and verification workflows. Intermediate results live in workflow variables instead of flooding the parent conversation. Different stages may use different models. Independent items may run concurrently; dependent work streams through a pipeline as soon as its own input is ready.

A workflow has no ordinary mid-run user conversation. If a design or approval gate is needed, finish the current workflow, obtain the decision, and generate the next one. Runs are inspectable, pausable, resumable, and stoppable. Runtime concurrency, agent, token, permission, and resource limits are ceilings against runaway execution, not goals to consume.

Official examples terminate when the check passes or progress stops. Advisory workflow-size guidance does not justify skipping required correctness evidence, but neither does correctness authorize an unbounded automatic loop.

## Hermes behavioral mapping

Hermes does not provide Claude's generated JavaScript runtime. `gpt56-ultracode` reproduces the observable orchestration behavior with existing native surfaces:

| Claude behavior | Hermes mapping |
| --- | --- |
| task-generated workflow | visible Main's upfront plan and generated topology |
| `agent()` | Main, `delegate_task`, or one bounded profile worker |
| stage-specific model | Luna, Terra, or Sol profile route with explicit effort |
| `parallel()` | independent delegation or ready sibling cards |
| `pipeline()` | explicit parent evidence or Kanban dependency |
| workflow variables | compact handoff metadata and artifacts |
| check/fix loop | bounded current-artifact verification and repair |
| pause/resume/stop | Main session control plus optional durable Kanban state |

Kanban is an optional executor for model routing, isolation, dependencies, or durability; it is not the workflow semantics and is not required for a small task. No custom interpreter, scheduler, or fixed release pipeline is needed.

Behavioral equivalence requires: Main plans first, brainstorms when design choices exist, generates roles and dependencies from the task, selects the smallest sufficient model and topology, preserves intermediate evidence outside the visible context where useful, and stops on success, verified no-progress, a real blocker, or a declared safety ceiling.

Never claim that a Hermes run is an actual Claude Code Workflow run. Verify changing Claude limits and flags against the installed runtime and current official documentation rather than copying old numeric defaults.
