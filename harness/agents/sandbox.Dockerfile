FROM python:3.11-slim
WORKDIR /app
# harness_sdk and mock_agent will be copied in later steps
RUN useradd -m -u 1000 sandbox
USER sandbox