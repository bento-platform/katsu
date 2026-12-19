FROM ghcr.io/bento-platform/bento_base_image:python-debian-2026.12.18.2044

LABEL org.opencontainers.image.description="Local development image for Katsu."
LABEL devcontainer.metadata='[{ \
  "remoteUser": "bento_user", \
  "customizations": { \
    "vscode": { \
      "extensions": ["ms-python.python", "eamodio.gitlens"], \
      "settings": {"workspaceFolder": "/app"} \
    } \
  } \
}]'

SHELL ["/bin/bash", "-c"]

# - Install binutils, GDAL, PROJ, and GDAL for GeoDjango
# - Install Postgres client for checking if database is ready
RUN apt-get update -y && \
    apt-get install -y binutils gdal-bin libproj-dev gdal-bin postgresql-client && \
    rm -rf /var/lib/apt/lists/*

# Backwards-compatible with old BentoV2 container layout
WORKDIR /app

COPY pyproject.toml .
COPY poetry.lock .

# Install production + development dependencies
# Without --no-root, we get errors related to the code not being copied in yet.
# But we don't want the code here, otherwise Docker cache doesn't work well.
RUN poetry config virtualenvs.create false && \
    poetry install --no-root --no-cache --no-interaction

# Create temporary directory for downloading files etc.
RUN mkdir -p /app/tmp

# Copy in entrypoint and runner so we have some place to start even if the code doesn't get mounted in
COPY entrypoint.bash .
COPY run.dev.bash .

# Tell the service that we're running a local development container
ENV BENTO_CONTAINER_LOCAL=True

ENTRYPOINT [ "bash", "./entrypoint.bash" ]
CMD [ "bash", "./run.dev.bash" ]
