# Architecture Decision Records

## ADR-001: Synchronous SQLAlchemy 2.x Across API and Worker
- **Status:** Accepted (Phase 1, Step 3)
- **Context:** The spec warns against mixing sync and async DB code (Part K, Step 3). RQ workers and Alembic run synchronously, while FastAPI supports synchronous `def` endpoints in its worker threadpool.
- **Decision:** Use synchronous SQLAlchemy 2.x (`psycopg` v3 driver) across `app/db`, `app/api`, `app/worker`, and Alembic.
- **Consequences:** One shared `Session` interface everywhere with no async/sync mismatch bugs; easy migration to async later only if concurrency bottlenecks appear.

## ADR-002: PostgreSQL Native Types With SQLite Test Variants
- **Status:** Accepted (Phase 1, Step 3)
- **Context:** Production uses PostgreSQL 16 (`JSONB`, `UUID`, `BIGSERIAL`, `NUMERIC(10,6)`), while fast unit and API tests benefit from running without requiring a live Docker daemon.
- **Decision:** Define portable SQLAlchemy types with PostgreSQL variants (`JSON().with_variant(JSONB(), "postgresql")`, `BigInteger().with_variant(Integer(), "sqlite")`, `Uuid(as_uuid=True)`), and allow pointing `TEST_DATABASE_URL` at PostgreSQL for full integration runs.
- **Consequences:** Alembic emits native PostgreSQL DDL in Postgres environments while unit/API tests and migration round-trip tests pass offline in one `pytest` command.

## ADR-003: Nullable `agents.policy_id` During Phase 1
- **Status:** Accepted (Phase 1, Step 3)
- **Context:** The policy engine (`POST /policies` and validation) is scheduled for Phase 2 (Step 6), while `POST /runs` and agent registration are needed in Phase 1 (Steps 3–5).
- **Decision:** Keep the `agents.policy_id -> policies.id` foreign key in place from Step 3, but allow `policy_id` to be nullable until Phase 2 enforces policy attachment.
- **Consequences:** Phase 1 runs can be submitted and tested cleanly without prematurely implementing Phase 2 policy parsing.

## ADR-004: Injectable `RunQueue`, Commit-Before-Enqueue, and Startup Crash Recovery
- **Status:** Accepted (Phase 1, Step 4)
- **Context:** `POST /runs` must schedule jobs on Redis/RQ without racing the worker or leaving orphaned `pending` rows on queue outages, and a crashed worker must not leave runs permanently stuck in `running`.
- **Decision:** Define a `RunQueue` protocol injected via `create_app()` (backed by `RQRunQueue` in production); commit the `pending` run row before enqueueing and mark the run `failed` (`503`) if enqueueing fails; on worker startup, automatically transition any stale `running` runs to `failed` with a `run_lifecycle` audit event.
- **Consequences:** API and worker tests run deterministically without a live Redis server while Docker Compose runs real Redis/RQ with safe crash recovery.

## ADR-005: Docker Sandbox Security Boundaries and Event Validation
- **Status:** Accepted (Phase 1, Step 5)
- **Context:** Untrusted agents run inside ephemeral containers and emit JSONL events over a mounted per-run directory. Plain Docker shares the host kernel (Spec Part F4).
- **Decision:** Enforce non-root execution (`1000:1000`), `network_mode="none"`, `read_only=True` root FS with a `noexec,nosuid` `/tmp` tmpfs, `cap_drop=["ALL"]`, `no-new-privileges`, memory/CPU/PID limits, wall-clock timeout kills, and guaranteed container removal in `DockerRuntime` behind the swappable `SandboxRuntime` protocol. Validate every ingested JSONL event against strict Pydantic v2 schemas (`extra="forbid"`) on the trusted worker side.
- **Consequences:** Plain Docker reduces blast radius for MVP development while remaining honest about shared-kernel limits; a stronger runtime such as gVisor (`runsc`) can be swapped in behind `SandboxRuntime` without changing worker or API code.

## ADR-006: Pure Policy Engine and Immutable Auto-Incremented Versions
- **Status:** Accepted (Phase 2, Step 6)
- **Context:** Policies must be versioned, immutable, default-deny, easy to unit-test, and accepted in either YAML or JSON format (Spec Part E).
- **Decision:** Keep `app/policy/` completely free of DB/HTTP imports (`evaluate(policy, action) -> Decision` is pure logic), validate all documents with strict Pydantic v2 (`extra="forbid"`), and auto-increment `version` per policy `name` on `POST /policies` without ever mutating prior versions.
- **Consequences:** Audit logs referencing `policy@vN` always map to an immutable rule snapshot, and both JSON and YAML uploads share the exact same validation path.

## ADR-007: Dual-Layer Policy Enforcement (SDK Pre-Check + Worker Authority)
- **Status:** Accepted (Phase 2, Step 7)
- **Context:** Deny-listed tools must never execute inside the sandbox, yet the sandbox is untrusted and cannot be the sole enforcement point (Spec Part B5 rule 3 & Part K Step 7).
- **Decision:** Mount an immutable policy snapshot read-only at `/run_policy/policy.json` so `harness_sdk` blocks denied/approval-gated actions before calling any tool executor, and re-evaluate every ingested action authoritatively on the trusted worker, emitting a `policy_check` event for every decision, flagging SDK discrepancies as violations, and aborting runs (`policy_denied` / `limit_exceeded`) per `POLICY_ABORT_ON_DENY`.
- **Consequences:** Well-behaved agents never execute denied tools, and any tampered agent that bypasses the SDK is caught on the trusted side, recorded in the audit log, and aborted.

## ADR-008: Sandboxed `python_assert` and LLM-as-Judge Safeguards
- **Status:** Accepted (Phase 3, Step 8)
- **Context:** Evaluation suites may execute user-supplied Python predicates (`python_assert`) and LLM-based rubric scoring (`llm_judge`), which introduce code-execution risk and scoring variance (Spec Part H1 & H3).
- **Decision:** Never run `python_assert` inside the API or worker process; launch `agents/eval_assert/main.py` inside an isolated `SandboxRuntime` container with restricted builtins, no network, and a short timeout. For `llm_judge`, enforce a fixed prompt template, `temperature=0.0`, strict JSON parsing with range checks, and graceful fallback to `score=0.0` with an error reason on parse or gateway failures.
- **Consequences:** Untrusted eval code cannot escape into the control plane. Because LLM judges exhibit known biases (verbosity, position, and self-preference bias), pair `llm_judge` with deterministic evaluators (`contains`, `exact_match`, `policy_clean`) and perform periodic human spot-checks.

## ADR-009: File-Channel Human Approval Gates With Bounded Wait Timeouts
- **Status:** Accepted (Phase 3, Step 9)
- **Context:** Sandboxed agents have no database or network access (Spec Part B5), yet must pause on `requires_approval` tools until a human operator approves or rejects via `POST /runs/{id}/approve`, without risking deadlocks or leaked containers.
- **Decision:** Use atomic request/response JSON files (`approval_request_<id>.json` / `approval_response_<id>.json`) inside the mounted per-run events directory. The trusted worker monitors requests concurrently with container execution, authoritatively re-evaluates policy, records `approvals` rows and `awaiting_approval` state, polls PostgreSQL up to `APPROVAL_TIMEOUT_S` (default 600s), and auto-rejects + kills/cleans up the container on rejection or timeout. Active sandbox wall-clock timeout pauses while awaiting human input.
- **Consequences:** Zero DB credentials inside sandboxes, no deadlocks, guaranteed container cleanup, and a complete audit timeline (`policy_check` → `awaiting_approval` → `human_decision` → `running`/`failed`).
