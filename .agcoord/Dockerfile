FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
        bubblewrap \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --uid 1000 --user-group --create-home --shell /bin/bash runner \
    && install -d -o runner -g runner /workspace /opt/venv

ENV VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

USER runner
RUN python3 -m venv /opt/venv

# Copy only pyproject.toml (never the full repository) so the toolchain layer
# stays minimal and only rebuilds when dependencies change.
COPY --chown=runner:runner pyproject.toml /tmp/pyproject.toml
RUN python -c 'import subprocess, sys, tomllib; data = tomllib.load(open("/tmp/pyproject.toml", "rb")); deps = [*data["project"]["dependencies"], *data["project"]["optional-dependencies"]["dev"], "pytest==9.2.0"]; subprocess.check_call([sys.executable, "-m", "pip", "install", "--no-cache-dir", *deps])' \
    && rm /tmp/pyproject.toml

WORKDIR /workspace
