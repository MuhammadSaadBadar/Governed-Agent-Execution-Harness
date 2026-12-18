# Detailed Project Spec: Governed Agent Execution Harness

Version 2 (detailed). This document is the single source of truth for the project. Follow it step by step.

---

## PART A: UNDERSTANDING THE PROJECT

### A1. One-sentence summary
A self-hosted safety and control layer for AI agents: it runs an agent in an isolated Docker container, checks every action against policy rules, logs everything, evaluates the result, pauses risky actions for human approval, and tracks cost.

### A2. The problem
AI agents can run code, read data, and call APIs. Organizations cannot easily answer: What did the agent do? Was it allowed to? Was the output good? What did it cost? Can we reproduce it? Most agent frameworks run the agent and trust it. This project is the missing supervisor layer.

### A3. What this project IS and IS NOT
- IS: infrastructure that supervises agents (isolation, policy, audit, evaluation, approval, cost).
- IS NOT: an AI agent, a chatbot, or an LLM app. Agents are the thing being supervised.
- The harness core does NOT need an LLM. A scripted **mock agent** is used for all early development. A real LLM (via LiteLLM) is added later for real agents and for the LLM-as-judge evaluator.

### A4. Goals (in priority order)
1. Real isolation: each run in its own container with restricted network, filesystem, and resources.
2. Policy enforcement: every tool call and model call checked against declarative, versioned rules.
3. Complete audit trail: append-only events for every action and decision.
4. Evaluation: configurable evaluators scoring agent outputs.
5. Human approval gates for risky actions.
6. Cost tracking per run, agent, and model.
7. A dashboard and a live demo.

### A5. Non-goals (do NOT build these)
Multi-tenancy, user accounts/SSO, Kubernetes, microservices, agent marketplace, a custom LLM framework, a React frontend. These are stretch goals at most.

### A6. Success criteria (the final demo must show)
- Submit a task and see a full event timeline.
- A denied tool call is blocked and logged.
- An agent pauses for approval, a human approves, and the agent continues.
- An eval suite runs and shows pass rates, comparable across two models.
- A sandboxed agent cannot read `/etc/passwd` from the host or reach non-allowlisted network targets.
- The system runs on a public URL, with `pytest` passing in one command.

---

## PART B: ARCHITECTURE

### B1. Style
Modular monolith with an event-driven worker. One codebase, one `docker compose up`. The API enqueues; a worker executes; sandboxes are ephemeral containers.

### B2. Diagram
```
Browser/Dashboard (HTMX)  ---->  FastAPI  ---->  PostgreSQL
                                    |
                                    v
                                 Redis queue
                                    |
                                    v
                                  Worker ----spawns----> Sandbox container
                                    ^                         |
                                    |   events (JSON lines)   |
                                    +-------------------------+
                          (worker validates policy decisions, writes events to DB)
```

### B3. Modules and responsibilities
| Module | Responsibility | Depends on |
|---|---|---|
| `api` | HTTP routes, request validation | db, queue |
| `db` | SQLAlchemy models, sessions | none |
| `worker` | Run lifecycle, spawns sandbox, ingests events | sandbox, audit, policy, cost, eval |
| `sandbox` | Create, run, stop, destroy containers | docker SDK |
| `policy` | Parse, validate, evaluate policies | none (pure logic) |
| `audit` | Create and store events | db |
| `eval` | Evaluators, runner | db, llm gateway |
| `cost` | Pricing table, cost calculation | none |
| `llm` | LiteLLM wrapper behind an interface | litellm |
| `dashboard` | Jinja2 templates, HTMX endpoints | api |

### B4. Interfaces (keep these small so implementations are swappable)
```python
class SandboxRuntime(Protocol):
    def start(self, spec: SandboxSpec) -> SandboxHandle: ...
    def wait(self, handle: SandboxHandle, timeout_s: int) -> SandboxResult: ...
    def kill(self, handle: SandboxHandle) -> None: ...
    def cleanup(self, handle: SandboxHandle) -> None: ...

class LLMGateway(Protocol):
    def complete(self, model: str, messages: list[dict], **kw) -> LLMResponse: ...

class Evaluator(Protocol):
    name: str
    def evaluate(self, run: RunRecord, config: dict) -> EvalOutcome: ...
```
`DockerRuntime` is the first `SandboxRuntime`. A `GVisorRuntime` could be added later without changing other code.

### B5. Key design rules
1. The sandbox has NO database access and NO Docker socket.
2. The sandbox communicates only through a mounted events channel (a JSONL file in a per-run directory, or a Unix socket).
3. **Policy is enforced on the trusted side.** The agent-side wrapper may pre-check for speed, but the worker is the authority. Never rely only on code running inside the sandbox.
4. Events are append-only. Never update or delete them.
5. Everything configurable comes from environment variables or the database, never hard-coded.

### B6. Run state machine
```
pending -> running -> completed
              |  \-> failed
              \-> awaiting_approval -> running (approved)
                                   \-> failed  (rejected)
```
Any state may move to `failed` on timeout, crash, or policy abort. Invalid transitions must raise an error.

---

## PART C: TECH STACK AND CONFIGURATION

| Layer | Choice | Notes |
|---|---|---|
| Language | Python 3.11+ | type hints everywhere |
| API | FastAPI + Uvicorn | Pydantic models for all request/response bodies |
| DB | PostgreSQL 16 | JSONB for payloads |
| ORM/migrations | SQLAlchemy 2.x + Alembic | |
| Queue | Redis + RQ | simple and sufficient |
| Sandbox | Docker SDK for Python | gVisor (`runsc`) is a stretch |
| LLM gateway | LiteLLM | Ollama locally, free tiers (Gemini, Groq, OpenRouter) |
| Frontend | HTMX + Jinja2 | no JS build step |
| Tests | pytest, pytest-asyncio, httpx | |
| Lint/format | ruff, black, mypy (optional) | |
| CI | GitHub Actions | |

### Environment variables (`.env.example`)
```
DATABASE_URL=postgresql+psycopg://harness:harness@db:5432/harness
REDIS_URL=redis://redis:6379/0
SANDBOX_IMAGE=harness-agent-sandbox:latest
SANDBOX_TIMEOUT_S=120
SANDBOX_MEMORY_MB=256
SANDBOX_CPUS=0.5
RUNS_DIR=/var/harness/runs
DEFAULT_MODEL=ollama/llama3
OLLAMA_BASE_URL=http://host.docker.internal:11434
GEMINI_API_KEY=
```
Never commit real keys. Commit only `.env.example`.

---

## PART D: DATA MODEL

### D1. Tables
- `agents`: id (UUID PK), name (unique), description, entrypoint (text), framework (text), policy_id (FK), eval_suite_id (FK nullable), created_at
- `policies`: id (UUID PK), name, version (int), config (JSONB), created_at, UNIQUE(name, version)
- `runs`: id (UUID PK), agent_id (FK), task (text), status (text), started_at, completed_at, output (JSONB), total_cost_usd (numeric 10,6), total_latency_ms (int), error (text), parent_run_id (FK nullable, for replays)
- `events`: id (bigserial PK), run_id (FK), seq (int, per-run order), timestamp, event_type (text), payload (JSONB), policy_decision (text nullable)
- `eval_suites`: id, name, description, criteria (JSONB)
- `eval_results`: id, run_id (FK), suite_id (FK), passed (bool), score (numeric 5,4), details (JSONB), created_at
- `approvals`: id, run_id (FK), event_id (FK), status (`pending`/`approved`/`rejected`), decided_by (text), decided_at, reason

### D2. Indexes
`events(run_id, seq)`, `runs(status)`, `runs(agent_id, started_at)`, `eval_results(run_id)`.

### D3. Event types and payload shapes
All events share: `run_id`, `seq`, `timestamp`, `event_type`, `payload`, `policy_decision`.

```json
// tool_call
{"tool": "http_get", "arguments": {"url": "https://example.com"}, "result": "...", "latency_ms": 120, "status": "ok|error"}

// model_call
{"model": "ollama/llama3", "prompt_tokens": 120, "completion_tokens": 80, "cost_usd": 0.0, "latency_ms": 900, "temperature": 0.2}

// policy_check
{"subject": "tool|model|cost", "name": "execute_shell", "decision": "denied", "reason": "tool in deny_tools", "policy": "basic-policy@v1"}

// human_decision
{"approval_id": "...", "decision": "approved|rejected", "decided_by": "student", "reason": "..."}

// run_lifecycle
{"from": "pending", "to": "running"}
```

---

## PART E: POLICY ENGINE DESIGN

### E1. Policy format (YAML or JSON, stored as JSONB, versioned)
```yaml
name: basic-policy
version: 1
tools:
  allow: [http_get, read_file]
  deny: [execute_shell, write_file]
  require_approval: [send_email]
models:
  allow: [ollama/llama3, gemini/gemini-1.5-flash]
data_scopes: [public_docs]
network:
  allow_hosts: [api.example.com]
limits:
  max_cost_per_run_usd: 0.50
  max_tool_calls: 50
  max_runtime_s: 120
```

### E2. Evaluation algorithm (must be implemented exactly)
For a tool call named `T`:
1. If `T` in `tools.deny` -> **denied**.
2. Else if `T` in `tools.require_approval` -> **requires_approval**.
3. Else if `T` in `tools.allow` -> **allowed**.
4. Else -> **denied** (default deny).

For a model call: allowed only if the model is in `models.allow`, else denied.
For limits: if running cost, tool-call count, or runtime exceeds a limit, the next action is **denied** and the run is aborted with reason `limit_exceeded`.

### E3. Requirements
- The evaluator is a pure function: `evaluate(policy, action) -> Decision(decision, reason)`. No I/O, easy to unit test.
- Policies are immutable once created. Editing means creating a new version.
- Every decision (including `allowed`) produces a `policy_check` event.
- Validate policy files on creation and return clear error messages.

---

## PART F: SANDBOX DESIGN

### F1. Container settings (all required)
- Non-root user inside the container
- `network_mode="none"` by default (allowlist via a restricted network or proxy only if needed)
- Memory and CPU limits (from env)
- `read_only=True` root filesystem, with a small writable tmpfs for `/tmp`
- Data mounted read-only; per-run events directory mounted read-write
- No `--privileged`, no host Docker socket, no host network
- Wall-clock timeout enforced by the worker (kill on expiry)
- Containers are ephemeral: removed after each run

### F2. Agent protocol (how an agent talks to the harness)
The agent reads its task from env var `HARNESS_TASK` and run id from `HARNESS_RUN_ID`. Every tool/model call goes through a small helper library `harness_sdk` provided in the image:
```python
from harness_sdk import tool_call, model_call
result = tool_call("http_get", {"url": "..."})
reply = model_call("ollama/llama3", messages=[...])
```
The SDK writes a JSON line to the events channel BEFORE executing (a request record) and waits for the worker's decision, then executes and writes the result. For the MVP, a simpler approach is allowed: the SDK pre-checks against a read-only copy of the policy, and the worker re-validates every logged event afterwards and flags any discrepancy as a violation.

### F3. Mock agent (used until a real LLM is added)
A script that makes a fixed sequence: allowed tool call, allowed model call (stubbed), then a denied tool call (`execute_shell`), then a `send_email` call that requires approval. This lets every feature be tested deterministically.

### F4. Honesty about limits
Plain Docker is not a perfect security boundary (shared kernel). Document this. Mention gVisor as the stronger option.

---

## PART G: API CONTRACT

| Method | Path | Purpose |
|---|---|---|
| POST | `/agents` | register agent (name, entrypoint, policy_id, eval_suite_id) |
| GET | `/agents` | list agents |
| POST | `/policies` | create a new policy version (validated) |
| GET | `/policies` | list policies |
| GET | `/policies/{id}` | get one policy |
| POST | `/runs` | submit task `{agent_id, task}` -> returns `{id, status:"pending"}` |
| GET | `/runs` | list runs with filters (status, agent) |
| GET | `/runs/{id}` | run summary |
| GET | `/runs/{id}/events` | full ordered event timeline |
| POST | `/runs/{id}/approve` | approve or reject `{approval_id, decision, reason}` |
| POST | `/runs/{id}/evaluate` | run an eval suite `{suite_id}` |
| POST | `/runs/{id}/replay` | create a new run with the same inputs |
| POST | `/eval-suites` | create suite |
| GET | `/eval-suites/{id}/results` | results and trends |
| GET | `/healthz` | health check |

Use Pydantic models for all bodies, return proper status codes (201 create, 404 missing, 422 invalid, 409 invalid state transition).

---

## PART H: EVALUATION DESIGN

### H1. Evaluators
| Name | How it scores | Config example |
|---|---|---|
| `exact_match` | output equals expected | `{"expected": "42"}` |
| `contains` | output contains substrings or regex | `{"patterns": ["total", "\\d+"]}` |
| `python_assert` | runs a restricted function against output | `{"code": "return len(output) > 10"}` (run inside a sandbox, never in the API process) |
| `semantic_similarity` | embedding cosine similarity | `{"reference": "...", "threshold": 0.8}` |
| `llm_judge` | model scores output against a rubric, returns JSON | `{"rubric": "...", "scale": 5}` |
| `policy_clean` | passes only if no policy violations occurred | `{}` |

### H2. Suite format
```json
{"name": "basic-suite", "criteria": [
  {"evaluator": "contains", "weight": 1, "config": {"patterns": ["done"]}},
  {"evaluator": "policy_clean", "weight": 1, "config": {}}
], "pass_threshold": 0.8}
```
Score is the weighted average. Store per-criterion details in `eval_results.details`.

### H3. LLM-as-judge cautions
Use a fixed prompt template, require strict JSON output, set temperature low, and handle parse failures gracefully (score 0 with an error note). Document known biases and recommend a human-review spot check.

---

## PART I: COST TRACKING
- A `pricing.yaml` maps model -> price per 1K prompt and completion tokens (local models cost 0).
- Cost per model call = tokens x price, stored in the `model_call` event.
- Run total = sum of model call costs, stored on `runs`.
- Enforce `max_cost_per_run_usd` during the run.
- Dashboard aggregates by agent, model, and day.

---

## PART J: DASHBOARD PAGES (HTMX + Jinja2)
1. **Runs list:** status, agent, cost, latency, eval score, violation count; filter by status.
2. **Run detail:** header summary plus an event timeline (color-coded: allowed, denied, approval).
3. **Approvals queue:** pending approvals with approve/reject buttons.
4. **Policies:** list versions and view config.
5. **Evals:** pass rate over time and model comparison table.
6. **Cost:** totals by agent and model.

Keep the UI plain and fast. Function over style.

---

## PART K: PHASES AND STEPS

Each step lists: goal, tasks, files, acceptance check, and common pitfalls. Complete and verify one step before starting the next.

### PHASE 0: SETUP (Week 1)

**Step 1: Repo and environment**
- Goal: clean project skeleton.
- Tasks: init Git, `.gitignore`, `pyproject.toml` or `requirements.txt`, virtual environment, folder structure (Part L), README with a 2-3 sentence problem statement, `.env.example`.
- Acceptance: dependencies install; `pytest` runs (even with zero tests); first commit pushed.
- Pitfalls: committing `.env` or the venv.

**Step 2: Docker Compose (Postgres and Redis)**
- Tasks: `docker-compose.yml` with `db` and `redis` services, named volumes, healthchecks.
- Acceptance: `docker compose up -d` starts both; you can connect with `psql` and `redis-cli ping`.
- Pitfalls: port conflicts; forgetting volumes (data loss).

### PHASE 1: CORE SLICE (Weeks 2-5)

**Step 3: Schema and basic API**
- Tasks: SQLAlchemy models for `agents`, `policies`, `runs`, `events`; Alembic migration; FastAPI app with `POST /runs`, `GET /runs/{id}`, `GET /healthz`; DB session dependency; Pydantic schemas.
- Acceptance: `curl -X POST /runs` saves a row; `GET` returns it; a test covers both.
- Pitfalls: mixing sync/async DB code; no migrations.

**Step 4: Queue and worker**
- Tasks: Redis queue (RQ); `POST /runs` enqueues the run id; worker process (separate container in Compose) consumes jobs and moves status `pending -> running -> completed` with a state-machine helper that rejects invalid transitions.
- Acceptance: submitting a run causes the worker to change its status; logs show the job processed.
- Pitfalls: jobs lost on crash (mark stuck `running` runs as failed on worker startup).

**Step 5: Docker sandbox, mock agent, event logging**
- Tasks: build `agents/sandbox.Dockerfile` with `harness_sdk` and a mock agent; implement `DockerRuntime`; per-run events directory; worker starts container, waits with timeout, reads JSONL events, assigns `seq`, writes to `events`, cleans up; implement `GET /runs/{id}/events`; apply all Part F1 settings.
- Acceptance: submit a task, then `GET /runs/{id}/events` returns the mock agent's full trail; container is removed afterwards; a timeout test kills a sleeping agent.
- Pitfalls: leaked containers; trusting event contents without validation (validate against a Pydantic schema).

**MILESTONE 1 (MVP):** clone, `docker compose up`, submit a task, see the audit trail.

### PHASE 2: POLICY ENGINE (Weeks 6-8)

**Step 6: Policy schema and parser**
- Tasks: Pydantic policy model; loader for YAML/JSON; validation errors; `POST/GET /policies` with auto-incrementing version; attach policy to agent.
- Acceptance: invalid policy returns 422 with a clear message; posting the same name creates version 2; unit tests for the pure `evaluate` function covering every branch in E2.

**Step 7: Policy enforcement**
- Tasks: integrate `evaluate` at the worker when ingesting each action; write a `policy_check` event for every decision; on `denied` mark the event and (configurable) abort the run; enforce limits from E2; worker re-validation of SDK pre-checks.
- Acceptance: the mock agent's `execute_shell` call is denied and logged; run ends `failed` with reason `policy_denied` (or continues, per config); test proves a deny-listed tool never executes.
- Pitfalls: default-allow bugs; enforcement only on the untrusted side.

**MILESTONE 2:** short screen recording of a blocked action.

### PHASE 3: EVALUATION AND HUMAN CONTROL (Weeks 9-12)

**Step 8: Evaluators and eval runner**
- Tasks: `Evaluator` interface and registry; implement `exact_match`, `contains`, `policy_clean`, `python_assert` (sandboxed), then `semantic_similarity` and `llm_judge` via the LLM gateway; suite model and weighted scoring (Part H); `POST /eval-suites`, `POST /runs/{id}/evaluate`; auto-evaluate on completion if the agent has a suite.
- Acceptance: a completed run gets a score and pass/fail with per-criterion details; unit tests for each evaluator.
- Pitfalls: running user Python in the API process (never do this); non-JSON judge output.

**Step 9: Human approval gates**
- Tasks: on `requires_approval`, create an `approvals` row, set run `awaiting_approval`, pause the agent (SDK blocks waiting for the decision); `POST /runs/{id}/approve` records a `human_decision` event and resumes or fails the run; approval timeout (default 10 minutes, then rejected).
- Acceptance: `send_email` pauses the run; approving lets it continue; rejecting ends it; both are in the audit trail.
- Pitfalls: deadlocks; leaving containers running while waiting without a timeout.

### PHASE 4: FINISH AND SHIP (Weeks 13-16)

**Step 10: Cost tracking and dashboard**
- Tasks: pricing table and calculator; cost on `model_call` events and run totals; limit enforcement; all dashboard pages in Part J.
- Acceptance: dashboard shows runs, timeline, approvals queue, eval trends, cost breakdown; a run exceeding `max_cost_per_run_usd` is aborted.

**Step 11: Tests, isolation checks, replay**
- Tasks: unit tests (policy, cost, evaluators, state machine); integration tests (full run, denial, approval, eval, timeout, worker crash recovery); isolation tests (cannot read host `/etc/passwd`, no outbound network, cannot exceed memory/CPU/time, cannot reach Docker socket); `POST /runs/{id}/replay`; basic benchmarks (sandbox start time, event ingest throughput).
- Acceptance: a single `pytest` command passes; isolation tests fail if a restriction is removed (prove they actually test something).

**Step 12: Deployment and documentation**
- Tasks: GitHub Actions (lint, test, build images); deploy with Docker Compose on a small VPS behind HTTPS (Caddy or Nginx); basic auth or an API key on the dashboard; README (problem, architecture diagram, quickstart, screenshots, limitations); `docs/decisions.md` with ADRs; 3-5 minute demo video; optional blog post.
- Acceptance: public URL works; README quickstart works on a fresh machine.

### OPTIONAL STRETCH (only after Step 12)
gVisor runtime, multi-tenant support, anomaly detection, OpenTelemetry export, CI-triggered evals.

---

## PART L: FOLDER STRUCTURE
```
harness/
  app/
    api/            # routes, schemas
    db/             # models, session, migrations (alembic/)
    worker/         # job handlers, lifecycle, state machine
    sandbox/        # runtime interface, docker runtime
    policy/         # models, loader, evaluate()
    audit/          # event writer and schemas
    eval/           # evaluators, registry, runner
    cost/           # pricing.yaml, calculator
    llm/            # gateway wrapper
    dashboard/      # templates/, static/
  agents/
    mock_agent/     # scripted agent
    harness_sdk/    # library used inside the sandbox
    sandbox.Dockerfile
  tests/
    unit/
    integration/
    isolation/
  docs/
    decisions.md
    architecture.md
  docker-compose.yml
  .env.example
  README.md
```

---

## PART M: TESTING STRATEGY
- **Unit:** pure logic (policy evaluate, cost, evaluators, state machine).
- **Integration:** API + worker + real Postgres/Redis through Compose.
- **Isolation:** attack scenarios run inside a real sandbox container; each must be blocked.
- **Reliability:** kill the worker mid-run; run should become `failed` and be retryable.
- **Benchmarks (record results in README):** sandbox start time (target under 2s), event ingest (target 1000 events/s), 10-case eval suite (target under 30s).

---

## PART N: RISKS AND MITIGATIONS
| Risk | Mitigation |
|---|---|
| Scope too large | Follow the priority order; Steps 1-7 are a complete project on their own |
| Docker is not a perfect boundary | Document honestly; mention gVisor |
| Meaningless evals | Multiple evaluators, documented trade-offs, human spot check |
| Non-deterministic models | Log model, temperature, inputs; replay = re-run and compare |
| Event logging overhead | Buffer in sandbox, worker flushes in batches |
| Policy bypass | Authoritative enforcement in the worker, plus isolation tests |

---

## PART O: DEFINITION OF DONE (for every step)
1. Code runs from a clean checkout using documented commands.
2. Tests for the step exist and pass.
3. No secrets committed; configuration via environment variables.
4. Short note added to README or `docs/decisions.md` if a design choice was made.
5. Committed with a meaningful message.

---

## PART P: CODE QUALITY RULES
- Type hints and docstrings on public functions; small functions.
- No global mutable state; dependency injection for DB, queue, and runtime.
- Structured logging (JSON) with run id on every log line.
- Fail loudly on invalid input; never swallow exceptions silently.
- Do not claim "enterprise-grade" without evidence (tests, docs, deployment).
