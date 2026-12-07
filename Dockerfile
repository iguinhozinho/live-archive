FROM node:24-alpine AS dashboard-ui

WORKDIR /ui

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/index.html frontend/vite.config.js ./
COPY frontend/src/main.jsx frontend/src/status_labels.js frontend/src/style.css ./src/
RUN npm run build


FROM python:3.11-slim

ARG RCLONE_VERSION=1.76.0
ARG RCLONE_AMD64_SHA256=b00f00b3266c3764413afe599d3ec316f6f43b3e0ea8a0bc1d186d2133e46df7
ARG RCLONE_ARM64_SHA256=ee169016675e23a69d77240565133ff7dbc9b33d16fa8f7053d4af39f1eaeb78

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ffmpeg curl ca-certificates unzip \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /data/cookies /data/downloads /data/logs /data/sessions /tmp/ipc

RUN set -eu; \
    target_arch="$(dpkg --print-architecture)"; \
    case "${target_arch}" in \
      amd64) rclone_arch=amd64; rclone_sha256="${RCLONE_AMD64_SHA256}" ;; \
      arm64) rclone_arch=arm64; rclone_sha256="${RCLONE_ARM64_SHA256}" ;; \
      *) echo "Unsupported Docker architecture for rclone: ${target_arch}" >&2; exit 1 ;; \
    esac; \
    archive="rclone-v${RCLONE_VERSION}-linux-${rclone_arch}.zip"; \
    curl --fail --location --silent --show-error \
      "https://downloads.rclone.org/v${RCLONE_VERSION}/${archive}" \
      --output "/tmp/${archive}"; \
    echo "${rclone_sha256}  /tmp/${archive}" | sha256sum --check --status; \
    unzip -q "/tmp/${archive}" -d /tmp/rclone; \
    install -m 0755 "/tmp/rclone/rclone-v${RCLONE_VERSION}-linux-${rclone_arch}/rclone" /usr/local/bin/rclone; \
    rm -rf /tmp/rclone "/tmp/${archive}"

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /app/requirements.txt

COPY README.md docker-compose.yml safe-deploy.sh install-ttyd.sh Dockerfile /app/
COPY src/live_archive /app/src/live_archive
ENV PYTHONPATH=/app/src
COPY deploy/systemd/ttyd.service /app/deploy/systemd/ttyd.service
COPY tests/*.py /app/tests/
COPY frontend/package.json /app/frontend/package.json

# Os assets compilados ficam separados do codigo Python.
COPY --from=dashboard-ui /ui/dist /opt/live-archive-dashboard
ENV DASHBOARD_STATIC_DIR=/opt/live-archive-dashboard

# Run the Python services as the same unprivileged UID used by the VPS data
# directory. Secrets remain readable only by this service account.
RUN addgroup --gid 1000 app \
    && adduser --uid 1000 --gid 1000 --disabled-password --gecos "" app \
    && chown -R app:app /app /data /tmp/ipc /opt/live-archive-dashboard \
    && chmod -R a-w /app /opt/live-archive-dashboard
USER app

CMD ["python", "-m", "live_archive.main"]
