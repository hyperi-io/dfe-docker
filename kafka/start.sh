#!/usr/bin/env bash
#
# Project:   dfe-docker
# File:      kafka/start.sh
# Purpose:   Start Apache Kafka from KAFKA_* variables on Strimzi's image
#
# License:   BUSL-1.1
# Copyright: (c) 2026 HYPERI PTY LIMITED
#
# Bash because the broker image carries no Python.

set -euo pipefail

readonly KAFKA=/opt/kafka
# Root owns the image's config directory and the broker runs as uid 1000.
readonly CONFIG=/tmp/kafka-config

die() { echo "kafka/start.sh: ERROR: $*" >&2; exit 1; }

main() {
    local result
    [[ -w /var/lib/kafka/data ]] || die "uid $(id -u) cannot write /var/lib/kafka/data"
    # The image sets these for Strimzi's scripts, and setup would write them to server.properties.
    unset KAFKA_HOME KAFKA_EXPORTER_HOME
    mkdir -p "${CONFIG}"
    # Kafka's setup class writes server.properties, then formats a new volume and exits 1 on a formatted one.
    if ! result="$("${KAFKA}/bin/kafka-run-class.sh" kafka.docker.KafkaDockerWrapper setup \
        --default-configs-dir "${KAFKA}/config" \
        --mounted-configs-dir /mnt/shared/config \
        --final-configs-dir "${CONFIG}" 2>&1)"; then
        # Only this volume, formatted for this cluster, may fail setup and still start.
        if [[ "${result}" != *"Log directory /var/lib/kafka/data is already formatted."* ]] ||
            ! grep -qsFx "cluster.id=${CLUSTER_ID:-}" /var/lib/kafka/data/meta.properties; then
            die "${result}"
        fi
    fi
    export KAFKA_LOG4J_OPTS="${KAFKA_LOG4J_OPTS:--Dlog4j2.configurationFile=${CONFIG}/log4j2.yaml}"
    exec "${KAFKA}/bin/kafka-server-start.sh" "${CONFIG}/server.properties" "$@"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
fi
