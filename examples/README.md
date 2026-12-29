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
| [`make demo`](../docs/syslog-demo.md) | Cisco ASA and FortiGate firewall logs | Raw syslog, parsed per device |

## Before any of them

`slim` runs no fetcher and no transform, so the Beats, AWS and Entra examples and `make demo` need the `single` profile. The rest work on any profile. [evaluating.md](../docs/evaluating.md) covers what `make up` does. It runs the self test, where `PASS` means data moves, then prints the login.

```bash
make up PROFILE=single
```

`VERSION=X.Y.Z` picks a given stack.

Every example defines its source with the `dfe` CLI inside the engine container. Wrap it once per shell and log in as `admin`. It answers `You are now logged in as admin`, and the login lasts until the engine container is recreated. The CLI would otherwise read the engine's `DFE_ENGINE_PROFILE` as the name of a saved login, so the wrapper clears it.

```bash
dfe() { docker exec -e DFE_ENGINE_PROFILE= dfe-engine dfe "$@"; }
dfe login --url http://localhost:8000 --username admin --password "$(sed -n 's/^DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD=//p' env/engine.env)"
```

`dfe login` doesn't ask for a password you leave out, so this one goes on the command line, where anyone who can list processes on the host can read it while it runs. Once the first-run wizard has [retired `admin`](../docs/operating.md), log in with your own account.

Rows are read straight out of ClickHouse:

```bash
docker exec dfe-clickhouse clickhouse-client --query "SHOW TABLES FROM dfe"
```

If a read comes back empty, run it again before you tear the example down. On a Kafka profile the loader usually starts reading a new source within a minute or two, and it can take five. Lines sent before then wait in Kafka. Deleting the source deletes its topic, along with any line the loader has not read yet.

A source deploy or a listener switch prints the command that applies it, such as `restart required: make apply SERVICES=dfe-receiver`. Run that line as printed. Nothing here edits a compose file.

## From other machines

HTTP ingest on 8080 is published on every address by default and takes only bearer tokens once `make post` has made the [ingest credential](../docs/seeding.md#sending-events-and-the-ingest-credential). Every other receiver listener stays on the stack's own network until you publish its port. A published port takes data from any address that can reach the host, and most listeners ask for no credential. So before you publish one, allow only your senders' addresses and the stack network's own subnet. This reads the subnet, which can change after `make down`:

```bash
docker network inspect -f '{{range .IPAM.Config}}{{.Subnet}} {{end}}' \
  "$(docker inspect -f '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}}{{end}}' dfe-receiver)"
```

Put it in the list beside your senders, `192.0.2.10/32` standing for one of them here:

```bash
dfe apps config put dfe-receiver default --changes '{
  "config.server.ip_filter.mode": "allowlist",
  "config.server.ip_filter.cidrs": ["192.0.2.10/32", "<the stack subnet>"]}'
make apply SERVICES=dfe-receiver
```

One filter covers the receiver's listeners, `/ingest` included, so list each sender. Leave the stack's subnet out and the stack's own containers are turned away. The filter doesn't reach the gRPC ports, OTLP's 4317 among them, so leave those unpublished. It can't tell pushers apart on [`DFE_RECEIVER_HTTPS_PORT`](../docs/configuration.md), where the receiver sees only dfe-proxy.

Don't rely on the filter where Docker hides the sender's address, as Docker Desktop and rootless Docker can. Restrict the port with a host firewall, or set `DFE_INGRESS_BIND_HOST` in `.env` to an address only your senders can reach. With an address other than `0.0.0.0` or `127.0.0.1`, the self test in `make up`, `make post` and `make events` fail, because they send to `localhost`.

When you finish, take the port's line back out of `.env`, drop the filter and apply:

```bash
dfe apps config delete --yes dfe-receiver default \
  --path config.server.ip_filter.mode --path config.server.ip_filter.cidrs
make apply SERVICES=dfe-receiver
```

If the port was `DFE_RECEIVER_HTTPS_PORT`, dfe-proxy publishes it, so apply that too with `make apply SERVICES='dfe-receiver dfe-proxy'`.

## Stopping

```bash
make down    # stop everything, keep the data
make clean   # stop everything and delete the volumes
```

Both first remove what `make demo` itself created, as `make demo-stop` does, and carry on if part of it stays.
