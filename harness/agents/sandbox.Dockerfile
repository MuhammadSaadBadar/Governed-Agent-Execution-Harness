FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

COPY harness_sdk ./harness_sdk
COPY mock_agent ./mock_agent
COPY eval_assert ./eval_assert

RUN useradd -m -u 1000 sandbox
USER sandbox

CMD ["python", "/app/mock_agent/main.py"]
