<!--
Project:   dfe-docker
File:      examples/README.md
Purpose:   Hand-fed data for a local stack, one directory per common source
Language:  Markdown

License:   BUSL-1.1
Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Feeding a local stack by hand

Each directory here gets one common source into a local DFE and shows you the rows. The rows shown are what a fresh stack returned.

| Example | What goes in | How it arrives |
|---------|--------------|----------------|
| [syslog](syslog/README.md) | Lines from `logger` and netcat | Syslog over TCP and UDP |
| [beats](beats/README.md) | An nginx access log | Filebeat, shipping Lumberjack to dfe-receiver |
| [aws](aws/README.md) | CloudTrail and CloudWatch Logs | dfe-fetcher polling your AWS account |
| [otlp](otlp/README.md) | A JSON app log | An OpenTelemetry Collector exporting OTLP/HTTP |
| [fluent-bit](fluent-bit/README.md) | A JSON app log | Fluent Bit's `forward` output |
| [entra](entra/README.md) | Entra ID directory audit logs | dfe-fetcher polling Microsoft Graph |
| [`make demo`](../docs/evaluating.md#raw-syslog-parsed-per-device) | Cisco ASA and FortiGate firewall logs | Raw syslog, parsed per device |

## Before any of them

The Beats and AWS examples and `make demo` parse with dfe-transform-elastic, so run the `single` profile. The rest work on any profile. [evaluating.md](../docs/evaluating.md) covers what each of these does, and `make up` ends with the self test, where `PASS` means data moves.

```bash
make init
make stack VERSION=X.Y.Z
echo 'DFE_PROFILE=single' >> .env
make up
```

Every example defines its source with the `dfe` CLI inside the engine container. Wrap it once per shell and log in as `admin`. It answers `You are now logged in as admin`, and the login lasts until the engine container is recreated. The CLI would otherwise read the engine's `DFE_ENGINE_PROFILE` as the name of a saved login, so the wrapper clears it.

```bash
dfe() { docker exec -e DFE_ENGINE_PROFILE= dfe-engine dfe "$@"; }
dfe login --url http://localhost:8000 --username admin --password "$(sed -n 's/^DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD=//p' env/engine.env)"
```

Rows are read straight out of ClickHouse:

```bash
docker exec dfe-clickhouse clickhouse-client --query "SHOW TABLES FROM dfe"
```

If a read comes back empty, run it again before you tear the example down. On a Kafka profile the loader usually starts reading a new source within a minute or two, and it can take five. Lines sent before then wait in Kafka. Deleting the source deletes its topic, along with any line the loader has not read yet.

A source deploy or a listener switch prints the command that applies it, such as `restart required: make apply SERVICES=dfe-receiver`. Run that line as printed. Nothing here edits a compose file.

## From other machines

A receiver listener is reachable only from the stack's own network until you publish its port. The port then takes data from any address that can reach the host, and most listeners ask for no credential. So name your senders' networks before you publish one:

```bash
dfe apps config put dfe-receiver default --changes '{
  "config.server.ip_filter.mode": "allowlist",
  "config.server.ip_filter.cidrs": ["10.0.0.0/8", "172.16.0.0/12"]}'
make apply SERVICES=dfe-receiver
```

One filter covers every listener, `/ingest` included, so list each sender. Keep the range your Docker network uses, or the stack's own containers are turned away. The filter doesn't reach the gRPC ports, OTLP's 4317 among them, so leave those unpublished.

When you finish, take the port's line back out of `.env`, drop the filter and apply:

```bash
dfe apps config delete --yes dfe-receiver default \
  --path config.server.ip_filter.mode --path config.server.ip_filter.cidrs
make apply SERVICES=dfe-receiver
```

## Stopping

```bash
make down    # stop everything, keep the data
make clean   # stop everything and delete the volumes
```
