<!--
Project:   dfe-docker
File:      docs/evaluating.md
Purpose:   First look at DFE - get one event through the pipeline and see it
Language:  Markdown

License:   BUSL-1.1
Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Taking DFE for a first look

**This applies to you if** you want to see DFE actually work - on your laptop, a
demo box, or a proof of concept - without committing to anything yet.

The goal here is narrow and worth stating: get one event in one end and see it
come out the other. Everything else can wait.

## What you need

- Docker Engine and Docker Compose at the `min_engine` and `min_compose` a release's `quickstart.json` names for the one-line installs. The rest need only the oldest Compose that reads every feature in `COMPOSE_FEATURES` (`scripts/quickstart_json.py`)
- make, git and Python 3 (standard library only), for a clone. Nothing under "With only Docker" needs them
- Network access to `ghcr.io`, Docker Hub and `gcr.io`, with no login for any. `KAFKA_BACKEND=apache` and the `auth` profile also pull from `quay.io`. `make demo` in a clone also fetches from `github.com/hyperi-io`
- About 2.5 GB of RAM free: that is the default stack at idle. Its memory limits are ceilings, not reservations, see [configuration](configuration.md)
- 8 GiB of memory for Docker to run the demo, which CI holds the published demo to. Docker Desktop's default is half the host's memory, so a 16 GB laptop has it. On Windows with WSL 2, WSL sets it, to half as well. `memory=` under `[wsl2]` in `%UserProfile%\.wslconfig` changes it

## With only Docker

Before each command Compose lists the variables the file reads and asks to proceed. Enter carries on. With no terminal it cancels.

```bash
docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose up -d
docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose run --rm secrets-init login
```

That is the `single` stack, as Compose project `dfe`, from a compose file each release publishes beside the dfe-docker image (`:compose-<version>` keeps to one release). The file names no secret: the stack mints them at first start into a volume of its own, which `down -v` deletes. Point your browser to http://localhost:3000 and log in with the name and password the second command prints. The console makes you change the password at first login. Every port it publishes listens on 127.0.0.1 only. `docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose down` stops it and keeps the data.

To choose your own, see [Choosing the admin login](#choosing-the-admin-login).

```bash
docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo up -d
docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo run --rm secrets-init login
```

The demo is the same stack as its own project (`dfe-demo`). At first start it seeds the demo's sources, dashboards and saved searches, then streams the [Cisco ASA and FortiGate syslog](syslog-demo.md) without stopping, beside two fetchers. It takes the same ports, so stop the stack above first. `docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo down -v` removes all of it.

Three more demos take the same two commands with the tag swapped, each as its own project on the same ports, so run one at a time: `:demo-cyber` (identity, EDR and firewall events, with the rules and hunts a SOC runs over them), `:demo-theatre` (live air and sea tracks, the picture as it is now and as it was) and `:demo-telco` (BGP updates, RAN KPIs and core probes, what a NOC watches).

For a folder you can edit, the dfe-docker image sets one up holding the compose files, config and `.env`, which takes any profile and setting. In an empty folder. On Windows, use PowerShell: `${PWD}` works there and in bash and zsh, but not in cmd.exe.

```bash
docker run --rm -v "${PWD}:/dfe" ghcr.io/hyperi-io/dfe-docker init
docker compose up -d
```

`init` copies the compose files, config and templates in, writes `.env` and `env/` with fresh secrets, pins the newest published stack by digest and ends `.env` with what a plain `docker compose` needs. It sets up `single` and `--profile` picks another. On a Linux host the files belong to the folder's owner. `ghcr.io/hyperi-io/dfe-docker:<version>` installs the stack that release was cut against, every time.

The same image runs the rest, in the same folder:

| Command | What it does |
|---|---|
| `login` | Prints the access summary. With `docker run -t` it prints the admin password as well |
| `init --upgrade` | Copies the tree again and re-pins the stack, keeping every secret and setting. `--stack X.Y.Z` names the stack. Run the folder's own `demo-stop` first if its demo is installed, as [deploying.md](deploying.md#what-an-upgrade-keeps) says. Plain `init` rejects a folder that holds an install |
| `apply` | Rewrites the compose settings after an edit to `.env` or after the console adds or deletes a source. Run `docker compose up -d --remove-orphans` after it |
| `certs` | Mints the console certificate `DFE_PROXY_TLS=true` needs |

Stopping an upgrade puts the folder back as it was. Run a killed upgrade again to finish it: `.dfe-upgrade-kept/` holds the files it replaced, and a second failure saves newer changes in `.dfe-upgrade-replaced-<time>/`. A running `make demo`, `make ci` or upgrade blocks another upgrade.

Edit settings above the `## BEGIN dfe-docker` block in `.env`. `apply` rewrites the block and `--upgrade` replaces `config/`. `docker compose --profile '*' down` stops everything and `-v` deletes the data.

The demo needs the stack up, the Docker socket and the folder at its own path, because compose in the container hands the Docker host the paths it sees. That is Linux, macOS or a WSL shell on Windows:

```bash
docker run --rm -v "${PWD}:${PWD}" -w "${PWD}" -v /var/run/docker.sock:/var/run/docker.sock ghcr.io/hyperi-io/dfe-docker demo
```

The same command with `demo-stop` takes it out, which `docker compose down` needs first. It names anything it has to leave.

## Choosing the admin login

The published files take the admin's name and password from the shell, set `DFE_ADMIN_NAME` and `DFE_ADMIN_PASSWORD` in the shell that runs `up`. Both are optional.

```bash
DFE_ADMIN_NAME=ada DFE_ADMIN_PASSWORD='a long passphrase' docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose up -d
```

In PowerShell, set `$env:DFE_ADMIN_NAME` and `$env:DFE_ADMIN_PASSWORD` first. The login command then prints what you chose and the console still makes you change the password at first login. A password is 12 to 72 bytes of printable characters and is not `changeme`. A name starts with a letter or digit and holds letters, digits, `.`, `_` and `-`. A value the engine would refuse fails the secrets-init step and `docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:compose logs secrets-init` names the variable. Typed on a command line, the password stays in your shell history and it stays in the stopped secrets-init container's environment, where `docker inspect` shows it, until `down` removes the container.

The volume keeps the login, so a later `up` with neither variable set leaves it alone. A new password replaces the stored one and the engine reads it when it next starts, so add `up -d --force-recreate secrets-init dfe-engine` to the command that sets it. A new name adds that account and the old one stays.

## Raising the broker's memory

A published file fixes the broker's memory limit at `8G`. It is a ceiling and not a reservation: the broker's own allocation stays at `1G`. The broker gets the limit less the host's `vm.min_free_kbytes` reserve, so it starts with its full `1G` on a host that reserves up to 7G. A host reserving more leaves it less, and under 512M the broker refuses to start. Its log names the `DFE_BROKER_MEMORY` that restores the full `1G`. Put that figure in `memory` in a file called `broker-memory.yaml` and add the file after the published one on every `up`, or the broker is recreated at `8G`:

```yaml
services:
  kafka-redpanda:
    deploy:
      resources:
        limits:
          memory: 12G
```

```bash
docker compose -f oci://ghcr.io/hyperi-io/dfe-docker:demo -f broker-memory.yaml up -d
```

Every other limit stays at its published value. The full list is in [configuration](configuration.md).

## Getting it running

```bash
make up                          # single, newest published stable stack
make up PROFILE=slim             # the lighter gRPC profile
make up VERSION=<stack version>  # an older stack
```

`make up` creates `.env` and `env/`, generates the secrets, pins every image from the DFE stack manifest, starts the stack and prints the console login. Its first line says the profile and stack in use. `PROFILE=` and `VERSION=` are written to `.env`, so the next `make up` keeps them.

The stack will not start on unpinned images, so it never quietly pulls `latest`, which is why `make up` pins first. On something you might later deploy, "which image am I running?" should never have a vague answer. `make init` and `make stack VERSION=X.Y.Z` do the two steps by hand.

`make up` finishes by running the power-on self test, which injects a few marked events and proves they reached ClickHouse. If it prints `PASS`, the pipeline works - you have seen the thing you came to see.

```bash
make down    # stop the containers, keep the data
make clean   # stop everything and DELETE the volumes, including ClickHouse
```

`make clean` really does delete the warehouse. On a laptop that is usually what you want. Anywhere else, read it twice.

## Seeing your own data go through

Send an event to dfe-receiver, which every profile runs. The self test `make up` ran made an ingest credential, so the receiver takes only its bearer token, which is in `.tmp/ingest-token` ([seeding](seeding.md#sending-events-and-the-ingest-credential)):

```bash
printf 'Authorization: Bearer %s\n' "$(cat .tmp/ingest-token)" |
  curl -X POST http://localhost:8080/ingest \
    -H @- \
    -H 'Content-Type: application/json' \
    -d '{"_source":"main","message":"hello dfe"}'
```

A stack has no ingest credential until `make post`, `make events` or `make test-source` makes one, so one from the published files takes the same request without the `Authorization` header. `DFE_POST_ENABLED=false` doesn't remove a credential already made.

Then look for it. The ClickHouse container holds the password, so it stays off your command line:

```bash
docker exec dfe-clickhouse clickhouse-client --query \
  "SELECT * FROM dfe.main ORDER BY _timestamp_load DESC LIMIT 5 FORMAT Vertical"
```

A stack from the published compose files keeps the password in a file in that container, so read it there first. The published demo prefixes its containers with `demo-`, so there the name is `demo-dfe-clickhouse`:

```bash
docker exec dfe-clickhouse sh -c 'set -a; . /run/dfe-secrets/env
  clickhouse-client --query "SELECT * FROM dfe.main ORDER BY _timestamp_load DESC LIMIT 5 FORMAT Vertical"'
```

`_source` is what routes the event - the loader writes it to
`<database>.<_source>`, so `"_source":"main"` lands in `dfe.main`.

It will not appear instantly. The pipeline is asynchronous, Kafka most of all. A couple of seconds is normal.

To send your own data, such as syslog, Filebeat or an OpenTelemetry Collector, follow [the worked examples](../examples/README.md).

## Raw syslog, parsed per device

`make demo` streams Cisco ASA and FortiGate firewall logs into the running stack as raw syslog, each device parsed into its own table. [The firewall syslog demo](syslog-demo.md) says how to run it, what it installs and what it prints.

## What you are looking at

| Where | What |
|-------|------|
| http://localhost:3000 | The DFE console |
| http://localhost:8081 | Kafka UI (topics, consumer groups, lag) |
| http://localhost:8123 | ClickHouse HTTP |
| http://localhost:8003 | dfe-engine API |

`make up`, `make ci` and `make dev` serve the console over TLS, so its link there is https://localhost:3000, and `certs/ca.crt` is the certificate authority to trust once ([console TLS](configuration.md#console-tls)). The published compose files serve plain http.

The console asks for a login and its Search views take the same one. Kafbat asks for none and ClickHouse takes the password `make init` generated. `make creds` prints the console login again.

The ingest ports bind all interfaces so anything can push to them. Everything
else -- every web UI included -- binds loopback by default, so the four links
above work on this box and nowhere else. `DFE_BIND_SCOPE=all` publishes the UIs
on every interface, and needs `DFE_EXTERNAL_ORIGIN` set to the address browsers
use -- `make` stops and says so otherwise. Read the auth section of
[operating.md](operating.md) before you widen anything.

It **is** the same image, from the same registry, that a Kubernetes deployment
would run. There is no separate "demo build" - what you are evaluating is the
real thing, packaged differently.

It is **not** secured, though it is not open either. `make init` mints two logins - `admin` for the console and the engine API and `breakglass` for recovery - and generates ClickHouse's password with them. `make creds` prints the admin one on a terminal and names the `env/engine.env` key holding the other. `access-summary.md`, written beside `.env` and readable only by you, holds both. Kafbat answers anyone who can reach it. The `auth` profile adds an OIDC sign-in to Kafbat and the console's Search origins. The published compose files serve no TLS. `make up` serves the console over [console TLS](configuration.md#console-tls) with a certificate it mints, which encrypts the link and doesn't limit who can reach it. Plain http is fine on your machine and on a throwaway demo box. It is not fine on anything reachable by people you have not met.

If the proof of concept goes well and the box becomes something real - even
something small - read [operating.md](operating.md) before it does. Small is
still production, and the defaults here are tuned for a laptop.

## Where next

| You want to | Read |
|-------------|------|
| Understand how the pieces fit | [architecture.md](architecture.md) |
| Run this where others depend on it | [operating.md](operating.md) |
| Stand up a deployment or upgrade one | [deploying.md](deploying.md) |
| Know what the stack reports about itself | [observability.md](observability.md) |
| Look up a variable or a port | [configuration.md](configuration.md) |
| Work on a DFE component | [developing.md](developing.md) |
| Work out why something is broken | [troubleshooting.md](troubleshooting.md) |
