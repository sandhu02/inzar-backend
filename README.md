# Inzar Backend

Inzar is a crowdsourced, real-time local incident reporting platform backend built with FastAPI, PostgreSQL/PostGIS, and SQLAlchemy 2.0.

## Overview
Inzar enables community-driven incident reporting with map-first discovery, multi-stage review pipelines, privacy-preserving fuzzed public locations, and real-time localized push alerts.

## Requirements
- Python 3.12+ (managed with `uv`)
- A Neon project (PostgreSQL with PostGIS) and the Neon CLI (`npm i -g neon@latest`)
- Docker & Docker Compose (optional, to run the API and worker in containers)

## Setup & Installation

1. **Clone repository and configure environment:**
   ```bash
   cp .env.example .env
   ```

2. **Install dependencies:**
   ```bash
   uv sync --extra dev
   ```

3. **Connect to Neon** (project `curly-lab-70654836`; branches `production`, `dev`, `test`):
   ```bash
   neon login
   neon init -y --agent claude-code --org-id org-autumn-voice-08922898 --project-id curly-lab-70654836 --no-config
   neon checkout dev          # writes DATABASE_URL / DATABASE_URL_UNPOOLED for "dev" into .env
   ```
   Then set `TEST_DATABASE_URL` in `.env` to the `test` branch (`neon connection-string test`).
   Neon's `postgresql://...?sslmode=require` URLs are accepted as-is.

4. **Apply database migrations** (dev branch, then the test branch):
   ```bash
   uv run alembic upgrade head
   DATABASE_URL_DIRECT="$(neon connection-string test)" uv run alembic upgrade head
   ```

5. **Start development API server:**
   ```bash
   uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
   ```

6. **Start background job worker:**
   ```bash
   uv run python -m app.jobs.worker
   ```

## Testing & Quality Gates

Run all quality checks:
```bash
# Linting & Formatting
uv run ruff check .
uv run ruff format --check .

# Type checking
uv run mypy app

# Unit & Integration Tests
uv run pytest -q --cov=app
```

## Documentation
- [Flutter Frontend Integration Guide](docs/FLUTTER_INTEGRATION_GUIDE.md): Complete guide for mobile developers (Dart models, Dio client with token refresh, Cloudinary direct upload, map queries, FCM push, error handling).
- [API Reference](docs/API.md): Endpoint catalog and request/response envelopes.
- [Architecture & Design](docs/ARCHITECTURE.md): Modular monolith boundaries, PostGIS spatial queries, and PostgreSQL SKIP LOCKED queue mechanics.
- [Deployment Guide](docs/DEPLOYMENT.md): Step-by-step Neon PostgreSQL 16 and Render deployment instructions.

## API Documentation
Once running, OpenAPI interactive documentation is available at:
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`
- OpenAPI JSON: `http://localhost:8000/openapi.json`


