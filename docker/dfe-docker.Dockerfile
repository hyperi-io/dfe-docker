# Project:   dfe-docker
# File:      docker/dfe-docker.Dockerfile
# Purpose:   The dfe-docker image: sets up a folder a plain `docker compose up -d` runs the DFE stack from
# Language:  Dockerfile
#
# License:   BUSL-1.1
# Copyright: (c) 2026 HYPERI PTY LIMITED

# Repo root is the context, so .dockerignore sets the contents
ARG BASE_IMAGE=python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
# Docker CLI and compose are static, so no Alpine userland ships
ARG DOCKER_CLI_IMAGE=docker:29.10.2-cli@sha256:cc8dfc3346c62e18fef4a763004e6a4a09edbe23c2796b5a531bc416fea27439
# Same oras and cosign digests as stack.py and _registry.py
ARG ORAS_IMAGE=ghcr.io/oras-project/oras:v1.4.0@sha256:5fabb4e523de1781443c227fca62782a51aeacd044413c07f54dc64935d7f013
ARG COSIGN_IMAGE=gcr.io/projectsigstore/cosign:v3.1.6@sha256:7d08ec40d6f6fd9ced81a498c367ee6d4dd90d73218f58a791f78661bdbef769

FROM ${DOCKER_CLI_IMAGE} AS docker-cli
FROM ${ORAS_IMAGE} AS oras
FROM ${COSIGN_IMAGE} AS cosign

FROM ${BASE_IMAGE}

# git for the generator, make for the chain, openssl for certs
RUN apt-get update \
    # Unpinned: trixie drops superseded versions (hadolint DL3008)
    && apt-get install -y --no-install-recommends git make openssl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker-cli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
COPY --from=oras /bin/oras /usr/local/bin/oras
COPY --from=cosign /ko-app/cosign /usr/local/bin/cosign

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# PyYAML for the demo's helpers, from wheels with pinned hashes
COPY docker/dfe-docker.requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --root-user-action=ignore --only-binary=:all: --require-hashes -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

WORKDIR /opt/dfe-docker
COPY . .

# `latest` resolves at init, a release build passes its stack
ARG STACK=latest
# The demo's replay script at this stack's transform tag. An init on another stack fetches its own from GitHub
RUN DFE_TRANSFORM_ELASTIC_VERSION="$(python3 scripts/stack.py --print DFE_TRANSFORM_ELASTIC_VERSION "${STACK}")" \
    && export DFE_TRANSFORM_ELASTIC_VERSION \
    && python3 scripts/demo_seed.py bake --generator scripts/replay_syslog.py \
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
