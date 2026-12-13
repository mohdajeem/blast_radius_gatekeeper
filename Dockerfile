# Multi-stage zero-custody Dockerfile for CI PR Blast-Radius Gatekeeper
FROM python:3.12-slim AS builder

WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends gcc g++ git && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt

FROM python:3.12-slim AS runtime
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/* && rm -rf /wheels

COPY pyproject.toml ./pyproject.toml
COPY README.md ./README.md
COPY src ./src
COPY blast_radius_policy.yaml ./blast_radius_policy.yaml
COPY AGENTS.md ./AGENTS.md

RUN pip install --no-cache-dir --no-deps .

ENV SEMANTIC_INDEX_TESTS=1

ENTRYPOINT ["blast-radius"]
