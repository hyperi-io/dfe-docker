<!--
Project:   dfe-docker
File:      docs/configuration.md
Purpose:   Every environment variable, port and image the stack reads
Language:  Markdown

License:   BUSL-1.1
Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Configuration reference

Lookup, not narrative. Every variable the stack reads, what it does, and what it
defaults to. [.env.example](../.env.example) is the annotated template these come
from.

Image pins (`*_VERSION`) are written by `make stack VERSION=X.Y.Z` from the DFE
stack SSoT. Compose hard-fails on an unset pin rather than resolving `latest`, so
run it before any compose command -- [deploying.md](deploying.md).

## Environment Variables

The sections follow [.env.example](../.env.example): stack-wide settings first, then one per component in `docker-compose.yml` order.

`DFE_DATA_ROOT` puts the large data volumes under a host directory. Switching an existing stack doesn't migrate its data, see [secrets and storage](secrets-and-storage.md).

### Image Registry

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_STACK_VERIFY`                               | `false` pulls the stack manifest with no signature check                      | `true`                                                              |
| `DFE_STACK_MANIFEST_REPO`                        | The OCI repository `make stack` reads the stack manifest from. Read from the environment only | `ghcr.io/hyperi-io/dfe-stack-manifest`                              |
| `DFE_STACK_SIGNER_IDENTITY`, `DFE_STACK_SIGNER_ISSUER` | The certificate identity and issuer cosign checks the manifest against, for a manifest repository of your own. Read from the environment, then `.env` | dfe-infra's release workflow on `main`, through GitHub Actions OIDC |
| `DFE_STACK_VERSION`                              | The stack `make stack` last pinned, or `latest` or `rc` to follow the newest         | none, `make stack` sets it                                          |
| `DOCKER_DEFAULT_PLATFORM`                        | Image architecture to pull from docker (if not wanting automatic determination)      | -                                                                   |
| `IMAGE_REGISTRY`                                 | OCI registry hosting published `dfe-*` images                                        | `ghcr.io/hyperi-io`                                                 |

### Container names

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_CONTAINER_PREFIX`                           | Prepended to every container name, for a second stack on this host. It changes names only, so set `COMPOSE_PROJECT_NAME`, new host ports and, under console TLS, `DFE_NETWORK_SUBNET` with it | empty                                                               |

### Profile selection

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_PROFILE`                                    | Override active profile from service_profiles.yaml                                   | -                                                                   |
| `DFE_CLICKHOUSE_ENABLED`                         | Toggle to start the bundled ClickHouse. `false` with an external `CLICKHOUSE_HOST`, which alone doesn't skip it | unset, the profile decides                                          |
| `DFE_CORE_ENABLED`                               | Toggle to turn on core components                                                    | `true`                                                              |
| `DFE_HYPERDX_ENABLED`                            | Toggle to start dfe-hyperdx + its proxy + DocumentDB. Ignored with `DFE_CORE_ENABLED=false`, since dfe-hyperdx signs callers in with the engine's token | unset, the profile decides                                          |
| `DFE_OTEL_ENABLED`                               | Toggle to start the collector                                                        | unset, the profile decides                                          |
| `DFE_GNMIC_ENABLED`                              | Toggle to start gnmic, which streams gNMI telemetry to the collector. Needs the collector. [gnmi.md](gnmi.md) | `false`                                                             |
| `DFE_GNMIC_USERNAME`                             | Login for a gNMI target that names none of its own                                                            | unset                                                               |
| `DFE_GNMIC_PASSWORD`                             | Password for that login                                                                                       | unset                                                               |
| `DFE_GNMIC_CONFIG`                               | The gnmic config file, a path under `config/`                                                                 | `gnmic/gnmic.yaml`                                                  |
| `DFE_GNMIC_VERSION`                              | gnmic image tag and digest                                                                                    | pinned in `docker-compose.yml`                                      |
| `KAFBAT_ENABLED`                                 | Toggle to turn on Kafbat                                                             | `true`                                                              |

### Host exposure

Which interface each published port binds. The per-port table and the UI classes are in [operating.md](operating.md#port-exposure-is-split-by-audience).

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_INGRESS_BIND_HOST`                          | Interface the receiver ingest ports bind                                             | `0.0.0.0`                                                           |
| `DFE_BIND_HOST`                                  | Interface the datastore, broker, metrics and internal gRPC ports bind                | `127.0.0.1`                                                         |
| `DFE_BIND_SCOPE`                                 | Where every web UI publishes (`localhost`\|`all`), `make` resolves it to `DFE_UI_BIND_HOST` and `all` needs `DFE_EXTERNAL_ORIGIN` | `localhost`                            |
| `DFE_INFRA_UIS_EXTERNAL`                         | Kill switch -- `false` unpublishes every infra-class UI and beats their own flags    | `true`                                                              |
| `DFE_UI_EXTERNAL`                                | Publish the DFE UI (dfe-proxy `:3000`), product class, kill switch never covers it   | `true`                                                              |
| `DFE_ENGINE_API_EXTERNAL`                        | Publish the engine API (`:8003`), product class                                      | `true`                                                              |
| `DFE_KAFBAT_UI_EXTERNAL`                         | Publish Kafbat (`:8081`), infra class                                                | `true`                                                              |
| `DFE_HYPERDX_UI_EXTERNAL`                        | Publish dfe-hyperdx (`:8090` and its API `:8000`), infra class                           | `true`                                                              |

### External origin

The scheme and host a browser reaches this box on: scheme and host only, no port and no trailing slash. Compose appends the port itself (`DFE_UI_PORT` for the console), so `make` rejects a value with a port, a path, a query, no scheme or a character no host holds, such as `;`. The same holds for `DFE_HYPERDX_APP_URL` and `DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN`. Four surfaces build absolute URLs from the origin and each is wrong when it says `localhost` and the browser did not: the DFE UI's post-logout redirect, the oauth2-proxy callbacks registered with the IdP, dfe-hyperdx's link-backs into the DFE UI and the `frame-ancestors` policy the proxy serves dfe-hyperdx under. The first three send the browser somewhere it can't follow. The fourth blocks the console's embedded views outright.

It defaults to `https://localhost`, or `http://localhost` with `DFE_PROXY_TLS=false`, and nothing infers the browser's - so reaching the stack on a hostname without setting this is what sends every logout to `https://localhost:3000`. Set it on any deployment a browser reaches by anything other than `localhost`. `DFE_BIND_SCOPE=all` needs it and `make` stops the start goals until it is set.

[Console TLS](#console-tls) is on by default, so it must start with `https://` unless `DFE_PROXY_TLS=false`.

The embedded views also allow `localhost` and `127.0.0.1` at the UI port, over `http` and `https`.

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_EXTERNAL_ORIGIN`                            | Browser-facing scheme and host only, no port, for every absolute URL the stack builds | `https://localhost`, `http://localhost` with `DFE_PROXY_TLS=false`  |

### Console TLS

TLS is on by default. `make up`, `make ci` and `make dev` serve the console (`DFE_UI_PORT`), the dfe-hyperdx embed (`DFE_HYPERDX_EMBED_PORT`) and both dfe-hyperdx origins (`DFE_HYPERDX_APP_PORT`, `DFE_HYPERDX_API_PORT`) over TLS 1.3 only with one certificate, so a TLS 1.2 client is rejected. Key exchange prefers the hybrid post-quantum groups MLKEM1024 and X25519MLKEM768, then P-384. The console is at `https://localhost:3000` until `DFE_EXTERNAL_ORIGIN` names another host. OIDC sign-in needs it on any hostname but `localhost`: outside a dev environment the engine marks its OIDC state and token cookies `Secure` and a browser drops a `Secure` cookie sent over plain http.

`DFE_PROXY_TLS=false` keeps the stack on plain http, and `DFE_EXTERNAL_ORIGIN` then defaults to `http://localhost`.

A start with no `console.crt` or `console.key` in `DFE_PROXY_CERT_DIR` mints the pair first, as `make certs` does. It is a P-384 `console.crt` and `0600` `console.key` for the host `DFE_EXTERNAL_ORIGIN` names plus `localhost` and `127.0.0.1`, along with the `ca.crt` that signed them. The CA's private key is deleted once it has signed, so trusting `ca.crt` in the browser or OS trusts that one certificate and nothing else. Nothing replaces an existing file. To renew or change the hostname, delete the three files, start again and trust the new `ca.crt`. Both proxies run as the user who runs `make`, so run it as that user.

Each machine that opens the console in a browser trusts `ca.crt` once, as a certificate authority. Copy `ca.crt` there and nothing else: `console.key` stays on the stack's host. The hostname must resolve on that machine, through DNS or `/etc/hosts`.

- Firefox keeps its own trust store: Settings, Privacy & Security, View Certificates, the Authorities tab, Import, then tick "Trust this CA to identify websites".
- Chrome and Edge: open Manage certificates in Settings and import `ca.crt` as a trusted authority. The menu names differ between versions and platforms.
- macOS, which Safari uses: `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain ca.crt`.
- Windows, from an administrator prompt: `certutil -addstore -f Root ca.crt`.
- Debian and Ubuntu system tools such as `curl`: copy it to `/usr/local/share/ca-certificates/dfe-local-ca.crt`, then run `sudo update-ca-certificates`.

A CA-issued certificate goes in the same two files instead, with the full chain in `console.crt`. Copy real files rather than linking them: a symlink, certbot's `live/` layout included, dangles inside the container, so `cp -L` the pair into place.

Set `DFE_EXTERNAL_ORIGIN=https://dfe.example.com`  and an `https://` origin in `DFE_HYPERDX_APP_URL` if you set it. Register the engine's callback with the IdP as `https://<hostname>:<DFE_UI_PORT>/api/v1/auth/oidc/<provider>/callback`, without the port when `DFE_UI_PORT` is 443.

`make` will not start the stack until both files are real files the make user can read, `openssl` accepts them as a matching certificate and unencrypted key, every origin you set (`DFE_EXTERNAL_ORIGIN`, `DFE_HYPERDX_APP_URL`, `DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN`) starts with `https://` and `DFE_NETWORK_SUBNET` overlaps no other Docker network. Both Envoy proxies and the oauth2-proxy gates run as the make user, because the images' own users can't read the `0600` key.

dfe-proxy's two ports serve TLS only. The dfe-hyperdx ports answer TLS and plain HTTP on the same port, because the engine's admin-link probe and `make post` dial them over http on the compose network. The `auth` profile works under TLS: each oauth2-proxy gate serves https on the port it already publishes (`8081`, `8090` and `8000`), from the same pair, at TLS 1.3 and above, and its Secure cookie flag is on. The gates take Go's default key-exchange groups, not the Envoy list above: X25519MLKEM768 and X25519 negotiate there, and MLKEM1024 alone doesn't. Without the `auth` profile Kafbat serves plain http on `8081`, and the console's admin link to it says so.

The engine builds the callback URL from `X-Forwarded-Proto`, which it believes from dfe-proxy alone. TLS therefore pins the compose network to `DFE_NETWORK_SUBNET`, gives dfe-proxy its last host address and allocates every other container from the first half, so no other container and not the bridge gateway can hold the address the engine trusts. The default `10.207.0.0/24` sits outside Docker's stock address pools and the fleet's `172.16.0.0/12` pool. Move it when a second stack on the same host runs TLS. Move it when `make` reports an overlap or the range clashes with a LAN or VPN route. It must be a private (RFC 1918) network from `/16` to `/24`.

Turning `DFE_PROXY_TLS` on or off on a running stack needs `make down` first, because Docker can't re-address a live network. `make up`, `make ci` and `make dev` stop the stack themselves and `make apply` and `make infra` refuse until you do.

`make test-e2e` and `make test-resilience` run under the dial, with the same prechecks as a start. Each test's stack chains the fragments `make ci` does, so the exposure opt-outs and container logs apply to it as well. The suite probes the console at `https://<DFE_EXTERNAL_ORIGIN host>:<DFE_UI_PORT>` and verifies its certificate by chain and by name, never with verification off.

A certificate from a public CA verifies against the system trust store. For a private CA, `DFE_PROXY_CA_BUNDLE` names a PEM file holding the CA chain that signed `console.crt`. It defaults to `ca.crt` in `DFE_PROXY_CERT_DIR` when that file exists, which a pair `make` minted always has. Chrome takes no CA bundle, so the browser steps are pinned to the public key of the certificate that check has just verified.

To check by hand, give a tool the same file: `curl --cacert certs/ca.crt https://localhost:3000/login` returns the login page, `openssl s_client -connect localhost:3000 -tls1_2` is rejected and `-tls1_3 -groups X25519MLKEM768` negotiates the hybrid group on OpenSSL 3.5 or later.

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_PROXY_TLS`                                  | Serve the console and dfe-hyperdx over TLS 1.3 (`true`\|`false`)                          | `true`                                                              |
| `DFE_PROXY_CERT_DIR`                             | Directory holding `console.crt` and `console.key`, a path starting `/`, `./` or `../` | `./certs`                                                           |
| `DFE_NETWORK_SUBNET`                             | Compose network under TLS, private and `/16` to `/24`, dfe-proxy takes its last host  | `10.207.0.0/24`                                                     |
| `DFE_PROXY_CA_BUNDLE`                            | PEM CA chain the e2e suites verify the console certificate against                   | `ca.crt` in `DFE_PROXY_CERT_DIR` when it exists, else the system trust store |

### Resource limits

Ceilings, not reservations, sized for the default profile on a 16 GB box. `make limits` prints the resolved values.

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_BROKER_CPUS`                                | CPU ceiling of the broker                                                            | `1.5`                                                               |
| `DFE_BROKER_MEMORY`                              | Memory ceiling of the broker. Redpanda starts with less than `REDPANDA_MEMORY` where the limit can't hold it, see [broker](broker.md). A published file fixes it at `8G` and takes an override file, see [evaluating](evaluating.md#raising-the-brokers-memory) | `2560M`                                                             |
| `DFE_CLICKHOUSE_CPUS`                            | CPU ceiling of ClickHouse                                                            | `2.0`                                                               |
| `DFE_CLICKHOUSE_MEMORY`                          | Memory ceiling of ClickHouse                                                         | `3G`                                                                |
| `DFE_HYPERDX_MEMORY`                             | Memory ceiling of dfe-hyperdx, which needs more than the service tier's | `2G`                                                                |
| `DFE_SERVICE_CPUS`                               | CPU ceiling of the DFE components, their `config-check-*` one-shots, the UI, Kafbat, dfe-hyperdx and `hyperdx-documentdb`. Below 2.0 a scalo service gets one worker thread and `make check-compose` rejects it ([operating.md](operating.md#dfe_service_cpus-has-a-floor-of-20-and-it-is-not-about-speed)) | `2.0`                                                               |
| `DFE_SERVICE_MEMORY`                             | Memory ceiling of the same service tier. kafka-ui's JVM sizes its heap from it        | `768M`                                                              |
| `DFE_SIDECAR_CPUS`                               | CPU ceiling of the other one-shots, both Envoy proxies, otel-collector, gnmic and the oauth2-proxy gates | `0.5`                                                               |
| `DFE_SIDECAR_MEMORY`                             | Memory ceiling of the same sidecars                                                  | `512M`                                                              |

### All DFE apps

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `LOG_LEVEL`                                      | Log level (trace\|debug\|info\|warn\|error) of the receiver, loader, archiver, fetcher and transforms | `info`                                                              |
| `LOG_FORMAT`                                     | Log format of those same apps                                                        | `text`                                                              |
| `DFE_OTEL_EXPORTER_ENDPOINT`                     | Where services push, empty exports nothing                                           | empty (the profile points it at the bundled collector)              |

The DFE Rust images ship bash and no curl or wget, so their compose healthchecks are the image's own HEALTHCHECK: a GET over bash's `/dev/tcp`. `check-compose` rejects curl or wget in a DFE service with an image that lacks it. Each app's `stop_grace_period` is its deployment contract's `termination_grace_seconds`, 45 s and 90 s for the Vector transform, because Docker's 10 s default kills a drain mid-flush.

### Release check

Every DFE app asks `releases.hyperi.io` at startup whether a newer version exists. It sends one POST of the product, its version, the OS, the architecture and a one-way install id, and a failure costs a warning line. It is on by default, and two lines in `.env` change that for every app at once.

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_VERSION_CHECK_ENABLED`                      | `false` stops the check in every app, so none of them phones out                     | `true`                                                              |
| `DFE_VERSION_CHECK_SEND_INSTANCE_ID`             | `false` keeps the check and sends no install id                                      | `true`                                                              |

Compose maps them onto scalo's `version_check.enabled` and `version_check.send_instance_id` keys, in the env form scalo's cascade nests with. Each app reads those under its own prefix, so compose does the spelling: `DFE_ARCHIVER_`, `DFE_FETCHER_`, `DFE_LOADER_` and `DFE_RECEIVER_` for those four, `DFE_TRANSFORM_ELASTIC_`, `DFE_TRANSFORM_VECTOR_` and `DFE_TRANSFORM_VRL_` for the transforms and no prefix for dfe-engine. dfe-ui and the hunt runner start no check. A compose `environment:` entry beats `env/<app>.env`, so set the dial in `.env`. The third-party images keep their own telemetry settings, which this dial doesn't reach.

### Dev builds

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_SRC_ROOT`                                   | Directory holding your local `dfe-*` checkouts. Set, the build (and `LIVE_UI=1`'s `next dev`) uses those instead of the git cache | unset (git cache)                                 |
| `DFE_SRC_REMOTE`                                 | Git base URL the managed cache clones component repos from. Outside a `make dev` stack with `DFE_SRC_ROOT`, the demo also clones the replay script from it: always in a git clone, and in the dfe-docker image when the image doesn't hold the one for the stack's pin. The published demo file passes it to demo-feed, so credentials in it show in `docker compose config` | `https://github.com/hyperi-io`                                      |
| `DFE_SRC_REF`                                    | Branch, tag or commit the managed cache builds                                       | `main`                                                              |
| `DFE_SRC_CACHE`                                  | Location of the managed source cache                                                 | `~/.cache/dfe-docker/src`                                           |

### Power-on self test

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_POST_DATABASE`                              | Database the traced test events land in                                              | `dfe`                                                               |
| `DFE_POST_ENABLED`                               | `false` skips the self test, after `make dev` and `make ci` and in `make post`       | `true`                                                              |
| `DFE_POST_HOST`                                  | Host the test reaches the published ports on                                         | `localhost`                                                         |
| `DFE_POST_INGEST_ONLY`                           | `1` runs only what the daemon updater checks before it leaves a stack                | unset                                                               |
| `DFE_POST_TABLE`                                 | Table the traced test events land in                                                 | `main`                                                              |

### OIDC test-fixture login

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_OIDC_FIXTURE_USER`                          | Throwaway login the console specs sign in with through an external provider. Nothing in the stack reads it. `make creds` prints it | `dfe-test@dfe-oidc.test`                                            |
| `DFE_OIDC_FIXTURE_PASSWORD`                      | That login's password. The specs skip a provider without one                         | -                                                                   |
| `DFE_OIDC_<PROVIDER>_FIXTURE_USER`, `_PASSWORD`  | A per-provider pair (DEX, ENTRA, GOOGLE, OKTA), which wins over the generic one      | -                                                                   |

### ClickHouse

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `CLICKHOUSE_VERSION`                             | Version of ClickHouse to use                                                         | none - `make stack` pins it from the DFE stack SSoT and unset is a hard-fail                |
| `CLICKHOUSE_HOST`                                | External ClickHouse host. Set `DFE_CLICKHOUSE_ENABLED=false` too, or the bundled one starts as well | `clickhouse`                                                        |
| `CLICKHOUSE_HTTP_PORT`                           | Host publish of the bundled ClickHouse's HTTP port, services in the stack dial 8123 whatever it says, so it is safe to move | `8123`                                                              |
| `CLICKHOUSE_NATIVE_PORT`                         | Host publish of the bundled ClickHouse's native port, services in the stack dial 9000 whatever it says, so it is safe to move | `9000`                                                              |
| `CLICKHOUSE_EXTERNAL_HTTP_PORT`                  | HTTP port dfe-engine, dfe-hunt-runner, dfe-loader and the connection the engine hands dfe-hyperdx dial on an external `CLICKHOUSE_HOST`. Leave unset for the bundled container | `8123`                                                              |
| `CLICKHOUSE_EXTERNAL_NATIVE_PORT`                | Native port the collector dials on an external `CLICKHOUSE_HOST`. Leave unset for the bundled container | `9000`                                                              |
| `CLICKHOUSE_SECURE`                              | TLS to an external `CLICKHOUSE_HOST` for dfe-engine, dfe-hunt-runner and the connection the engine hands dfe-hyperdx (`https://`), on `true`, `1` or `yes`. The collector and the loader do not read it | `false`                                                             |
| `CLICKHOUSE_KEEP_FREE_SPACE_BYTES`               | Free disk the bundled ClickHouse keeps. Below it an insert fails with `NOT_ENOUGH_SPACE` rather than fill the disk it shares with the broker. The server stays up. 5 GiB fits a laptop. A host with a large data disk raises it, for example to 21474836480 (20 GiB) | `5368709120` |
| `CLICKHOUSE_USERNAME`                            | ClickHouse admin username, which only dfe-engine connects as                         | `default`                                                           |
| `CLICKHOUSE_PASSWORD`                            | ClickHouse admin password. No other DFE app connects with it                         | generated                                                           |
| `CLICKHOUSE_KEEPER_PASSWORD`                     | The bundled ClickHouse's embedded Keeper identity, which every znode is created under and which is fixed for the life of the `clickhouse-data` volume. Compose will not start without it | generated                                                           |

### Kafka

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_KAFKA_BOOTSTRAP_SERVERS`                    | The broker dfe-engine creates topics on and dfe-archiver, dfe-fetcher, dfe-loader, dfe-receiver, dfe-transform-elastic, dfe-transform-vector and dfe-transform-vrl read or write. Kafbat browses it and the collector reads its metrics. Set it for an external broker | `kafka:9092`, the in-stack broker                                   |
| `KAFKA_ADVERTISED_HOST`                          | Name the host listener advertises to clients off this box. Set it with `DFE_BIND_HOST=0.0.0.0` | `localhost`                                                         |
| `KAFKA_BACKEND`                                  | Kafka backend for `kafka` transport profiles                                         | `redpanda`                                                          |
| `KAFKA_PLAINTEXT_HOST_PORT`                      | Kafka plaintext host port (host-facing)                                              | `19092`                                                             |
| `REDPANDA_VERSION`                               | Version of Redpanda to use                                                           | none - `make stack` pins it from the DFE stack SSoT and unset is a hard-fail                |
| `STRIMZI_KAFKA_VERSION`                          | Apache Kafka image version, which `make stack` sets from the DFE stack SSoT once it has one | pinned in `docker-compose.yml`                                                              |
| `REDPANDA_LICENSE`                               | Beta, untested against a paid licence. A Redpanda Enterprise licence string: set, the broker keeps Redpanda's default Enterprise features under it ([broker](broker.md)) | -                                                                   |
| `REDPANDA_MEMORY`                                | Memory for the Redpanda broker (Seastar reserves this up front), `redpanda/start.sh` lowers it to what the container limit leaves after the host's `vm.min_free_kbytes` | `1G`                                                                |
| `REDPANDA_MIN_FREE_BYTES`                        | Free disk the broker keeps. Below it the broker refuses writes, so ClickHouse on the same disk keeps room | `5368709120` |
| `REDPANDA_MODE`                                  | `dev-container` relaxes fsync to fit a 4 GB CI runner. A deploy sets `production` with real `REDPANDA_SMP` and `REDPANDA_MEMORY` | `dev-container`                                                     |
| `REDPANDA_RETENTION_BYTES`                       | Most each partition keeps before its oldest segments go, beside the time retention | `10737418240` |
| `REDPANDA_SMP`                                   | Cores the broker uses                                                                | `1`                                                                 |

### Kafka UI (Kafbat)

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `KAFBAT_VERSION`                                 | Version of Kafbat to use                                                             | none - `make stack` pins it from the DFE stack SSoT and unset is a hard-fail                |
| `KAFBAT_PORT`                                    | Kafbat port                                                                          | `8081`                                                              |

### DFE Archiver

Only `single` runs dfe-archiver, so archiving needs a Kafka profile ([profiles.md](profiles.md)).

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_ARCHIVER_VERSION`                           | Version of dfe-archiver to use                                                       | none - `make stack` pins it and unset is a hard-fail                                                            |
| `DFE_ARCHIVER_PROMETHEUS_PORT`                   | Archiver Prometheus port                                                             | `9093`                                                              |

### DFE Fetcher

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_FETCHER_VERSION`                            | Version of dfe-fetcher to use                                                        | none - `make stack` pins it and unset is a hard-fail                                                            |
| `DFE_FETCHER_INPUT_DIR`                          | Absolute host directory mounted read only into dfe-fetcher at `/mnt/input`           | unset, nothing mounted                                                |
| `AWS_ACCESS_KEY_ID`                              | AWS access key. Goes in `env/fetcher.env`, NOT `.env` -- the fetcher config reads it via `env:`  | -                                    |
| `AWS_SECRET_ACCESS_KEY`                          | AWS secret key. Same file as above                                                   | -                                                                   |
| `AZURE_CLIENT_ID`                                | In `env/fetcher.env`. Client ID an Azure source names with `env:AZURE_CLIENT_ID`     | -                                                                   |
| `AZURE_CLIENT_SECRET`                            | In `env/fetcher.env`. That client's secret, referenced the same way                       | -                                                                   |
| `AZURE_SUBSCRIPTION_ID`                          | In `env/fetcher.env`. Subscription an Azure source reads                             | -                                                                   |
| `AZURE_TENANT_ID`                                | In `env/fetcher.env`. Tenant the client belongs to                                   | -                                                                   |

A `sources.file` source reads files from the fetcher's container, so its globs name the container path, such as `/mnt/input/*.log`. A dump source lists them under `paths` and a tail source under `include`. Set `DFE_FETCHER_INPUT_DIR` to the host directory holding them. `make` mounts it only when the key is set and a path that doesn't exist stops the start. The fetcher image runs as uid 1000, so that user must be able to read the directory. A `0700` directory owned by root passes the start and fails when the source runs.

The AWS **region** and poll interval are not environment variables: they are literals in each source's fetcher config (`region: us-west-2` and `interval_secs` in `resources/seed/sources/aws-*.yaml`, 30 seconds and 300 for GuardDuty, as its every poll stores all its findings again), because only the two credential fields are `env:`-interpolated.

### DFE Loader

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_LOADER_VERSION`                             | Version of dfe-loader to use                                                         | none - `make stack` pins it and unset is a hard-fail                                                            |
| `DFE_LOADER_PROMETHEUS_PORT`                     | Loader Prometheus port                                                               | `9091`                                                              |
| `DFE_LOADER_CLICKHOUSE_PASSWORD`                 | Password of `dfe_loader`, the loader's own ClickHouse user, which the engine creates on it | generated                                                           |

### DFE Receiver

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_RECEIVER_VERSION`                           | Version of dfe-receiver to use                                                       | none - `make stack` pins it and unset is a hard-fail                                                            |
| `DFE_RECEIVER_BEATS_PORT`                        | Host port for the receiver's Beats listener (container port 5044)                   | unset, unpublished                                                  |
| `DFE_RECEIVER_GRPC_PORT`                         | Host port for the receiver's Vector gRPC listener (container port 6000)             | unset, unpublished                                                  |
| `DFE_RECEIVER_HEC_PORT`                          | Host port for the receiver's HEC listener (container port 8088)                     | unset, unpublished                                                  |
| `DFE_RECEIVER_HTTP_PORT`                         | Receiver HTTP port                                                                   | `8080`                                                              |
| `DFE_RECEIVER_HTTPS_PORT`                        | Host port for TLS ingest to the receiver, which dfe-proxy serves on container port 8443. Needs `DFE_PROXY_TLS=true` | unset, unpublished                                                  |
| `DFE_RECEIVER_IPFIX_PORT`                        | Host UDP port for the receiver's flow listener on container port 4739 (IPFIX)        | unset, unpublished                                                  |
| `DFE_RECEIVER_MAX_BODY_SIZE`                     | Largest record the receiver accepts in bytes, under every broker's 8 MiB message limit | `8000000`                                                           |
| `DFE_RECEIVER_NETFLOW_PORT`                      | Host UDP port for the receiver's flow listener on container port 2055 (NetFlow)      | unset, unpublished                                                  |
| `DFE_RECEIVER_OTLP_GRPC_PORT`                    | Host port for the receiver's OTLP gRPC listener (container port 4317)               | unset, unpublished                                                  |
| `DFE_RECEIVER_OTLP_HTTP_PORT`                    | Host port for the receiver's OTLP HTTP listener (container port 4318)               | unset, unpublished                                                  |
| `DFE_RECEIVER_PROMETHEUS_PORT`                   | Receiver Prometheus port                                                             | `9090`                                                              |
| `DFE_RECEIVER_SFLOW_PORT`                        | Host UDP port for the receiver's flow listener on container port 6343 (sFlow)        | unset, unpublished                                                  |
| `DFE_RECEIVER_SYSLOG_TCP_PORT`                   | Host TCP port for the receiver's syslog listener (container port 514)                | unset, unpublished                                                  |
| `DFE_RECEIVER_SYSLOG_TLS_PORT`                   | Host TCP port for the receiver's syslog over TLS listener (container port 6514)      | unset, unpublished                                                  |
| `DFE_RECEIVER_SYSLOG_UDP_PORT`                   | Host UDP port for the receiver's syslog listener (container port 514)                | unset, unpublished                                                  |

Setting a listener's port key publishes it through a fragment `make` writes, so a raw `docker compose` outside `make` doesn't publish it. The listener still has to be enabled in the receiver's config. Flow takes `DFE_RECEIVER_FLOW_ENABLED=true` in `env/receiver.env`.

Syslog and the Vector gRPC listener have no environment key on Docker, because the receiver reads only a fixed set of flat keys when it runs from a config file. Turn them on through the engine, as `make demo` does for syslog: `PUT /api/v1/apps/dfe-receiver/<instance>/config` with `{"changes": {"config.syslog.enabled": true, "config.syslog.accept_unauthenticated": true}}`, then `make apply`. The gRPC listener takes `config.grpc.enabled` the same way. The UDP and plain TCP syslog listeners bind whenever syslog is on and have no handshake to authenticate at, so the receiver will not start without the second key, even when only the TLS port is published.

`DFE_RECEIVER_HTTPS_PORT` publishes TLS ingest to the receiver's HTTP listener, bound to `DFE_INGRESS_BIND_HOST`. dfe-proxy terminates it with the same `console.crt` and `console.key` as the console and forwards to `dfe-receiver:8080`, so callers on the compose network keep posting plain http. It exists only under `DFE_PROXY_TLS=true` and `make` rejects the key without it. A pusher outside the stack connects to the hostname the certificate names and trusts the `ca.crt` beside the pair.

The receiver sees dfe-proxy as the TCP peer, so its `ip_filter` can't tell pushers apart on this port. Its rate limit and auth-failure events key on dfe-proxy, until `server.trusted_proxies` in the receiver's config file lists dfe-proxy's address, the last host of `DFE_NETWORK_SUBNET`. That key has no environment spelling.

A host port under 1024, such as 514, needs a Docker daemon allowed to bind it. Rootless Docker is not, so pick a high port such as 1514 there.

`make` sets `DFE_RECEIVER_DLQ_MODE` from the profile: `file_only` on a direct gRPC profile and empty on Kafka, which keeps the receiver's `cascade` default.

### DFE Transform Elastic

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_TRANSFORM_ELASTIC_VERSION`                  | Version of dfe-transform-elastic to use                                              | none - `make stack` pins it and unset is a hard-fail                                                            |

### DFE Transform Vector

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_TRANSFORM_VECTOR_VERSION`                   | Version of dfe-transform-vector to use                                               | none - `make stack` pins it and unset is a hard-fail                                                            |

### DFE Transform VRL

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_TRANSFORM_VRL_VERSION`                      | Version of dfe-transform-vrl to use                                                  | none - `make stack` pins it and unset is a hard-fail                                                            |

### DFE Engine

The engine reads its settings under `DFE_ENGINE_`, so `env/engine.env` takes those names and any other is ignored. `DFE_GOOGLE_SA_JSON` and `DFE_OIDC_*` are the exception, because a provider file names them.

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_ENGINE_VERSION`                             | Version of dfe-engine to use, which pins the dfe-schemas it ships             | none, `make stack` pins it and unset is a hard-fail                                                           |
| `DFE_ENGINE_PORT`                                | Port used by dfe-engine                                                              | `8003`                                                              |
| `DFE_ENGINE_API_JWT_SECRET`                      | Signs the OIDC sign-in session. dfe-hunt-runner gets it only to clear a startup check | generated by `make init`                                            |
| `DFE_ENGINE_AUTH_BREAKGLASS_PASSWORD`            | In `env/engine.env`. The `breakglass` recovery login, hashed into the deploy repo. `make creds` hands it over | generated by `make init`                                            |
| `DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME`               | In `env/engine.env`. The everyday admin's login name                                 | `admin`                                                             |
| `DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD`           | In `env/engine.env`. That login's password. `make creds` hands it over               | generated by `make init`                                            |
| `DFE_ENGINE_GITOPS_ENABLED`                      | The deploy repo. Off keeps everything as plain files, with no history, no policies and no break-glass login, as its hash lives in the repo. Off is the engine's own default | `true`                                                              |
| `DFE_ENGINE_GITOPS_FORGE_API_BASE`, `DFE_ENGINE_GITOPS_FORGE_PROVIDER` | In `env/engine.env`. The git server's API, so `team` mode opens the PR itself. Without them a change waits on its branch for someone to open one | empty |
| `DFE_ENGINE_GITOPS_MODE`                         | `solo` commits a change straight to the deploy repo's `main`. `team` puts it on a review branch, live once merged, and needs `DFE_ENGINE_GITOPS_REPO_URL` | `solo`                                                              |
| `DFE_ENGINE_GITOPS_REPO_URL`, `DFE_ENGINE_GITOPS_TOKEN`, `DFE_ENGINE_GITOPS_USERNAME` | In `env/engine.env`. The git server holding the deploy repo, which must have a `main` branch. Empty keeps the repo local | empty |
| `DFE_GOOGLE_SA_JSON`                             | In `env/engine.env`. Google service-account JSON, referenced by a provider file's `groups.service_account_json_env` | -                                                                   |
| `DFE_OIDC_<PROVIDER>_CLIENT_ID`, `_CLIENT_SECRET` | In `env/engine.env`. The engine's own OIDC client per provider (DEX, ENTRA, GOOGLE, OKTA), referenced by its file in `/app/config/auth/oidc-providers` | -                                                                   |
| `SSL_CERT_FILE`                                  | In `env/engine.env`. A full CA bundle, for an IdP on a private CA                    | the image's bundle                                                  |
| `DFE_ENGINE_CLICKHOUSE_DEFAULT_TTL_DAYS`         | In `env/engine.env`. Days every time-series table keeps rows, the OTel tables included. 0 disables the default TTL and a source or dfe-schemas TTL overrides it | `90`                                                                |
| `DFE_ENGINE_API_METRICS_BACKEND`                 | In `env/engine.env`. Metrics backend of dfe-engine. `opentelemetry` is dual (push + `/metrics`) | `opentelemetry`                                                     |

A compose file published for `docker compose -f oci://` reads the two below from the shell that runs `up` and nowhere else. The demo file also reads `DFE_SRC_REMOTE`, a mirror to fetch the replay script from when the image holds another version. `docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose run --rm secrets-init login` prints the login the stack holds.

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_ADMIN_NAME`                                 | The everyday admin's login name, which becomes `DFE_ENGINE_AUTH_LOCAL_ADMIN_NAME`. Letters, digits, `.`, `_` and `-`, starting with a letter or digit | `admin`                                                             |
| `DFE_ADMIN_PASSWORD`                             | That login's password, which becomes `DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD`. 12 to 72 bytes of printable characters, not `changeme` | minted at first start                                               |

Both land in the stack's secrets volume, so a later `up` with neither set keeps them and only `down -v` mints afresh. The engine reads a new password when it next starts.

Compose sets these on the engine itself:

| Variable | Why |
|---|---|
| `DFE_ENGINE_ADMIN_LINKS` | The console's links to the published infra UIs |
| `DFE_ENGINE_APP_CONTRACT_DIR` | Where the contracts land, empty where no config renders |
| `DFE_ENGINE_DEPLOYMENT_APP_CONFIG_BASE_DIR`, `DFE_ENGINE_DEPLOYMENT_APP_CONFIG_DIR` | The ConfigMap stand-in. Empty turns the writer off |
| `DFE_ENGINE_DEPLOYMENT_APP_ENV_DIR` | Where the `custom.env` files land, on the read-write `./env` mount |
| `DFE_ENGINE_DEPLOYMENT_PROFILE`, `DFE_ENGINE_PROFILE` | The tier name, which seeds its default app instances. The second is for an older dfe-engine |
| `DFE_ENGINE_DEPLOYMENT_TARGET` | `docker`, which names `make creds` on the login page |
| `DFE_ENGINE_ENV` | Under `production` the engine will not start without real auth. `.env` can set it |
| `DFE_ENGINE_GITOPS_LOCAL_PATH` | The deploy repo, on the config volume |
| `DFE_ENGINE_HUNTS_DIR`, `DFE_ENGINE_HUNTS_RULES_DIR` | Hunts and rules, in the deploy repo's tree with or without a repo, because that is the part dfe-hunt-runner mounts |
| `DFE_ENGINE_HYPERDX_BASE_URL`, `DFE_ENGINE_HYPERDX_ENABLED` | Follow the footprint, like the dfe-hyperdx containers |
| `DFE_ENGINE_SECRETS_PATH` | On the config volume, so the JWT key survives a recreate |
| `DFE_ENGINE_STACK_IMAGES` | Every DFE app image the stack runs, by digest. The stack the console shows is the published one these match, with `DFE_STACK_VERSION` as the offline fallback |
| `DFE_ENGINE_STACK_VERSION`, `DFE_ENGINE_UI_VERSION` | The certified stack and the console version, for the console footer. The second is the UI pin without its digest |
| `DFE_ENGINE_TRANSPORT_BUS_PRESENT`, `DFE_ENGINE_TRANSPORT_DEFAULT` | From the profile. Their defaults are slim's |

The engine is the only writer of `dfe-app-config`, which every app mounts read-only, and each app's base config mounts under the instance overlay. It waits on the contracts, where a failed emit only warns, and on the broker because it creates the topics. Its 540 s `start_period` covers a dead engine's lease (2 x 180 s) plus table creation.

### DFE Hunt Runner

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_HUNT_RUNNER_CLICKHOUSE_PASSWORD`            | Password of `dfe_hunt_runner`, the hunt runner's own ClickHouse user, the engine creates the user on it and the runner connects with it | generated                                                           |

The runner is a console script in the engine's image. It runs SQL built from rule text, so it connects as its own user and reads no `env/*.env`, which keeps the engine's logins out of its environment. It reads hunts and rules from the deploy repo the engine governs and rereads them every poll (`--reload-every 1`, against a default of every 20 ticks). It has no HTTP listener, so its healthcheck is off and its liveness is its ClickHouse lease.

### DFE UI

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_UI_VERSION`                                 | Version of dfe-ui to use                                                             | none - `make stack` pins it and unset is a hard-fail                                                            |
| `DFE_UI_PORT`                                    | Port used by dfe-ui                                                                  | `3000`                                                              |
| `NEXTAUTH_SECRET`                                | In `env/ui.env`. Signs the console's session                                         | generated by `make init`                                            |

Compose points the console at the engine with `INTERNAL_API_URL`, for its server-side calls. `NEXTAUTH_URL` follows `DFE_EXTERNAL_ORIGIN` and `DFE_UI_PORT`, because unset, logout lands on `http://localhost:3000`. The console has no gRPC exporter, so it pushes to the collector's HTTP port. Its image ships no curl, so its healthcheck is node's `fetch` on `/livez`.

### DFE Proxy

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_PROXY_VERSION`                              | The `envoyproxy/envoy` tag dfe-proxy runs                                            | none, `make stack` pins it                                          |

dfe-proxy re-serves dfe-hyperdx on `:8091` with a `frame-ancestors` header so the console can frame it. Compose fills that header's `DFE_HYPERDX_EMBED_ANCESTOR` with the origins allowed, loopback included.

### OTel collector

Every profile declares `otel: true`, which starts a collector that takes the stack's own telemetry over OTLP and writes the `dfe.otel_*` tables dfe-hyperdx reads. `DFE_OTEL_ENABLED=false` turns it off. Its two scrapes are its own metrics on 127.0.0.1:8888 and dfe-hyperdx's at `dfe-hyperdx:8000` and its OTLP ports stay on the Compose network. Full picture, including which services report today: [observability.md](observability.md).

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_OTEL_COLLECTOR_VERSION`                     | Version of otel/opentelemetry-collector-contrib                                      | none - `make stack` pins it and unset is a hard-fail                  |
| `DFE_OTEL_DATABASE`                              | ClickHouse database the collector writes                                             | `dfe`                                                              |
| `DFE_OTEL_HEALTH_PORT`                           | Collector `health_check` host port                                                   | `13133`                                                             |
| `DFE_OTEL_COLLECTOR_LOG_LEVEL`                   | Collector's own log level                                                            | `warn`                                                              |
| `DFE_OTEL_FLUENT_PORT`                           | Collector `fluent_forward` host port, where the daemon sends container stdout        | `24224`                                                             |
| `DFE_CONTAINER_LOGS_ENABLED`                     | Ship DFE container stdout, `false` puts every service back on `json-file`            | `true`                                                              |
| `DFE_CONTAINER_LOG_ADDRESS`                      | Where the DOCKER DAEMON sends it                                                     | `tcp://<DFE_BIND_HOST>:<DFE_OTEL_FLUENT_PORT>`                      |
| `DFE_OTEL_WRITER_CLICKHOUSE_PASSWORD`            | Password of `dfe_otel_writer`, the collector's own ClickHouse user, which the engine creates on it | generated                                                           |

The collector runs with `create_schema=false`, so it waits on the engine, which makes the tables. `/proc` mounts at `/hostfs/proc` for `host_metrics`' CPU scraper. `make` sets `DFE_USAGE_CPU_LIMITS` and `DFE_USAGE_NODE_NAME` for the usage rollup. Where the profile sets `DFE_KAFKA_BOOTSTRAP_SERVERS`, compose passes `config/otel-collector/kafka.yaml` as a second `--config`, whose `kafka_metrics` receiver reads brokers, topics and consumer-group lag every 30s.

### dfe-hyperdx

Every profile declares `hyperdx: true`. `DFE_HYPERDX_ENABLED=false` turns it off and the console then offers no observability views. The toggle starts `dfe-hyperdx` (API + App), the `dfe-hyperdx-proxy` that fronts both origins, a one-shot `dfe-dashboards` that copies the engine's shipped dashboards into a volume, plus `hyperdx-documentdb`, and uses the stack's ClickHouse, bundled or external. `dfe-dashboards` runs the engine image's dashboards module as root, never `dfe-engine run`, so it needs no config, secrets or database.

`hyperdx-documentdb` is PostgreSQL with the DocumentDB extensions and the Mongo-wire gateway dfe-hyperdx talks to, in one container, with its usage telemetry to a third party switched off. The gateway serves TLS only, on a certificate the one-shot `hyperdx-documentdb-tls` mints into a volume on first start and renews once it has 30 days left. It runs as root, since a fresh volume lands root-owned, and leaves the pair to uid 1000, which both documentdb-local and dfe-hyperdx run as. dfe-hyperdx gets only the CA that signed it, verifies the gateway against it and logs in with SCRAM-SHA-256.

Both containers read the pair when they start. `make up` and `make dev` stop the stack first, so they pick up a renewal. A plain `docker compose up -d` on a running stack doesn't, as the one-shot's log says. Run `docker compose restart hyperdx-documentdb`, then `docker compose restart dfe-hyperdx`.

dfe-hyperdx runs in `oidc-proxy` mode, as it does on Kubernetes: it verifies the engine's ES384 token against the engine's JWKS. A caller carrying none is unauthenticated. Signing in to the console is what signs a browser in here: dfe-ui mirrors the session into a `dfe_token` cookie and cookies ignore ports. The engine identifies with a service token of its own, which is how a source added through the console reaches every dfe-hyperdx team. That token's team, `DFE_HYPERDX_TEAM`, holds no connection and no sources, because dfe-hyperdx seeds a team only from a person's login, never from the service token. Every other team gets its connection and sources on its members' first login, from the engine's answer for that member: `main` and `hunts` everywhere, plus the otel and `clickhouse_system` sources on a platform team. Each team gets the shipped dashboards those sources can render. From hyperi-io/dfe-hyperdx#106 on, a login the engine gives no connection is retried on a later request.

The same toggle points the engine at dfe-hyperdx: with it on, the engine receives `DFE_ENGINE_HYPERDX_ENABLED=true` and `DFE_ENGINE_HYPERDX_BASE_URL=http://dfe-hyperdx:8000`, so its `/api/v1/hyperdx/*` surface answers instead of returning `503 hyperdx_absent`.

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_HYPERDX_VERSION`                            | Version of the dfe-hyperdx fork image to use                                         | pinned by `make stack` from the SSoT (fail-loud, like every image)  |
| `DFE_HYPERDX_API_PORT`                           | dfe-hyperdx API host port, on `dfe-hyperdx-proxy`                                        | `8000`                                                              |
| `DFE_HYPERDX_APP_PORT`                           | dfe-hyperdx App UI host port, on `dfe-hyperdx-proxy`                                     | `8090`                                                              |
| `DFE_HYPERDX_EMBED_PORT`                         | Host port of the dfe-hyperdx embed the console frames, on `dfe-proxy`                    | `8091`                                                              |
| `DFE_HYPERDX_APP_URL`                            | Scheme and host only, no port, the browser uses to reach dfe-hyperdx, overrides `DFE_EXTERNAL_ORIGIN` | follows `DFE_EXTERNAL_ORIGIN`                                       |
| `DFE_HYPERDX_BASE_URL`                           | Where the ENGINE reaches dfe-hyperdx, name an external one here                          | `http://dfe-hyperdx:8000`                                           |
| `DFE_HYPERDX_TEAM`                               | Team name when the token has no group claim                                      | `dfe`                                                               |
| `DFE_QUERY_READER_CLICKHOUSE_PASSWORD`           | Password of `dfe_query_reader`, the platform reader dfe-hyperdx's seeded connection uses, which the engine creates on it | generated                                                           |
| `USAGE_STATS_ENABLED`                            | `true` sends upstream HyperDX's usage stats to `in-otel.hyperdx.io`, a third party. Upstream's own default is on | `false`                                                             |
| `NEXT_PUBLIC_THEME`                              | In `env/hyperdx.env`. UI theme: `dfe`, `hyperdx` or `clickstack`                     | `dfe`                                                               |
| `HYPERDX_API_KEY`                                | In `env/hyperdx.env`. Ships dfe-hyperdx's own logs over OTLP when set                    | unset                                                               |
| `HYPERDX_LOG_LEVEL`                              | In `env/hyperdx.env`. dfe-hyperdx API log level                                          | `info`                                                              |
| `HYPERDX_DOCUMENTDB_USER`                        | DocumentDB login dfe-hyperdx uses                                                        | `hyperdx`                                                           |
| `HYPERDX_DOCUMENTDB_PASSWORD`                    | Password for that login                                                              | `hyperdx`                                                           |
| `EXPRESS_SESSION_SECRET`                         | In `env/hyperdx.env`. Signs dfe-hyperdx's session cookie                                 | generated by `make init`, unset otherwise, which `make post` fails  |
| `TOKEN_ENCRYPTION_KEY`                           | In `env/hyperdx.env`. Encrypts the third-party tokens dfe-hyperdx stores, 64 hex chars   | generated by `make init`, unset (plain text) otherwise, which `make post` fails |
| `HYPERDX_DOCUMENTDB_VERSION`                     | `documentdb-local` image version, which `make stack` sets from the DFE stack SSoT once it has one | pinned in `docker-compose.yml`                                      |

`hyperdx-documentdb` has `DOCUMENTDB_USAGE_TELEMETRY` off, as upstream reports to a third party hourly. Its 128 MB `shared_buffers` run inside the service limit, its data directory is pre-initialised so a first start skips initdb and its image's own probe is retuned to gate startup. Compose gives the password a default because a `:?` would break `make down`, and `make init` mints the real one.

`dfe-hyperdx` mounts only the CA from `hyperdx-documentdb-tls`, never the gateway's key. `DASHBOARD_PROVISIONER_DIR` starts the provisioner, which reruns each minute and skips a dashboard when the team lacks its source. `HYPERDX_API_PORT` and `HYPERDX_APP_PORT` are the container ports dfe-proxy dials by name. `NEXT_PUBLIC_DFE_UI_BASE_URL` is where the embedded dfe-hyperdx opens a created rule.

### Infra UI authentication (opt-in)

Arms an oauth2-proxy per infra-UI origin, see [auth-profile.md](auth-profile.md). Off by default and no other profile may require an issuer.

| Variable                                         | Use                                                                                  | Default                                                             |
|--------------------------------------------------|--------------------------------------------------------------------------------------|---------------------------------------------------------------------|
| `DFE_AUTH_ENABLED`                               | Arm the `auth` compose profile, the `auth` footprint key in `service_profiles.yaml`   | `false`                                                             |
| `DFE_OIDC_ISSUER_URL`                            | OIDC issuer, required when the profile is armed                                      | -                                                                   |
| `DFE_OIDC_CLIENT_ID`                             | OAuth client id, required when the profile is armed                                  | -                                                                   |
| `DFE_OIDC_CLIENT_SECRET`                         | OAuth client secret, required when the profile is armed                              | -                                                                   |
| `DFE_OIDC_ALLOWED_GROUPS`                        | Groups allowed through the gate. Blank means authn alone and is rejected              | `dfe-infra,dfe-admin`                                               |
| `DFE_OIDC_EMAIL_DOMAINS`                         | Extra email-domain restriction on top of the group check                             | `*`                                                                 |
| `DFE_OAUTH2_PROXY_COOKIE_SECRET`                 | Session cookie key, shared by all three proxies. `make init` generates 32 characters, which oauth2-proxy decodes to a 24-byte key | generated                                                           |
| `DFE_OAUTH2_PROXY_COOKIE_DOMAIN`                 | Cookie domain. Blank is a host-only cookie, which shares one session across the box  | blank                                                               |
| `DFE_OAUTH2_PROXY_COOKIE_SECURE`                 | Set the Secure cookie flag. `true` on plain HTTP loops the sign-in, so set it only where the gates serve https, which console TLS does | `true` under console TLS, else `false` |
| `DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN`               | Scheme and host only, no port, the OAuth redirect URLs are built from. Overrides `DFE_EXTERNAL_ORIGIN` | follows `DFE_EXTERNAL_ORIGIN`                                       |
| `DFE_OAUTH2_PROXY_VERSION`                       | Override the oauth2-proxy image pin. Not SSoT-derived, so keep the `tag@sha256` form | pinned in `compose/oauth2-proxy.yml`                                |

## App contracts, and the custom environment the console writes

The console's app settings page reports what an app can be configured with and reads that from the app itself rather than from a list the engine keeps. One `contract-<app>` one-shot per app runs that app's pinned image, writes its config schema and capability catalogue into the shared content volume as root, since a fresh named volume lands root-owned, beside a `source.json` naming the image it ran and exits. The engine reads them at `DFE_ENGINE_APP_CONTRACT_DIR`. The one-shot emits into `<app>.new` and swaps that in whole, because the volume outlives a release. An app that can't emit leaves its contract absent, last release's included. The engine starts anyway, so a settings page with nothing on it for one app means that app's one-shot logged a failure: `docker compose logs contract-<app>`.

A setting the app's own schema doesn't declare is written as an environment variable instead, into a file called after the Compose service: `env/dfe-loader.custom.env`, beside the `env/loader.env` that `make init` creates. Each app reads both, the custom file second, so a custom key beats the same key in the operator's file. The `environment:` block in `docker-compose.yml` beats both, which is what keeps a custom key from taking over the broker address or the warehouse credentials. Neither file has to exist.

A per-source instance such as `dfe-transform-vrl-<source>` reads its app's custom file and then its own, `env/dfe-transform-vrl-<source>.custom.env`, so a key set on one source reaches that source's container alone. `make apply SERVICES=dfe-transform-vrl-<source>` recreates it, the command the engine's response names.

The engine alone writes `*.custom.env` and only for a service it renders. A key you set by hand goes in the operator's file.

**A custom env write needs `make apply SERVICES=<service>`, not a restart.** Compose reads `env_file` when it creates a container, so `docker compose restart` keeps the environment the container had. A bare `docker compose up -d` misses what make resolves from the profile, the broker address included. Add `--env-file .env --env-file .tmp/profile.env` to hand it the same values, once a `make` target has resolved the profile.

The engine writes those files into the `env/` directory of the checkout it is started from: `DFE_ENGINE_DEPLOYMENT_APP_ENV_DIR` names it (`/app/app-env` inside the container, the sibling of `DFE_ENGINE_DEPLOYMENT_APP_CONFIG_DIR`) and it is a read-write bind mount of `./env`, so the deployment's own working tree is what changes when an operator saves a setting.

The engine runs as its image's user, not yours, so the two meet on a group. `make init` (and every start target) makes `env/` group-writable and setgid, the engine container gets the checkout's group through `group_add` (`DFE_DEV_GID`, which the Makefile sets to `id -g`), and each custom file is written `0640` in that group. Compose run by anyone in that group reads it, and nobody else on the host does. A bare `docker compose` without make adds group `1000`. When the engine can't give a file the directory's group, its log says so and names the fix.

## Default Ports

| Port  | Service              | Protocol           |
|-------|----------------------|--------------------|
| 3000  | dfe-proxy            | Web UI (envoy fronts dfe-ui, which publishes no host port) |
| 8000  | dfe-hyperdx-proxy    | dfe-hyperdx API        |
| 8003  | dfe-engine           | HTTP API           |
| 8080  | dfe-receiver         | HTTP ingest        |
| 8081  | Kafbat               | Web UI             |
| 8090  | dfe-hyperdx-proxy    | dfe-hyperdx App UI     |
| 8091  | dfe-proxy            | dfe-hyperdx, as the console frames it |
| 8123  | ClickHouse           | HTTP API           |
| 9000  | ClickHouse           | Native protocol    |
| 9090  | dfe-receiver         | Prometheus metrics |
| 9091  | dfe-loader           | Prometheus metrics |
| 9093  | dfe-archiver         | Prometheus metrics |
| 13133 | otel-collector       | health_check       |
| 24224 | otel-collector       | fluent_forward, from the Docker daemon |
| 19092 | Kafka (any backend)  | Plaintext host     |

The receiver's other listeners publish once their port key is set: 4317 (OTLP gRPC), 4318 (OTLP HTTP), 5044 (Beats), 6000 (Vector gRPC), 8088 (HEC), 514 UDP and TCP and 6514 (syslog) and 2055, 4739 and 6343 UDP (flow).

One dfe-fetcher container polls every fetcher source, and each transform runs one instance per source. Neither publishes a host port.

## ClickHouse Schema

**dfe-engine is the schema authority.** It ships `/app/schemas` inside its own image (pinned by `DFE_ENGINE_VERSION`) and creates the ClickHouse objects at startup. The loader pre-warms those schemas into its cache. Nothing in this repo provisions tables.

- `dfe` - master database for all DFE related tables
- `dfe.main` - catch-all for unrouted events, carrying `_tags` (JSON) among
  the profile columns

That last detail matters more than it looks: the e2e suite and the power-on self
test both identify their own rows by reading `_tags.marker` back out. If a
deployment provisions a schema without `_tags`, both will correctly refuse to
claim they verified anything.

## Container Images

The DFE images are published from the component repos and `make stack` pins each from the stack SSoT:

- `ghcr.io/hyperi-io/dfe-archiver`
- `ghcr.io/hyperi-io/dfe-engine`
- `ghcr.io/hyperi-io/dfe-fetcher`
- `ghcr.io/hyperi-io/dfe-hyperdx`
- `ghcr.io/hyperi-io/dfe-loader`
- `ghcr.io/hyperi-io/dfe-receiver`
- `ghcr.io/hyperi-io/dfe-transform-elastic`
- `ghcr.io/hyperi-io/dfe-transform-vector`
- `ghcr.io/hyperi-io/dfe-transform-vrl`
- `ghcr.io/hyperi-io/dfe-ui`

This repo publishes `ghcr.io/hyperi-io/dfe-docker`, the image that sets up a folder and the compose files under its `compose`, `demo` and `demo-<pack>` tags. The third-party images are `clickhouse/clickhouse-server`, `quay.io/strimzi/kafka`, `redpandadata/redpanda`, `ghcr.io/kafbat/kafka-ui`, `envoyproxy/envoy`, `otel/opentelemetry-collector-contrib`, `ghcr.io/openconfig/gnmic`, `ghcr.io/documentdb/documentdb/documentdb-local` and `quay.io/oauth2-proxy/oauth2-proxy`. The compose files name each with the variable that pins it.


## Related

- [deploying.md](deploying.md) -- the dial, pinning, upgrades
- [operating.md](operating.md) -- what these settings mean in production
- [observability.md](observability.md) -- the self-monitoring variables in context
