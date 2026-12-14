# Red Factory

**Red Factory** is an experimental **M0 software factory core**: a deterministic Python orchestration layer around role-based AI workers (Cursor CLI / SDK), with strict JSON contracts, Git-isolated execution, security gates, and guided human QA. It is **not** a fully autonomous end-to-end product factory today—the declarative workflow state machine and CLI exist, but **product-loop orchestration** (automatically driving NEW→DONE with live agents) is **not wired**.

This repository is shared as a **senior portfolio** artifact: architecture, safety boundaries, and test discipline—not a turnkey autonomous dev shop.

---

## Problem statement

Teams using coding agents need:

- **Predictable gates** (review, security scans, human QA) instead of open-ended chat.
- **Clear authority** between “model suggestions” and “what may run.”
- **Isolation** so parallel workers do not corrupt the main repository.
- **Auditable artifacts** (JSON Schema), not free-form agent dialogue.

Red Factory addresses this by making the **factory core deterministic** (Python rules, Git, schemas) and treating **LLM workers as untrusted executors** behind admission, permissions, and verification.

---

## Multi-agent architecture (high level)

| Layer | Responsibility |
|--------|----------------|
| **Core** | Workflow rules, schemas, worker authorization, planning admission, scheduling, Git/worktree leases, security normalization, human QA |
| **Stable roles** | Persistent identities in `roles.yaml` + prompts in `agents/` (product, designer, reviewer, `flutter_developer`, …) |
| **Worker instances** | Ephemeral executions of a role (`WorkerInstance` → `WorkerExecution`) |
| **Execution backends** | `cursor_cli_local` (diagnostics), `cursor_sdk_local` (M0 writable path for mobile/Flutter policy) |
| **M0 domain** | `mobile` + `flutter` only; other domains are extension points in config, not implemented stacks |

Deep technical reference (French): [`.factory/README.md`](.factory/README.md).

```mermaid
flowchart TB
  subgraph trusted["Trusted factory core (deterministic)"]
    WF["Workflow engine\n(config.yaml states)"]
    SCH["JSON Schema validation"]
    ADM["Plan admission\n(untrusted proposal → plan)"]
    SCHED["DAG scheduler +\nbounded fan-out"]
    DISP["Worker dispatcher"]
    VER["Execution verifier"]
    INT["Feature integration\n(patch merge)"]
    SEC["Security scanners →\nnormalized artifact"]
    HQA["Human / Guided QA"]
  end

  subgraph untrusted["Untrusted boundaries"]
    PLAN["Planner backend\n(Cursor SDK proposal)"]
    WRK["Worker backend\n(Cursor SDK execution)"]
  end

  subgraph git["Git isolation"]
    MAIN["Target repo main checkout\n(read-only for workers)"]
    LEASE["WorkspaceLease worktrees"]
  end

  WF --> SCH
  PLAN --> ADM --> SCHED --> DISP
  DISP --> LEASE
  WRK --> VER
  LEASE --> MAIN
  DISP --> WRK
  VER --> INT
  WF --> SEC
  INT --> HQA
```

---

## Deterministic state machine

States and transitions are declared in `.factory/config.yaml` (e.g. `new` → `product` → `design` / `implementation` → `review` → `security` → `qa` → `visual_qa` → `human_qa` → `release` → `done`), with branches on `requires_ui` and verdict-driven returns to `implementation`.

The engine in `factory_core/workflow.py` applies transitions **only** when:

- The transition is explicitly listed.
- Task and gate artifacts validate against schemas.
- Design and security prerequisites are satisfied deterministically.

CLI examples:

```bash
pip install -r .factory/requirements.txt
python .factory/scripts/factory.py validate-task path/to/task.json
python .factory/scripts/factory.py next-state path/to/task.json --artifact path/to/review.json
```

**Implemented:** transition logic, blocking reasons, schema-backed gates.  
**Not implemented:** a long-running orchestrator that automatically invokes agents for each state.

---

## JSON Schema contracts

Under `.factory/schemas/`, artifacts include `task`, `product`, `design`, `review`, `security`, `security-scan`, `qa`, `worker-execution-request` / `result`, `workspace-lease`, guided QA descriptors, human QA sessions, and more.

Agents are expected to **emit JSON**, not protocol conversations. The core validates and passes minimal context forward—token efficiency and testability.

---

## Authority boundary: LLM vs orchestrator

| Concern | Who owns it |
|---------|-------------|
| `execution_id`, workspace paths, backend choice, permissions | **Red Factory** |
| Planner graph proposals | **Untrusted** → strict parse + **atomic plan admission** (one invalid node rejects all) |
| Worker “success” from provider | **Insufficient** → deterministic **execution verifier** or fail-closed |
| Feature merge / review approval / Git push | **Explicit human or deterministic steps** (11Q–11T); no silent merge to `main` |
| Target repository selection | **ExecutionTarget** request; planner must not choose `repository_root` |

---

## Git worktrees and `WorkspaceLease`

- **Task workspaces:** `workspace-create` → branch `factory/<task-id>` under `.factory/runtime/worktrees/` (gitignored).
- **Worker execution:** `WorkspaceLease` allocates exclusive worktrees under `.factory/runtime/execution-worktrees/`.
- Workers **never** write the Red Factory checkout or the target repo’s main working tree.
- Dependency handoff uses **runtime delta patches** (`git apply`), not automatic commits.

---

## DAG planning and bounded concurrency

1. **Static DAG** — `WorkerExecutionPlan` with `depends_on` edges (Step 11H).
2. **Wave scheduling** — ready nodes per wave; fan-out respects `worker_execution.max_parallel_workers` (default **2** in M0 config).
3. **Proposal path** — `PlanningRequest` → planner backend → **non-authoritative** JSON → admission → same scheduler.

No dynamic graph mutation by models during a run; no automatic re-plan after execution failure.

---

## Permissions and fail-closed security

- **Authorization:** `required_capabilities ⊆ StableRole.capabilities` before any backend call.
- **Deterministic security** (Gitleaks, pip-audit, Semgrep on the self-hosted CI runner) runs **before** AI security interpretation; normalized `security-scan` artifacts must not contain secret values.
- **Publication hardening** — HTTPS-only GitHub URLs, create-only remote refs, optional Git Credential Manager mode without storing tokens in the repo.
- **CI security** — Workflows use `permissions: contents: read`, `persist-credentials: false`, and **skip fork PRs** on self-hosted runners.

---

## Cursor CLI and SDK integration

| Backend | Role in M0 |
|---------|------------|
| `cursor_cli_local` | Read-only diagnostics / probes |
| `cursor_sdk_local` | Writable worker path for `mobile` + `flutter` implementation policy |

Pinned dependency: `cursor-sdk==1.0.37` in `.factory/requirements.txt`. Runtime secret: environment variable `CURSOR_API_KEY` only—never committed.

**Implemented in code + tests (mocked):** async transport, JSONL store, dispatcher, planner proposal plumbing, structured QA kit submission tools.

**Optional / operator-only (not used in default CI tests):** `backend-probe`, `planner-probe --real`, `feature-run-probe --real`—require a configured API key and consume Cursor quota.

---

## Guided QA

Guided QA lets a **human operator** run scenario walkthroughs against materialized code using a **guided action descriptor** (`guided_qa_action_descriptor.v1`):

- **Console launcher:** `feature-qa launch-guided`
- **Web cockpit:** `feature-qa launch-web` binds to **`127.0.0.1` only** (local operator UI, CSRF-aware API under `/api/*`)
- **Contracts:** descriptors, plan baselines, operator guides, human QA session artifacts (schemas under `.factory/schemas/`)
- **M0 profile:** in-process `python_stdlib_v1` (allowlisted module/method calls); fixtures under `.factory/tests/fixtures/` support automated tests

**Implemented:** descriptor validation, walkthrough execution engine, web server, native session recording (unless `--no-native-qa` demo mode).  
**Future:** Flutter/Web target adapters (`GUIDED_QA_COCKPIT_PLATFORMS_FR.md`).

Operator scripts such as `.factory/scripts/run_guided_qa_*_taskmanager_demo.cmd` expect a **local-only** delivery worktree under `.factory/runtime/` (gitignored, not part of a clean clone).

---

## Tests and continuous integration

### Local (reproducible without paid services)

```bash
pip install -r .factory/requirements.txt
python .factory/scripts/factory_test_runner.py --verify-clean-checkout
python .factory/scripts/factory_test_runner.py --tier ab    # everyday suite
python .factory/scripts/factory_test_runner.py --tier c     # full regression
```

Requirements: **Python 3.12**, **Git** on `PATH`. Tests use temporary repositories, fakes, and mocks—**no Cursor API key** for tiers **A+B**.

Test tiers are declared in `.factory/factory_test_manifest.yaml` (~75 modules; tier **ab** is the same scope as everyday CI).

**Portfolio verification (last run on this branch, Python 3.12, no API keys):**  
`factory_test_runner.py --tier ab` → **1052** tests enumerated, **0** failures, **20** skipped (~665 s). Skips reflect optional fixtures (e.g. absent local delivery worktrees), not product defects.

### GitHub Actions (four workflows, unchanged)

| Workflow | Purpose |
|----------|---------|
| `factory-ci.yml` | compileall + clean-checkout contract + tier **ab** |
| `factory-regression-ci.yml` | tier **c** (+ scheduled regression) |
| `security-ci.yml` | repository-wide `security-scan` |
| `macos-capability.yml` | manual macOS/Xcode capability check |

All jobs target **self-hosted** runners (`red-factory-windows`, `red-factory-macos`) with **no hosted fallback**.

**Portfolio publication:** This repository is an independent portfolio snapshot. GitHub Actions is disabled and no self-hosted runners are registered. The four workflow files are retained as architectural references. Active development and private CI infrastructure remain in a separate repository.

---

## Local quick start

```bash
git clone https://github.com/svelhinh/red-factory-portfolio.git
cd red-factory-portfolio
pip install -r .factory/requirements.txt
python .factory/scripts/factory_test_runner.py --tier ab
python .factory/scripts/factory.py security-tools-status   # needs pre-provisioned scanners on Windows CI host
```

Operator policies for provisioning private GitHub repos, local bootstrap paths, and baseline publication are **disabled by default** in `config.yaml` (`enabled: false`, `owner: null`, `projects_root: null`).

---

## Implemented vs simulated vs future

| Area | Status |
|------|--------|
| Workflow state machine + CLI | **Implemented** |
| Schemas + validation | **Implemented** |
| Worker execution chain (dispatch, lease, verify) | **Implemented** (SDK **mocked** in CI tests) |
| Plan admission + DAG scheduler + fan-out | **Implemented** |
| FeatureRun → integration → review → delivery → branch → publication | **Implemented** with Git fakes / `file://` remotes in tests |
| New-project orchestration (11W–11Z) | **Implemented** offline; **live `gh` / GCM not CI-validated** |
| Deterministic security adapters | **Implemented** (tools preinstalled on self-hosted Windows runner) |
| Guided QA + web cockpit | **Implemented** (stdlib profile; covered by unit tests; operator UI not portfolio-demoed here) |
| Full product-loop orchestrator (agents per state) | **Future** |
| Domains beyond mobile/Flutter | **Future** |
| Figma MCP connector in core | **Future** (design gates/schemas exist) |
| Autonomous release/deploy | **Out of scope** by design |
| End-to-end live FeatureRun with Cursor | **Operator probes only** (`--real`); **simulated** in automated tests |

---

## Repository layout

| Path | Description |
|------|-------------|
| `.factory/` | Factory core: config, schemas, agents, scripts, tests |
| `AGENTS.md` | Global rules for agent roles |
| `.github/workflows/` | Self-hosted CI definitions |
| `.factory/README.md` | Detailed architecture (French) |

Runtime artifacts (worktrees, leases, scan outputs, delivery worktrees) live under `.factory/runtime/` and are **gitignored**.

---

## Portfolio snapshot

This repository presents a reviewed snapshot of Red Factory. Active development takes place separately.