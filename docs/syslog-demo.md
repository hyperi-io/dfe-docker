<!--
Project:   dfe-docker
File:      docs/syslog-demo.md
Purpose:   The firewall syslog demo: what make demo runs, installs and prints
Language:  Markdown

License:   BUSL-1.1
Copyright: (c) 2026 HYPERI PTY LIMITED
-->

# Raw syslog, parsed per device

`make demo` streams Cisco ASA and FortiGate firewall logs into the running stack as raw syslog. dfe-transform-elastic works out which device sent each line, parses it and lands it in that device's own table. Palo Alto and Cisco IOS wait on [dfe-transform-elastic#133](https://github.com/hyperi-io/dfe-transform-elastic/issues/133).

## Running it

It needs a profile that runs dfe-transform-elastic per source, which is `single` (the default). With no dfe-receiver running, `make demo` does the `make up` steps first. It rejects a profile without dfe-transform-elastic before it starts anything. With the core footprint switched off by `DFE_CORE_ENABLED=false`, it rejects it only once the stack is up. It never moves a stack whose dfe-receiver is running to another profile.

```bash
git clone https://github.com/hyperi-io/dfe-docker && cd dfe-docker
make demo                      # 20 lines a second over TCP, until you stop it or the receiver restarts
make demo DEMO_RATE=100        # replaces a running stream with a faster one
make demo-stop                 # removes the demo, as do `make down`, `up`, `ci` and `dev`
```

## What it installs

The demo is one set of pieces, listed in [`resources/demo/demo.json`](../resources/demo/demo.json). `make demo` installs all of it and `make demo-stop` removes all of it but the last two rows. It removes only what its own record says it created, and `make demo` stops before creating anything where a name it needs is already taken. A source, rule or hunt that is no longer as the demo made it is left and named. So is a dashboard or saved search that was saved again or given an alert, though `make demo-stop` doesn't fail for it. Delete or rename it before the next `make demo`.

Anything else `make demo-stop` has to leave makes it fail, and it names each one. Fix what it names and run it again. `make down` carries on regardless. A container under the stream's or pruner's name is removed only if this checkout started it.

dfe-receiver's syslog listener stays on after `make demo-stop`, on port 514 of the stack's network, and on a host port only where you publish one. A re-run never duplicates a piece. A piece that fails to install takes the rest out again, bar a fetcher, which is skipped. `make up` installs none of it.

| Piece | Where | What it is |
|-------|-------|------------|
| Sources | [`resources/demo/sources/`](../resources/demo/sources/) | One `POST /sources` body per file: the `demo-syslog` intake, the `cisco-asa` and `fortinet` tables, and two fetchers |
| Fetchers | `feodo-c2`, `component-releases` | Pull beside the receiver's push. `feodo-c2` takes the abuse.ch Feodo Tracker botnet command-and-control blocklist every 5 minutes as one snapshot a poll. Its rows land in `dfe.feodo-c2`. `component-releases` takes the latest GitHub release of each public DFE component every 15 minutes, to stay inside GitHub's 60 unauthenticated requests an hour |
| Archive | `demo-syslog` has `archive: true` | On a Kafka profile dfe-archiver writes the raw syslog lines to the `archiver-data` volume (`file:///var/lib/dfe-archiver/archive`). dfe-archiver has no retention of its own, so the pack runs a pruner that every 5 minutes cuts the demo's own files back to 15 minutes and 200 MB. Where the profile runs no archiver, the Source is created without archiving |
| Console | [`resources/demo/console/`](../resources/demo/console/) | A dashboard per source and one for the stack's health and saved searches with a live tail for each streamed source. Every name starts `demo-` |
| Hunts and rules | [`resources/demo/hunts/`](../resources/demo/hunts/), [`resources/demo/rules/`](../resources/demo/rules/) | Failed logons on the Cisco ASAs and denied SSH on the FortiGates, each a rule and the hunt that runs it |
| Setup | org `demo`, admin `ops`, account `demo-analyst` | The engine opens every console page on its setup wizard until the deployment has an org and an admin besides the bootstrap one. `make demo` creates `ops`, the starter admin of `make accounts`, while the engine still asks for one, and `make creds` prints its password. In the published demo nobody holds its password, so don't retire the bootstrap admin there: only the break-glass login would be left. `make demo-stop` leaves all three |
| Tables | `dfe.cisco-asa`, `dfe.fortinet`, `dfe.demo-syslog`, `dfe.component-releases`, `dfe.feodo-c2` | `make demo-stop` leaves them, with their rows, because only the engine issues ClickHouse DDL and it never drops a table. The next `make demo` goes on in them. `make clean` removes them with all the stack's other data, except under `DFE_DATA_ROOT`, where the files stay on disk |

## What a run does

Each device loops over the sample lines in [`resources/demo/events/<source>/`](../resources/demo/events/), which `python3 resources/demo/events/generate.py` regenerates. The run turns on dfe-receiver's syslog listener (UDP and TCP on port 514) and recreates what that changes. It returns once every device table has rows loaded since the stream started and the archive holds a file written since then, and leaves the stream running:

```console
demo -   console demo-cisco-asa: https://localhost:8090/dashboards/<id>
demo -   console demo-feodo-c2-all: https://localhost:8090/search/<id>
demo -   dfe.cisco-asa: +N rows
demo -   dfe.fortinet: +N rows
demo -   dfe.demo-syslog: +0 rows
demo -   dfe.main: +0 rows
demo -   dfe.component-releases: 0 rows
demo -   dfe.feodo-c2: 0 rows
demo - WARNING no rows in 'dfe.component-releases' yet. A fetcher's first poll waits 900s and none land when the stack has no egress to its upstream
demo - WARNING no rows in 'dfe.feodo-c2' yet. A fetcher's first poll waits 300s and none land when the stack has no egress to its upstream
demo -   dfe-archiver archive of demo-syslog: N files
demo -     demo-syslog_land/default/2026/11/03/01-0001-<id>.jsonl.zst  77645 bytes
demo -     first line of the newest: {"message":"%ASA-6-302014: Teardown TCP connection ...
demo - PASS every vendor table gained rows and the archiver wrote files, ready to query in the console's Search. The stream runs until `make demo-stop` or a receiver restart
```

`dfe.component-releases` fills about 15 minutes in and the demo doesn't wait for it: an empty fetcher table only warns. A fetcher the profile can't run or the engine can't set up is skipped with a WARNING while the firewall stream runs on. A stack with the console's Search switched off gets no console pieces.

`dfe.demo-syslog` holds the lines no detector claimed. The replay script comes from the dfe-transform-elastic release the stack pins. The dfe-docker image holds it for the stack it was built with. Any other stack, and a clone, fetches it from GitHub. A fetched copy runs only when the pin carries a digest, the copy is the commit that image was built from and its files are unchanged. The demo needs a release with agentless detection and creates none of its pieces on one without it. A `make dev` stack takes `make demo DEV=1`, which reads the script from `DFE_SRC_ROOT` when that is set.

## Related

- [Taking DFE for a first look](evaluating.md): the stack this demo runs on, and the published demos.
