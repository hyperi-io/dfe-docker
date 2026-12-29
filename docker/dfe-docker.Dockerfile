# Project:   dfe-docker
# File:      docker/dfe-docker.Dockerfile
# Purpose:   The dfe-docker image: sets up a folder a plain `docker compose up -d` runs the DFE stack from
# Language:  Dockerfile
#
# License:   BUSL-1.1
# Copyright: (c) 2026 HYPERI PTY LIMITED

# Repo root is the context, so .dockerignore sets the contents
ARG BASE_IMAGE=ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
# This pin also picks the Python patch release and its OpenSSL
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9
ARG PYTHON_VERSION=3.15
# Docker CLI and compose are static, so no Alpine userland ships
ARG DOCKER_CLI_IMAGE=docker:29.10.2-cli@sha256:cc8dfc3346c62e18fef4a763004e6a4a09edbe23c2796b5a531bc416fea27439
# Same oras and cosign digests as stack.py and _registry.py
ARG ORAS_IMAGE=ghcr.io/oras-project/oras:v1.4.0@sha256:5fabb4e523de1781443c227fca62782a51aeacd044413c07f54dc64935d7f013
ARG COSIGN_IMAGE=gcr.io/projectsigstore/cosign:v3.1.6@sha256:7d08ec40d6f6fd9ced81a498c367ee6d4dd90d73218f58a791f78661bdbef769

FROM ${UV_IMAGE} AS uv
FROM ${DOCKER_CLI_IMAGE} AS docker-cli
FROM ${ORAS_IMAGE} AS oras
FROM ${COSIGN_IMAGE} AS cosign

# uv's Python, and a venv holding PyYAML for the demo's helpers
FROM ${BASE_IMAGE} AS python
ARG PYTHON_VERSION
# Unpinned: the archive drops superseded versions (hadolint DL3008)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_LINK_MODE=copy
COPY docker/dfe-docker.requirements.txt /tmp/requirements.txt
# Wheels with pinned hashes. The image installs nothing at run time, so pip goes
RUN --mount=type=cache,target=/root/.cache/uv \
    uv python install --no-bin "${PYTHON_VERSION}" \
    && uv venv --python "${PYTHON_VERSION}" /opt/venv \
    && uv pip install --python /opt/venv/bin/python --no-build --require-hashes -r /tmp/requirements.txt \
    && rm -rf /opt/python/*/lib/python*/site-packages/pip* /opt/python/*/lib/python*/ensurepip /opt/python/*/bin/pip*

FROM ${BASE_IMAGE}

# git for the generator, make for the chain, openssl for certs, ca-certificates for TLS from Python, oras and cosign
# Unpinned: the archive drops superseded versions (hadolint DL3008)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git make openssl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=python /opt/python /opt/python
COPY --from=python /opt/venv /opt/venv
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker-cli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
COPY --from=oras /bin/oras /usr/local/bin/oras
COPY --from=cosign /ko-app/cosign /usr/local/bin/cosign

ENV LANG=C.UTF-8 \
    PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /opt/dfe-docker
COPY . .

# `latest` resolves at init, a release build passes its stack
ARG STACK=latest
# The demo's replay script, refused unless its tag is the commit the pinned image was built from
RUN pin="$(python3 scripts/stack.py --print DFE_TRANSFORM_ELASTIC_VERSION "${STACK}")" \
    && DFE_TRANSFORM_ELASTIC_VERSION="$pin" python3 scripts/demo_seed.py bake --generator scripts/replay_syslog.py \
    && python3 scripts/stack.py --verify-source DFE_TRANSFORM_ELASTIC_VERSION "$pin" "demo-generator/dfe-transform-elastic-${pin%@*}" \
    && rm -rf demo-generator/*/.git .tmp
ARG VERSION=dev
# Image init's printed commands use, so tag installs keep it
ARG IMAGE=ghcr.io/hyperi-io/dfe-docker
ENV DFE_DOCKER_IMAGE=${IMAGE} \
    DFE_DOCKER_STACK=${STACK} \
    DFE_DOCKER_VERSION=${VERSION}

LABEL org.opencontainers.image.description="Sets up a folder that runs the DFE stack with docker compose" \
      org.opencontainers.image.licenses="BUSL-1.1" \
      org.opencontainers.image.source="https://github.com/hyperi-io/dfe-docker" \
      org.opencontainers.image.title="dfe-docker" \
      org.opencontainers.image.version="${VERSION}"

# No USER: root first, to write files as the folder's owner
ENTRYPOINT ["python3", "/opt/dfe-docker/scripts/installer.py"]
CMD ["--help"]
