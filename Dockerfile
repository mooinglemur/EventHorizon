# EventHorizon Discord bot.
#
# Persistent state (the auto-generated Fernet encryption key) lives under /data; durable data lives
# in Postgres. Mount a single volume at /data; everything else is passed in via environment vars.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    EVENTHORIZON_DATA_DIR=/data

WORKDIR /app

# Install the package (deps resolve from pyproject). Copy metadata + sources together since the
# setuptools build reads README.md and LICENSE referenced by pyproject.toml.
COPY pyproject.toml README.md LICENSE ./
COPY eventhorizon ./eventhorizon
RUN pip install .

# System packages: gosu (entrypoint drops root -> eventhorizon), libopus0 (Opus codec that
# discord.py loads via ctypes for actual voice audio; PyNaCl/davey come from the [voice] extra).
# Create the unprivileged runtime user and pre-create the data mount owned by it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends gosu libopus0 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --create-home --home-dir /home/eventhorizon eventhorizon \
    && mkdir -p /data \
    && chown -R eventhorizon:eventhorizon /app /data

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

VOLUME ["/data"]

# Entrypoint runs as root ONLY to chown the /data bind mount, then execs as `eventhorizon` (gosu).
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-m", "eventhorizon"]
