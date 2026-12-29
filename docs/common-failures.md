<!--
Project:   dfe-docker
File:      docs/common-failures.md
Purpose:   Failures the Compose stack shows most often, by symptom
Language:  Markdown

License:   BUSL-1.1
Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Common failures

Each section is one symptom and what causes it. If none matches, read the stack's state first: [troubleshooting](troubleshooting.md). The open problems with symptoms that mislead are in [known issues](known-issues.md).

## A service is unhealthy but the data is landing

Symptom: `docker compose ps` shows a DFE service unhealthy or perpetually starting, `docker inspect` reports `Health check exceeded timeout` and yet events are flowing through that very service. Curl its port from inside the container and the connection is *accepted* instantly and then never answered: not refused, not reset, just silent. `/livez` and `/metrics` behave the same way, which rules out the readiness logic.

That is Tokio worker-thread starvation, caused by the CPU ceiling. `available_parallelism()` reads the cgroup quota and floors it, so a ceiling under 2.0 gives the service one worker thread and a Kafka loop holding that thread leaves the HTTP server task unscheduled.

```bash
docker inspect --format '{{.HostConfig.NanoCpus}}' dfe-archiver   # 1500000000 = 1.5
```

Put `DFE_SERVICE_CPUS` back to 2.0 or above and recreate the service. To confirm the diagnosis without touching the ceiling, set `TOKIO_WORKER_THREADS=4` in `env/<service>.env` and recreate. If it answers, it was starvation and not a shortage of CPU.

`make check-compose` rejects a ceiling under 2.0 on any service whose healthcheck asks `/livez` or `/readyz`. `make up` and `make ci` don't run it, so run it after changing `DFE_SERVICE_CPUS`.

## The self test fails on the console login

`make post` logs in as `admin` with `DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD` from `env/engine.env`, the same value `make creds` prints. A 401 here means the running engine holds a different password from the one in `env/engine.env`: a rotation applied to the store alone, say. Pass the current one on the command line, since the shell environment beats `env/engine.env`:

```bash
DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD='the rotated password' make post
```

## The self test fails on self-telemetry

On a profile running the collector, `make post` claims the `dfe.otel_*` tables have rows newer than five minutes. Two distinct failures:

**"no dfe table could be read"** means nothing could read the otel tables. dfe-engine creates them from dfe-schemas at startup and the collector runs with `create_schema: false`, so read the engine's health first, then whether the collector reaches ClickHouse:

```bash
docker compose logs otel-collector
docker compose exec clickhouse sh -c 'clickhouse-client --password "$CLICKHOUSE_PASSWORD" --query "SHOW TABLES FROM dfe LIKE '"'"'otel%'"'"'"'
```

**"no rows newer than"** means the tables exist and nothing is arriving, so nothing is exporting. Check that the endpoint reached the containers and that the engine is on the OTel backend:

```bash
docker compose exec dfe-engine printenv OTEL_EXPORTER_OTLP_ENDPOINT
docker compose logs dfe-engine | grep "Metrics initialized"
```

`backend=prometheus` on that last line means it is not pushing. Drop the `DFE_ENGINE_API_METRICS_BACKEND` line from `env/engine.env`, then `make up`.

Every DFE app the profile runs should appear. A service that is running but missing from the results IS a fault. The Rust services push whenever their `OTEL_EXPORTER_OTLP_ENDPOINT` is set, so check that env on the absent container the same way. Which components push and since when is in [observability.md](observability.md).

## The browser warns about the console's certificate

Symptom: https://localhost:3000 stops at a certificate warning, or `curl` says `unable to get local issuer certificate`.

The certificate was minted by this checkout, so only its own `ca.crt` vouches for it. Trust `certs/ca.crt` once in the browser, as [console TLS](configuration.md#console-tls) says, or pass it to a tool: `curl --cacert certs/ca.crt https://localhost:3000/login`. A start that finds `console.crt` and `console.key` in `DFE_PROXY_CERT_DIR` mints nothing, so a pair copied there from a CA your machines already trust needs no step. `DFE_PROXY_TLS=false` serves plain http.

A client limited to TLS 1.2 fails the handshake outright, because both proxies and the oauth2-proxy gates serve TLS 1.3 only.

## `overlaps Docker network` on a second stack

Symptom: a second stack on the same Docker host stops at `DFE_NETWORK_SUBNET='10.207.0.0/24' overlaps Docker network`.

Console TLS pins each stack's network to `DFE_NETWORK_SUBNET`, so two stacks can't share the default. Give the second a free private /24 in `.env`, such as `DFE_NETWORK_SUBNET=10.208.0.0/24`.

## `port is already allocated`

Usually something holding the broker's host port `19092`. The broker's in-network
listener `9092` is not published, so a Kafka on the host's `9092` is not the cause.
The stack and the e2e harness reach the broker over the Docker network alias
`kafka:9092`, so any free host port works:

```bash
make test-e2e KAFKA_PLAINTEXT_HOST_PORT=29192
```

Note the argument position: if that key is live in your `.env`, the `VAR=x make ...` form will not take. See the [shadowing issue](known-issues.md#env-shadows-command-line-environment-variables-through-make).

The gRPC-only tests need no broker at all:

```bash
make test-e2e E2E_TESTS="simple-receiver-to-loader-grpc rules-and-hunts"
```

Check for a stray container from a previous profile before assuming the port belongs to something else.

## Compose will not start: `is missing a value`

The stack is unpinned. Image versions come from the DFE stack SSoT, not from defaults, so there is no silent `latest` fallback:

```bash
make stack VERSION=X.Y.Z
```

`make check-hardfail` asserts this property holds. It runs compose with nothing set and needs it to fail for the right reason, then reads the image references in the compose files, Dockerfiles, `Makefile`, Python constants and the pages' shell blocks and needs each pinned to a digest or a mandatory `${VAR:?}`, because compose aborts on the first missing variable and that run alone would miss a second.

## `PyYAML is not installed in this interpreter`

The e2e harness declares PyYAML and Playwright inline (PEP 723), locked in `scripts/test_e2e.py.lock`. `make test-e2e` runs it through uv, which installs them. A bare `python3 scripts/test_e2e.py` skips that step:

```bash
make test-e2e
uv run --locked --script scripts/test_e2e.py   # the same, without make
```

`The lockfile at uv.lock needs to be updated` from either means a pin in the script moved without its lock: run `uv lock --script scripts/test_e2e.py` and commit both.

The power-on self test (`scripts/post.py`) has no such dependency: it is stdlib-only and works on a bare machine.
