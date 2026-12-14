# Red Factory

Red Factory is a Python orchestration engine for software development with AI agents. I started this project to experiment with automating development tasks while keeping Git operations, permissions, security checks and approvals under deterministic control.

The current milestone (M0) focuses on mobile development with Flutter. The workflow engine, worker execution system and validation tools are implemented, but the complete autonomous product development loop is not connected yet.

This repository contains a snapshot of the project. Development and CI infrastructure are maintained in a separate private repository.

## Architecture

| Component | Responsibility |
|---|---|
| Factory core | Workflow transitions, schema validation, authorization, scheduling, integration and QA |
| Stable roles | Role definitions in `roles.yaml` and prompts in `agents/`, including product, designer, reviewer and Flutter developer |
| Worker instances | Individual role executions represented by `WorkerInstance` and `WorkerExecution` |
| Execution backends | Cursor CLI for diagnostics and Cursor SDK for authorized implementation tasks |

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

The detailed technical documentation is available in [French](.factory/README.md).

## Workflow and JSON contracts

The state machine is defined in `.factory/config.yaml`. It covers product definition, design, implementation, review, security, QA, human approval and release.

The engine in `factory_core/workflow.py` accepts a transition only if it is declared in the configuration, the required artifacts pass schema validation and the relevant prerequisites are satisfied.

Agents produce structured JSON artifacts rather than passing entire conversations between roles. Schemas under `.factory/schemas/` define tasks, reviews, security reports, worker execution requests and results, workspace leases and QA sessions.

Example CLI commands:

```bash
python .factory/scripts/factory.py validate-task path/to/task.json
python .factory/scripts/factory.py next-state path/to/task.json --artifact path/to/review.json
```

The state machine can validate and advance tasks, but it does not yet invoke agents automatically at every stage.

## Worker execution and scheduling

A planner can propose a directed acyclic graph (DAG) of worker tasks. The proposal is validated before any execution is authorized. If one node is invalid, the entire proposal is rejected.

The scheduler executes ready tasks in waves according to their dependencies. Concurrency is limited by `worker_execution.max_parallel_workers`, set to 2 by default. Models cannot modify the execution graph during a run, and failed executions do not trigger automatic replanning.

Git isolation is handled through worktrees:

- `workspace-create` creates task branches under `.factory/runtime/worktrees/`.
- `WorkspaceLease` allocates exclusive worker worktrees under `.factory/runtime/execution-worktrees/`.
- Workers do not write directly to the factory checkout or the target repository's main working tree.
- Changes between dependent tasks are transferred as patches using `git apply`.

## Permissions and security

The factory controls execution IDs, workspace paths, backend selection and permissions. Worker capabilities must be authorized before a backend call is made.

A successful response from an AI provider is not sufficient to approve an execution. The factory verifies the result before integration. Git pushes, review approvals and feature merges are handled through explicit approval or deterministic steps. There is no automatic merge to `main`.

Gitleaks, pip-audit and Semgrep run before AI security review. Their output is converted into structured security artifacts that must not contain secret values.

Repository publication uses HTTPS GitHub URLs and create-only remote refs. Git Credential Manager can be used without storing credentials in the repository. The default configuration disables repository provisioning, local project bootstrap and baseline publication.

## Cursor integration

| Backend | Purpose |
|---|---|
| `cursor_cli_local` | Read-only diagnostics and probes |
| `cursor_sdk_local` | Authorized Flutter implementation tasks |

The SDK version is pinned to `1.0.37`. Live SDK execution requires the `CURSOR_API_KEY` environment variable.

The transport, dispatcher, planning integration and structured QA submission tools are covered by automated tests using mocks. Live probes such as `planner-probe --real` and `feature-run-probe --real` require an API key and consume Cursor quota.

## Guided QA

The guided QA system uses JSON descriptors to define permitted actions, scenarios and expected observations. The initial `python_stdlib_v1` profile supports allowlisted module and method calls.

The operator can use the console command `feature-qa launch-guided` or the local web interface `feature-qa launch-web`. The web server binds to `127.0.0.1` and supports CSRF protection. Formal QA sessions can record operator actions and verdicts.

The descriptor and execution system are covered by automated tests. The standalone cockpit demonstration is not included in this snapshot. Some operator scripts require local delivery worktrees that are not versioned. Flutter and web target adapters are planned.

## Getting started

Requirements: Python 3.12 and Git.

```bash
git clone https://github.com/svelhinh/red-factory-portfolio.git
cd red-factory-portfolio
pip install -r .factory/requirements.txt
python .factory/scripts/factory_test_runner.py --verify-clean-checkout
python .factory/scripts/factory_test_runner.py --tier ab
```

The full regression suite can be run with:

```bash
python .factory/scripts/factory_test_runner.py --tier c
```

The test suite uses temporary Git repositories, fakes and mocks. The A+B suite does not require a Cursor API key.

## Tests and continuous integration

The last local A+B test run during preparation of this snapshot reported the following results:

| Result | Tests |
|---|---:|
| Total | 1,052 |
| Passed | 1,032 |
| Failed | 0 |
| Skipped | 20 |

The run took approximately 665 seconds. The skipped tests depend on optional fixtures or local delivery worktrees.

Four GitHub Actions workflows were developed for the private repository:

| Workflow | Purpose |
|---|---|
| `factory-ci.yml` | Compilation checks, clean checkout validation and A+B tests |
| `factory-regression-ci.yml` | Full regression suite |
| `security-ci.yml` | Repository security scans |
| `macos-capability.yml` | macOS and Xcode capability checks |

These workflows target dedicated Windows and macOS self-hosted runners. They use read-only repository permissions, disable checkout credential persistence and skip fork pull requests.

The workflow files are included for reference. GitHub Actions is disabled in this portfolio repository and no self-hosted runners are registered here.

## Current implementation

| Area | Status |
|---|---|
| State machine, CLI and schema validation | Implemented |
| Worker dispatch, isolation and execution verification | Implemented, tested with SDK mocks |
| Plan validation, DAG scheduling and concurrent execution | Implemented |
| Feature integration, review, delivery and publication | Implemented, tested with local Git remotes and fakes |
| New repository and project provisioning | Implemented offline, live GitHub provisioning not validated in CI |
| Security scanner integration | Implemented, requires provisioned tools |
| Guided QA and local web interface | Implemented, covered by automated tests |
| Full product workflow with automatic agent invocation | Not implemented |
| Domains beyond mobile and Flutter | Not implemented |
| Figma connector | Not implemented |
| Autonomous release and deployment | Outside current scope |

## Repository structure

| Path | Contents |
|---|---|
| `.factory/` | Configuration, schemas, agent prompts, Python scripts and tests |
| `AGENTS.md` | Shared agent rules |
| `.github/workflows/` | CI definitions |
| `.factory/README.md` | Detailed technical documentation in French |

Runtime files, worktrees, leases and scan outputs are excluded from Git.
