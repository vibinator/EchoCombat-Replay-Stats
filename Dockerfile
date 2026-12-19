# Echo Combat Stats as one container. Built by GitHub Actions (.github/workflows/docker-image.yml) and
# published to ghcr.io for the QNAP NAS; `docker build .` works locally too. See docs/Setup.MD (QNAP).

# 1) Build the website (same files for every processor type, so it runs natively on the build machine)
FROM --platform=$BUILDPLATFORM node:24-bookworm-slim AS frontend
WORKDIR /src/app/frontend
COPY app/frontend/package.json app/frontend/package-lock.json ./
RUN npm ci
COPY app/frontend/ ./
# the site is built knowing its version (vite.config.ts): pages opened before an update notice it and reload
COPY app/backend/version.py /src/app/backend/version.py
RUN npm run build

# 2) Build the compiled replay reader (app/native, Rust) on the build machine for the processor the image is for. It only makes
# reading replays faster: if this step fails the image is built without it and Python reads them (the start-up line in the log
# says which). abi3: one file for Python 3.12 and later, made without a Python here
FROM --platform=$BUILDPLATFORM rust:1.100-slim-bookworm AS native
ARG TARGETARCH
WORKDIR /src/app/native
COPY app/native/ ./
RUN mkdir -p /out && { sh -ec ' \
    case "$TARGETARCH" in arm64) cpu=aarch64; pkg=aarch64; libc=arm64;; *) cpu=x86_64; pkg=x86-64; libc=amd64;; esac; \
    if [ "$(uname -m)" != "$cpu" ]; then \
      apt-get update; \
      apt-get install -y --no-install-recommends "gcc-$pkg-linux-gnu" "libc6-dev-$libc-cross"; \
      export "CARGO_TARGET_$(echo $cpu | tr a-z A-Z)_UNKNOWN_LINUX_GNU_LINKER=$cpu-linux-gnu-gcc"; \
    fi; \
    rustup target add "$cpu-unknown-linux-gnu"; \
    PYO3_NO_PYTHON=1 cargo build --release --locked --target "$cpu-unknown-linux-gnu"; \
    cp "target/$cpu-unknown-linux-gnu/release/libechostats_native.so" /out/echostats_native.abi3.so \
  ' || echo "WARNING: the compiled replay reader was not built; this image reads replays with Python"; }

# 3) Python server + built website
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ECHOVR_DATA_DIR=/data \
    ECHOVR_REPLAY_SOURCE=/replays
WORKDIR /srv/echovr
COPY app/backend/requirements.txt app/backend/requirements.txt
RUN pip install --no-cache-dir -r app/backend/requirements.txt
COPY app/ app/
# compiled once here: with PYTHONDONTWRITEBYTECODE every start compiled the site's code again (seconds on the NAS)
RUN python -m compileall -q app
COPY --from=frontend /src/app/frontend/dist app/frontend/dist
COPY --from=native /out/ /usr/local/lib/python3.12/site-packages/

EXPOSE 8000
# The check starts a Python every minute: a bare one with a plain socket (0.08 s on the dev PC), not urllib (0.2 s: it loads
# the TLS and site packages for one local request); no shell in between (2026-11-30)
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
  CMD ["python", "-I", "-S", "-c", "import socket;s=socket.create_connection(('127.0.0.1',8000),5);s.settimeout(5);s.sendall(b'GET /api/health HTTP/1.0\\r\\n\\r\\n');assert b' 200 ' in s.recv(64)"]
CMD ["python", "-m", "uvicorn", "backend.main:app", "--app-dir", "app", "--host", "0.0.0.0", "--port", "8000"]
