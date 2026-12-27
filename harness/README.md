# Governed Agent Execution Harness

A self-hosted safety and control layer for AI agents. It runs agents in isolated Docker containers, enforces policy rules on every action, logs everything to an append-only audit trail, evaluates outputs, pauses risky actions for human approval, and tracks costs.

## Quickstart
```bash
cd harness
docker compose up -d
```

Local development (with Postgres & Redis running):
```bash
cd harness
alembic upgrade head
uvicorn app.api.main:create_app --factory --reload
python -m app.worker.main
```

Run tests:
```bash
pytest
```

## Architecture
- **API**: FastAPI + PostgreSQL + Redis/RQ
- **Worker**: Consumes runs, spawns sandbox containers, ingests events
- **Sandbox**: Ephemeral Docker containers with restricted network/fs/resources
- **Policy**: Declarative, versioned rules (default-deny)
- **Dashboard**: HTMX + Jinja2 (no JS build step)