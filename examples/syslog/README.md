<!--
Project:   dfe-docker
File:      examples/syslog/README.md
Purpose:   Send your own syslog to dfe-receiver over TCP and UDP and read it back
Language:  Markdown

License:   BUSL-1.1
Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Your own syslog

Four lines of syslog go in, two from `logger` and two from netcat, over TCP and UDP. They land parsed in `dfe.syslog`, one row per line. Start the stack and log the CLI in first, as [the examples README](../README.md) shows.

First, the source. The receiver labels every syslog line `_source: syslog`. This source claims that label and gives it a table with the syslog columns. `make demo` has a source that claims the same label, so run `make demo-stop` first if the demo is on. [`make sources`](../../docs/seeding.md) creates this same source, so if you have run it, skip these two commands and keep the source when you tear down.

```bash
dfe sources create --source syslog --display-name Syslog \
  --match '{"field": "_source", "operator": "equals", "value": "syslog"}' \
  --schema '{"meta_schema": "meta/syslog", "meta_schema_version": "1.0.0"}'
dfe sources deploy syslog
```

The deploy answers with `"applied": true` and the `CREATE TABLE` it ran.

Then turn the syslog listener on and recreate the receiver:

```bash
dfe apps config put dfe-receiver default \
  --changes '{"config.syslog.enabled": true, "config.syslog.accept_unauthenticated": true}'
make apply SERVICES=dfe-receiver
```

Plain syslog has no handshake to authenticate at, so the receiver refuses to start the UDP and TCP listeners without `accept_unauthenticated`. Port 514 is not published, so only containers on the stack's network can reach it. To take syslog [from other machines](../README.md#from-other-machines), name their networks first, then set `DFE_RECEIVER_SYSLOG_TCP_PORT` and `DFE_RECEIVER_SYSLOG_UDP_PORT` to `514` in `.env` and run `make apply SERVICES=dfe-receiver`. Rootless Docker can't bind a port under 1024, so use `1514` there and send to that port.

Now send four lines. Each sender runs in a throwaway container on the receiver's network, so `127.0.0.1:514` is the receiver.

```bash
LOGGER=debian:13-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
NETCAT=busybox:1.38.0@sha256:850f8d5ddea5167d5818f023fbbf809d9dcffc9d3c844e597e26b27b401ab7d5

docker run --rm --network container:dfe-receiver "$LOGGER" \
  logger --server 127.0.0.1 --port 514 --tcp --tag evaluate "hello from logger over TCP"
docker run --rm --network container:dfe-receiver "$LOGGER" \
  logger --server 127.0.0.1 --port 514 --udp --tag evaluate "hello from logger over UDP"
docker run --rm --network container:dfe-receiver "$NETCAT" sh -c \
  'echo "<134>Oct 28 09:00:00 laptop evaluate: hello from netcat over TCP" | nc -w 2 127.0.0.1 514'
docker run --rm --network container:dfe-receiver "$NETCAT" sh -c \
  'echo "<134>Oct 28 09:00:00 laptop evaluate: hello from netcat over UDP" | nc -u -w 1 127.0.0.1 514'
```

The loader usually takes up to a minute to start reading a new source, so give it that. Then read them back:

```bash
docker exec dfe-clickhouse clickhouse-client --query "
  SELECT hostname, app_name, facility, severity, message
  FROM dfe.syslog ORDER BY message FORMAT PrettySpace"
```

```text
    hostname       app_name   facility   severity   message

1.  5d1da279ac89   evaluate   user       notice     hello from logger over TCP
2.  5d1da279ac89   evaluate   user       notice     hello from logger over UDP
3.  laptop         evaluate   local0     info       hello from netcat over TCP
4.  laptop         evaluate   local0     info       hello from netcat over UDP
```

`logger` stamps its own hostname, which here is the container id. The netcat lines carry `laptop` because the line says so.

## Tear it down

The table stays until `make clean` and its rows until they pass the retention period. Leave out the first command if `make sources` created the source.

```bash
dfe sources delete --yes syslog
dfe apps config delete --yes dfe-receiver default \
  --path config.syslog.enabled --path config.syslog.accept_unauthenticated
make apply SERVICES=dfe-receiver
```
