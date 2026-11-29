FROM python:3.11-slim AS builder

WORKDIR /app

# Install build dependencies only in the builder stage so compilers do not ship in runtime
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


FROM python:3.11-slim

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Runtime shared library for psycopg2 (no compilers or dev headers)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

# Run the application as an unprivileged user
RUN groupadd --system appuser \
    && useradd --system --gid appuser --home /app --shell /usr/sbin/nologin appuser

COPY --from=builder /opt/venv /opt/venv
COPY --chown=appuser:appuser . .

RUN mkdir -p /app/uploads && chown -R appuser:appuser /app/uploads

USER appuser

# Expose the port FastAPI will run on
EXPOSE 8000

# Start command: apply Alembic migrations (and Postgres RLS) once, then launch
# gunicorn with uvicorn workers.
#
# Forwarded-header trust is restricted to loopback deliberately rather than '*'
# or uvicorn's default: always_trust makes ProxyHeadersMiddleware copy the
# left-most X-Forwarded-For entry (client-controlled) into scope["client"].
# The app resolves the real client itself via dependencies.get_client_key and
# TRUSTED_PROXY_COUNT (+ optional PROXY_ORIGIN_SECRET), so keeping the server
# layer loopback-only preserves scope["client"] as the true transport peer for
# routed traffic while trusting a same-host local proxy.
CMD ["sh", "-c", "python run_migrations.py && gunicorn -w ${WEB_CONCURRENCY:-2} -k uvicorn.workers.UvicornWorker main:app --bind 0.0.0.0:${PORT:-8000} --forwarded-allow-ips=127.0.0.1,::1"]
