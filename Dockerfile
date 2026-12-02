# ---------------------------------------------------------------------------
# ConnectHub API image (Phase 8). ONE image, run as several services by
# docker-compose.yml: migrate, storage-setup, api (x2), worker.
# Built from Momentum's; the differences are explained in docs/PHASE_8_SUMMARY.md.
# ---------------------------------------------------------------------------
FROM python:3.15-slim

# No .pyc files; logs go straight to `docker logs` (no buffering).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies FIRST, in their own layer: a code change doesn't reinstall them.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Never run as root inside the container.
RUN useradd --create-home --uid 1000 connecthub

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini .
COPY scripts ./scripts

USER connecthub
EXPOSE 8006

# The default command is the API: ONE Uvicorn process per container. Compose
# runs two containers (replicas) behind nginx instead of `--workers 2` in one:
# a deploy can then restart them one at a time, and Prometheus sees each one.
#
#   exec                          Uvicorn becomes PID 1 and gets Docker's SIGTERM
#   --proxy-headers               the client's IP from nginx's X-Forwarded-For
#   --forwarded-allow-ips '*'     ...trusted from any address: ONLY safe because the
#                                 API has no published port (nginx is the only way in)
#   --timeout-graceful-shutdown   requests in flight get 10 s after SIGTERM
#   --timeout-keep-alive 75       longer than nginx's keepalive_timeout (60 s): the
#                                 proxy must close idle connections first (Momentum's
#                                 keep-alive race, measured there)
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 8006 --proxy-headers --forwarded-allow-ips '*' --timeout-graceful-shutdown 10 --timeout-keep-alive 75"]
