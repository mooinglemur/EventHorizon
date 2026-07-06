# EventHorizon Discord bot.
#
# Persistent state (the sqlite DB and the auto-generated encryption key) lives under /data.
# Mount a single volume there; everything else is passed in via environment variables.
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

# Run as an unprivileged user and pre-create the data mount owned by it.
RUN useradd --system --uid 10001 --create-home --home-dir /home/eventhorizon eventhorizon \
    && mkdir -p /data \
    && chown -R eventhorizon:eventhorizon /app /data
USER eventhorizon

VOLUME ["/data"]

CMD ["python", "-m", "eventhorizon"]
