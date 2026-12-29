<!--
Project:   dfe-docker
File:      docs/observability.md
Purpose:   How the stack reports on itself, and what each surface proves
Language:  Markdown

License:   BUSL-1.1
Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# How the stack reports on itself

Three surfaces, three different questions.

| Surface | Answers | Where |
|---|---|---|
| Health endpoints | is this process alive and is it ready to work | `/livez`, `/readyz` |
| Self-telemetry | what has the stack been doing | the `dfe.otel_*` tables |
| The self test | did an event actually get through | `make post`, in [self-test.md](self-test.md) |

Ingested data is a different question - [troubleshooting.md](troubleshooting.md). What `make post` claims is in [self-test.md](self-test.md) and the components and transports in [architecture.md](architecture.md).

## The health surface is three paths, with no aliases

The DFE apps serve `/livez`, `/readyz` and `/metrics`, except `dfe-hunt-runner`, which has no listener, and `dfe-hyperdx`, which keeps upstream HyperDX's `/health`. `/healthz` and the `/health/*` paths are retired on them and 404, bar dfe-ui, which answers them with its app shell. `make check-compose` rejects a DFE healthcheck aimed at `/healthz`, `/health/live`, `/health/ready` or `/health/startup`, and no other path.

| Service | Host port | Notes |
|---|---|---|
| dfe-receiver / loader / archiver | 9090, 9091, 9093 | all three paths |
| dfe-fetcher and transform instances | none | all three paths on container port 9090, over the Docker network |
| dfe-engine | 8003 | `/metrics` is on its container's own 9090, unpublished |
| dfe-ui | none | all three on `:3000`, alongside the app |
| dfe-proxy | 3000 | `/livez`, answered by Envoy itself |
| otel-collector | 13133 | the `health_check` extension |
| dfe-hyperdx | 8000, through dfe-hyperdx-proxy | `/health`. Under `auth`, `oauth2-proxy-hyperdx-api` holds the port and asks for a login |

The metrics ports bind `DFE_BIND_HOST` and the engine, proxy and dfe-hyperdx ports `DFE_UI_BIND_HOST`, both `127.0.0.1` by default, so curl them from the box, not your laptop. A `make` start has [console TLS](configuration.md#console-tls) on by default, so curl ports 3000 and 8000 over https with `--cacert certs/ca.crt`.

On dfe-ui, an unknown path returns the 200 app shell rather than a 404 - Next.js routes anything it doesn't recognise to the page. Only the three paths above are served there.

## Compose gates on readiness, so the gated services report it

Compose has no readiness condition. `depends_on: service_healthy` is the only startup gate, so a DFE app others wait on reports readiness. `dfe-ui` is the exception: `dfe-proxy` waits on its `/livez`.

| Service | Check | Waited on by |
|---|---|---|
| dfe-loader | `/readyz` | receiver and fetcher |
| dfe-engine | `/readyz` | apps bar dfe-ui and dfe-hyperdx, proxy, collector |
| ClickHouse | `SELECT 1` | engine, loader, hunt runner, dfe-hyperdx and the collector |
| Kafka, either backend | ApiVersions or `rpk cluster health` | engine, collector, `kafka-redpanda-config` |
| hyperdx-documentdb | its own script | dfe-hyperdx |
| dfe-ui | `/livez` | dfe-proxy |
| dfe-hyperdx | `/health` on 8000 | the HyperDX gates under `auth` |
| dfe-receiver, archiver, fetcher and transforms | `/livez` | nothing |
| dfe-proxy, dfe-hyperdx-proxy | Envoy admin `/ready` on 9901 | nothing |
| gnmic | `/api/v1/healthz` | nothing |
| otel-collector | none, as the image is distroless | nothing |

dfe-engine provisions the schema. Kafka's check on Apache Kafka is an ApiVersions request answered with error code 0, and on Redpanda `rpk cluster health`.

Only dfe-engine's image has curl, so the other checks on DFE apps and on Envoy go through bash `/dev/tcp`, or `node` in dfe-ui and dfe-hyperdx.

A loader gated on liveness reports healthy while unable to reach ClickHouse, and
the receiver starts against it.

Kubernetes has separate probes and ignores `HEALTHCHECK`, so it never chooses.

## Self-telemetry is mostly pushed

The stack's own telemetry leaves by a different door from the data it ingests, so a broken receiver, broker or loader can't take the reporting on it down. Both end in ClickHouse, so a ClickHouse failure stops both. Services push to the collector, the collector pulls ClickHouse, the host and any broker, and dfe-hyperdx queries what it writes.

```mermaid
---
config:
  theme: base
  look: neo
  fontFamily: Inter, -apple-system, Segoe UI, Roboto, Helvetica, Arial, sans-serif
  flowchart:
    curve: linear
    nodeSpacing: 40
    rankSpacing: 64
    padding: 18
    wrappingWidth: 280
    htmlLabels: true
  elk:
    preset: modelOrder
  themeVariables:
    fontSize: 15px
    lineColor: "#64748B"
    primaryTextColor: "#0F172A"
    nodeBorder: "#334155"
    clusterBorder: "#0072B2"
    edgeLabelBackground: "#FFFFFF"
  themeCSS: >-
    p{margin:0}
    .node[data-look] rect,.node[data-look] path,.node[data-look] polygon,.node[data-look] .outer-path{filter:drop-shadow(0 1px 2px rgba(15,23,42,.10)) drop-shadow(0 6px 14px rgba(15,23,42,.10))}
    .node rect{rx:10px;ry:10px}
    .cluster rect{rx:16px;ry:16px}
    .node .label div{min-width:150px}
    .node.decision .label div{min-width:0}
    .cluster[data-look] rect{filter:none}
    .nodeLabel{line-height:1.35}
    .nodeLabel b{font-weight:600;font-size:15px;letter-spacing:-0.01em}
    .nodeLabel span{font-size:12.5px;font-weight:400;color:#334155}
    .cluster-label span.nodeLabel{display:inline-block;background:#FFFFFF;color:#0B2A3F;border:1.5px solid #0072B2;border-radius:999px;padding:2px 12px;font-size:11.5px;font-weight:700;letter-spacing:.09em;text-transform:uppercase}
    .flowchart-link{stroke-width:1.75px}
    .labelBkg{background:transparent!important}
    span.edgeLabel{display:inline-block;background:#FFFFFF!important;color:#1E293B;border:1px solid #94A3B8;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:500}
    span.edgeLabel p{background:transparent!important}
    .label-icon{width:20px;height:20px;vertical-align:-4px;margin-right:6px}
    .icon-shape path[stroke-width="0"][fill="none"]{fill:#FFFFFF;stroke:#FFFFFF;stroke-width:12px;stroke-linejoin:round}
    .icon-shape p{background:transparent!important;color:#0F172A}
    .ingest .label-icon{color:#0E8A7D}
    .xform .label-icon{color:#7B4FB0}
    .load .label-icon{color:#0072B2}
    .bus .label-icon{color:#A8517F}
    .store .label-icon{color:#00785A}
    .ui .label-icon{color:#D9480F}
    .ext .label-icon{color:#64748B}
---
flowchart TB
    accTitle: L4 Detail -- Self-telemetry
    accDescr: DFE services push metrics and traces over OTLP to the otel-collector. Docker's log driver forwards the stdout of the DFE containers to it while container log shipping is on. The collector pulls ClickHouse's system tables, the host's CPUs and, on a profile with a broker, Kafka's metrics itself. It writes logs, metrics and traces to the dfe.otel_ tables, which dfe-hyperdx queries.
    subgraph pushed["Pushed"]
        direction LR
        apps("<b>DFE services</b><br/><span>OTLP :4317</span>")
        driver("<b>Docker log driver</b><br/><span>fluent :24224</span>")
    end
    subgraph pulled["Pulled"]
        direction LR
        chsys[("<b>ClickHouse</b><br/><span>system tables</span>")]
        host("<b>Host /proc</b>")
        broker("<b>Kafka</b><br/><span>profiles with a broker</span>")
    end
    subgraph collect["Collect and query"]
        direction LR
        col("<b>otel-collector</b>")
        otel[("<b>dfe.otel_* tables</b>")]
        hdx("<b>dfe-hyperdx</b>")
        col -->|writes| otel
        otel -.-> hdx
    end
    pushed -->|pushed| collect
    pulled -->|scraped| collect
    class apps,col part
    class driver,host ext
    class broker bus
    class chsys,otel store
    class hdx ui
  classDef ext fill:#F4F6F8,stroke:#94A3B8,stroke-width:1.5px,stroke-dasharray:5 4,color:#0F172A
  classDef ingest fill:#FFFFFF,stroke:#0E8A7D,stroke-width:3px,color:#0F172A
  classDef xform fill:#FFFFFF,stroke:#7B4FB0,stroke-width:3px,color:#0F172A
  classDef load fill:#FFFFFF,stroke:#0072B2,stroke-width:3px,color:#0F172A
  classDef bus fill:#FFFFFF,stroke:#A8517F,stroke-width:3px,color:#0F172A
  classDef store fill:#FFFFFF,stroke:#00785A,stroke-width:3px,color:#0F172A
  classDef ui fill:#FFFFFF,stroke:#D9480F,stroke-width:3px,color:#0F172A
  classDef decision fill:#FFFFFF,stroke:#9A6700,stroke-width:3px,color:#0F172A
  classDef error fill:#FFFFFF,stroke:#C2410C,stroke-width:3px,color:#0F172A
  classDef control fill:#FFFFFF,stroke:#334155,stroke-width:3px,color:#0F172A
  classDef part fill:#FFFFFF,stroke:#94A3B8,stroke-width:1.5px,color:#0F172A
  style pushed fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style pulled fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
  style collect fill:none,stroke:#0072B2,stroke-width:1.5px,stroke-dasharray:6 4
```

*Figure 1. L4 Detail -- Self-telemetry. The arrow to dfe-hyperdx is a read, and the collector's own `:8888` metrics and dfe-hyperdx's `:8000` are scraped.* Up: [dfe-docker documentation](README.md).

Services PUSH. dfe-hyperdx reads ClickHouse rather than receiving anything -- the
fork ships no OTLP receiver, so the collector's exporter writes the tables it
queries. This is the same chain Kubernetes runs.

## What the collector pulls

Some of the collector's inputs are PULLS, because their sources can't push. `host_metrics` reads the docker host's CPUs for the usage readings below. `sql_query/clickhouse` reads ClickHouse's own `system.metrics`, `system.events` and `system.parts` on a 30s interval - the `:9363` Prometheus endpoint is not exposed by the stack's image and these system tables are readable on any provider, managed ClickHouse included. The `prometheus` receiver has two scrape targets. One is the collector's own `service.telemetry` endpoint on 127.0.0.1:8888, which puts queue depth and the `refused` and `failed` counts (`otelcol_*`) into the same pipeline. The other is dfe-hyperdx's API at `dfe-hyperdx:8000`. `sql_query/usage` is below. On a profile with a broker, `kafka_metrics` also reads brokers, topics and consumer groups every 30s.

The DFE ClickHouse Health and DFE Pipeline Health dashboards read `sql_query` and `prometheus`. DFE Kafka reads `kafka_metrics`, on a profile with a broker ([configuration](configuration.md)).

`/metrics` is a SEPARATE pathway, for anything that scrapes. Nothing in this repo scrapes a DFE app's `/metrics` and enabling push doesn't disable it, so a Prometheus estate and an OTLP one are both served.

dfe-engine's Overview counts cores from the usage rollup dfe-schemas declares. That rollup reads the Kubernetes metric names, so the collector reports Compose in it:

| Reading | Where it comes from here | Table |
|---|---|---|
| `k8s.container.cpu_request` | `sql_query/usage`: the CPU limit of each service the stack runs | `otel_metrics_gauge` |
| `k8s.pod.phase`, 2 (Running) | the same query, at the same instant, which the rollup needs beside each limit | `otel_metrics_gauge` |
| `system.cpu.logical.count` | `host_metrics`, through the host's `/proc` mounted read-only at `/hostfs/proc` | `otel_metrics_sum` |

All three have `k8s.node.name`, the docker host's name, which joins a service's cores to its host's.

- Compose sets CPU limits where Kubernetes counts requests, so a service counts its ceiling. When limits add up to more than the host has, cores deployed reads higher than worker-node cores.
- A one-shot (`restart: "no"`) exits once its job is done and doesn't count. A service with no CPU limit (`DFE_SERVICE_CPUS=0`, say) counts every core on the host.
- `make dev`, `ci`, `up`, `infra` and `apply` read the limits from the compose model of what `up` starts and hand them to the collector as `DFE_USAGE_CPU_LIMITS` and `DFE_USAGE_NODE_NAME`. A plain `docker compose up` has them only in a folder the dfe-docker image set up, whose `.env` holds them as its `init` or `apply` last wrote them. Anywhere else, the published OCI compose files included, cores deployed reads as not measured. `make apply` recreates the collector when an added or deleted source moved them.

## What reports, and turning it off

Every profile declares `otel: true`. `DFE_OTEL_ENABLED=false` turns it off. Container stdout reaches `dfe.otel_logs` through Docker's fluentd log driver unless `DFE_CONTAINER_LOGS_ENABLED=false`, below.

| Variable | Default | Effect |
|---|---|---|
| `DFE_OTEL_ENABLED` | unset, the profile decides | starts the bundled collector |
| `DFE_OTEL_EXPORTER_ENDPOINT` | empty | where services push -- **empty exports nothing** |
| `DFE_OTEL_DATABASE` | `dfe` | database the collector writes |
| `DFE_OTEL_HEALTH_PORT` | `13133` | the `health_check` extension |
| `DFE_ENGINE_API_METRICS_BACKEND` in `env/engine.env` | `opentelemetry` | makes dfe-engine push. `prometheus` serves `/metrics` only |

The endpoint decides where services push. Enabling the profile points services at the bundled collector. Name your own endpoint and they push there instead, which is how you feed an external OTLP backend with no bundled collector at all.

The collector's OTLP ports are NOT published. Self-monitoring stays on the
Compose network. Note `4317`/`4318` on the host are dfe-receiver's OTLP INGEST
edge -- data coming in from your estate, pointing the other way.

What reports:

| Component | Pushes? | Why |
|---|---|---|
| the seven Rust services | metrics and traces | scalo's `metrics` feature pulls `otel-metrics` and `otel-tracing`, so OTLP export is on by default (scalo-rs#30) |
| dfe-engine | metrics and traces, on the `opentelemetry` backend `env/engine.env` ships | scalo-py's exporter and its CLI defaults the backend to `opentelemetry` (scalo-py#11) |
| dfe-hunt-runner | metrics, as `dfe_hunt_*` | it has no listener to scrape and its default `opentelemetry` backend pushes on `OTEL_EXPORTER_OTLP_ENDPOINT` alone |
| dfe-ui | metrics, over OTLP/HTTP | `@opentelemetry/sdk-metrics` from its `instrumentation.ts`, on `DFE_OTEL_EXPORTER_HTTP_ENDPOINT`. It serves `/metrics` on `:3000`. The self test needs its rows, like every pusher here (`OTEL_PUSHER_PREFIXES` in `scripts/post.py`) |
| every DFE service | LOGS, via Docker's log driver | nothing in the stack exports logs over OTLP, so stdout is shipped instead -- see below |

`OTEL_EXPORTER_OTLP_ENDPOINT` is set on every service regardless, so a rebuilt
component starts reporting with no config change here.

Each Rust service pushes the scalo chassis set - the `worker_pool_*` family, `process_*` and `container_*` - plus whatever it defines itself and the loader adds `rdkafka_*`. What decides whether a service reports is the scalo version its image links, not this repo's configuration.

The `opentelemetry` backend is DUAL -- it pushes and keeps serving `/metrics`
(`readers=[otlp(grpc)->..., prometheus(/metrics)]`), so the switch costs a
scraping estate nothing.

## Container logs go through the log driver, not a file reader

Nothing in the stack exports logs over OTLP, so the lines a service writes to stdout reach ClickHouse a different way: Docker's own `fluentd` log driver sends them to the collector's `fluent_forward` receiver, which turns the driver's tag into `ServiceName` and writes `dfe.otel_logs`. Search them in dfe-hyperdx on the `otel_logs` source.

Kubernetes reads the same lines off the node with a DaemonSet filelog receiver.
That doesn't port: the files live under the daemon's data-root, which is not
`/var/lib/docker` on every host and is not on the host at all under Docker
Desktop, and listing that directory needs root. The log driver needs no host path
and no privilege.

**`docker compose logs` still reads these services.** Docker's dual logging keeps a local copy of each line, so the driver adds the collector without taking the CLI away. Only DFE's own services and dfe-hyperdx move onto the driver: ClickHouse, the broker and the proxies keep `json-file`. Put every service back with:

```bash
DFE_CONTAINER_LOGS_ENABLED=false
```

| Variable | Default | Effect |
|---|---|---|
| `DFE_CONTAINER_LOGS_ENABLED` | `true` | ships DFE container stdout when a collector runs |
| `DFE_CONTAINER_LOG_ADDRESS` | `tcp://<DFE_BIND_HOST>:<DFE_OTEL_FLUENT_PORT>` | where the DAEMON sends it |
| `DFE_OTEL_FLUENT_PORT` | `24224` | the collector's receiver, on `DFE_BIND_HOST` |

The driver runs with `fluentd-async`, so a container starts whether or not the collector is up. Without it Docker won't create a container it can't reach a logging endpoint for, which would put the collector on the startup path of the whole stack. Lines written while the collector is down queue in the daemon and are sent when it answers.

It runs with `fluentd-request-ack` and the queue depends on it. The collector's host port is Docker's port proxy, which accepts connections from the moment the container starts, before the collector inside is listening and drops what it is sent. Without an ack the driver counts those lines as delivered and a service starting beside the collector loses its startup lines.

Of the host's own metrics only its CPUs are collected, for the usage readings.
