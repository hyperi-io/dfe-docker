# dfe-docker self-update daemon

A systemd timer that keeps a single-VM deployment on the newest published stack, so nobody has to log in to move it. It is opt-in: a box stays where `make stack VERSION=X.Y.Z && make ci` put it unless this is installed. It moves between whole signed stacks, one upgrade edge per tick, where watchtower would bump container tags one at a time.

## What a tick does

A tick runs 10 minutes after boot, then every hour:

1. Takes `.dfe-stack.lock`, the lock `make proof`, `make ci` and `make demo` hold. If it is held the tick logs `skipping this tick` and exits 0, or 1 while an update is unfinished, because its `make ci` would take down the other run's stack.
2. Lists the stack-manifest tags with `oras repo tags` and picks the highest stable version.
3. Compares it to `DFE_STACK_VERSION` in `.env`, else `.dfe-stack-applied`. The same version only fast-forwards the checkout and restarts nothing. A lower version is refused, because a box installed from a cut branch can sit ahead of the newest published stack.
4. A higher version is reached one upgrade edge per tick, after a health check on the running stack. See [Walking the upgrade graph](#walking-the-upgrade-graph).
5. A streaming `make demo` pack holds the move, see [A running demo pack](#a-running-demo-pack). Otherwise the tick runs `git pull --ff-only`, `make init`, `make stack VERSION=<next>` and `make ci`, then records the version it reached. The box counts as moved only when all of them finish, see [A failed update](#a-failed-update).
6. After `make ci` and its self test pass, removes the images the previous pin used. Before the re-pin the tick lists every image `docker compose config --images` resolves to across all profiles. Once the update succeeds it runs `docker image rm` on each that the new stack no longer names and no container, running or stopped, still uses. Images pulled by hand are never touched and a failed or refused update removes nothing. A removal that errors logs a `warning:` line and the update still counts as succeeded.

A failure exits non-zero, so systemd marks the unit failed and a later tick retries. `make ci` pulls the images before it stops the stack, so a failed pull leaves the running stack up, unless `DFE_UPDATE_WIPE_STATE=1` has already cleared it. Output reaches the journal as it happens: `journalctl -u dfe-docker-update -f`.

A stack is images plus the compose that runs them, so the tick fast-forwards the checkout before pinning. It pulls the branch the checkout is on, which is the newest compose on that branch and not one tied to the stack version.

A tree with uncommitted changes to tracked files is refused rather than pulled over. `.env`, `env/`, `deployment.yaml` and the state file are gitignored, so a deployed box should be clean. The pull needs a credential for the remote and fails the tick without one.

`make init` adds any generated secret the new version needs and never overwrites a value, so an existing `.env` and `env/` carry over as they are.

## Walking the upgrade graph

Each stack's signed manifest carries `dfe-upgrade-graph.json`, an edge into every stack from each one its `stack.previous` names. The tick reads the newest stack's graph, picks the route with the fewest pre-release stops and then the fewest hops, as `dfe-stack route` does, and applies its first edge only. So a gap of two stacks takes two ticks. The log lists every edge as TESTED, where an upgrade gate ran it, or DECLARED, and a DECLARED edge is taken with a `warning:` line.

Without `DFE_UPDATE_ALLOW_PRERELEASE=1` every stop is a release or a re-cut such as `2.2.2-fix.1`. A withdrawn stack can start a route but is never a stop or a target, so the tick aims at the newest stack the newest graph doesn't list as withdrawn. No route, or an applied version the graph doesn't list, logs one `refusing` line and changes nothing. It exits 0, or 1 while an update is unfinished. Only a box with no `.env` pin, no state file and no unfinished install takes the target directly. A failed first install walks its route from the stack it started.

Before leaving a stack the tick runs `make post DFE_POST_INGEST_ONLY=1`, which checks that events sent in come back out, that a Redpanda broker is running and its licence reports no violation (with `KAFKA_BACKEND=apache` only the events check sees a dead broker), so a broker that is down holds the upgrade, and that no secret is left for a restack to break (`DFE_UPDATE_WIPE_STATE=1` drops what its wipe clears, and `DFE_POST_ENABLED=false` skips the events check alone). A failure still fast-forwards the checkout, then exits non-zero with the stack unchanged. `DFE_UPDATE_REQUIRE_PROOF=1` also waits for `.dfe-proof-passed` to name the applied stack. That wait exits 0, so a proof the update starts with `OnSuccess=` runs again.

## A failed update

Just before `make stack`, the first step that changes what the box runs, the tick writes `.dfe-update-pending` naming the version it left, the one it moves to and the attempt. It removes the file when the update finishes. A failed `git pull` or `make init` comes before the file, changes no pin and is retried every tick. While the file is there the box counts as still on the old version, whatever `.env` says, and every tick exits non-zero. The journal line names the step that failed.

The next tick tries again at once. After a second failure it waits 2 hours, then 4, 8 and 16, then tries daily. A tick inside the wait changes nothing and says when the next try is due. A retry skips the health check, which the box passed before the first try and can't pass half updated. A different next stack starts the count again.

Every route starts from the last stack the box finished, never from the one that failed, except after a failed first install, which starts from the stack it tried. So once the failed stack is withdrawn, the box moves on when a newer stack declares an edge from the finished one. An update never goes back: no hop goes below the last stack the box started, which may have changed the data. With no route every tick exits non-zero until you settle it by hand.

A `make stack VERSION=X.Y.Z` by hand that moves the pin writes the same file, so an upgrade that never starts isn't counted as applied. `VERSION=latest` and `VERSION=rc` write none, and a file already there changes only for a higher version.

With `DFE_POST_ENABLED=false` the tick starts the new stack and can't test it, so the file stays and the tick exits non-zero. Later ticks don't restart it. Switch the self test on for the next tick to run it again and settle it.

To settle it by hand, or to try again without the wait, run `make stack VERSION=X.Y.Z` and `make ci`, naming the failed stack or a newer one. The file goes when a `make ci` of every service passes its full self test, and stays after `SERVICES=`, `DFE_POST_ENABLED=false`, `VERSION=latest` or going back to an older stack. To stay on an older stack, disable the timer. Don't delete the file to force it: `.env` may name a stack that never started.

A `make ci` by hand holds the stack lock, so no tick runs over it.

## A running demo pack

`make ci` removes the pack. The update doesn't run while a `make demo` pack streams. The tick exits non-zero. The unit shows failed and any `OnFailure=` alert on it fires.

The journal line names the demo container, its age and the version that waits. The next tick tries again. Run `make demo-stop` to release the update.

While a pack holds an update the tick changes neither the checkout nor the pins. A box already on the newest stack still fast-forwards its checkout. No proof starts. `make demo` is rejected while an update, a proof or `make ci` has the stack lock. `make proof` runs no step while a pack streams.

A pack started during an image pull fails the update before the stack stops. A failed container listing fails the update.

The update never stops a pack unless `DFE_UPDATE_STOP_DEMO_AFTER_HOURS` is set. With it set, a tick clears a pack at least that many hours old as `make down` does, then restacks. What won't go is logged and the update goes on. `git pull` and `make init` run first, so a checkout that can't move leaves the demo streaming. `0` stops a pack of any age. The update doesn't start the demo again, so run `make demo` afterwards. The hold also comes before the `make clean` of `DFE_UPDATE_WIPE_STATE`, which would remove the pack.

`--dry-run` says whether the tick would hold the move or stop the pack.

## Settings

Set these in a drop-in on `dfe-docker-update.service`:

| Variable                             | Effect                                                            |
|--------------------------------------|-------------------------------------------------------------------|
| `DFE_STACK_REPIN_IMAGES=1`           | Follows every DFE image release, not only stacks. See below       |
| `DFE_UPDATE_ALLOW_PRERELEASE=1`      | Also takes `-rc` stacks, as a target and as a stop on the route   |
| `DFE_UPDATE_REQUIRE_PROOF=1`         | Waits for `make proof` to pass on a stack before leaving it       |
| `DFE_UPDATE_STOP_DEMO_AFTER_HOURS=N` | Stops a demo pack at least N hours old before a restack           |
| `DFE_UPDATE_WIPE_STATE=1`            | Runs `make clean` before `make ci` on every try, retries included. See below |

## Following image releases

`DFE_STACK_REPIN_IMAGES=1` moves the box on every DFE image release, not only when a stack ships. A tick takes the newest stack with no route, after the same health check, refusing it if withdrawn, overlays each image's newest GitHub release by digest and records the mix `make stack` pinned as `2.2.1+images.1a2b3c4d5e6f`. Nobody certified this mix, so a bug found here may never reach a cut stack. With the setting removed, the next tick walks from the stack under the mix.

A new digest runs `make stack VERSION=latest` (`rc` with `DFE_UPDATE_ALLOW_PRERELEASE=1`) and `make ci`. The same digest restarts nothing. A failed `make ci` is retried as [A failed update](#a-failed-update) describes, and nothing rolls back.

It needs no credential or `gh`: images and releases are public, so a tick reads them anonymously, about one GitHub request per image against the limit of 60 an hour per IP. A failed lookup fails the tick and changes nothing.

`make ci` takes the whole stack down on each move and components ship several releases a day, so run the timer once a night. The drop-in's name has to sort after any other in the directory:

```ini
# /etc/systemd/system/dfe-docker-update.timer.d/zz-nightly.conf
[Timer]
OnBootSec=
OnUnitActiveSec=
OnCalendar=
OnCalendar=*-*-* 01:00
Persistent=true
```

`make proof` records a pass against a digest of the pins too, so it proves each new image set once.

## Disposable boxes: fresh state on every version

`DFE_UPDATE_WIPE_STATE=1` brings each new version up on empty volumes, so its first-start paths run for real: schema creation, the break-glass seed and the engine's built-in defaults.

It deletes ClickHouse, Kafka, the DLQ spool, HyperDX and the engine's config volume. The image ships an empty `/app/config`, so sources, orgs and locally created accounts are gone for good. Only the two logins return, both from `env/engine.env`. The engine issues `admin` again from `DFE_ENGINE_AUTH_LOCAL_ADMIN_PASSWORD`, with a forced change at first login. It hashes `breakglass` from `DFE_ENGINE_AUTH_BREAKGLASS_PASSWORD` into the new deploy repo, which needs `DFE_ENGINE_GITOPS_ENABLED=true` there too. `make orgs` and `make accounts` create the seed orgs and accounts again. Pin both passwords to known values on a box running this.

With `DFE_DATA_ROOT` set, `compose/storage.yml` turns every volume into a bind onto that path, and `make clean` removes the volume objects while the directories keep their contents. The wipe then does nothing, so leave `DFE_DATA_ROOT` unset on a box that relies on this flag.

## Install

Run this as root on the VM. It needs docker, `oras`, python3, a working `.env` (`make init` once) and the service user in the `docker` group. Images and the stack manifest pull anonymously, so the VM needs no registry login. Members of the service user's group can change what the timer runs with Docker access, which amounts to root on the VM, so give it a group of its own.

```bash
sudo DFE_DOCKER_DIR=/opt/dfe-docker DFE_UPDATE_USER=dfe ./install.sh
systemctl status dfe-docker-update.timer
sudo -u dfe python3 /opt/dfe-docker/ops/daemon-update/self_update.py --dry-run
```

The first real run adopts the newest stable stack and records it. Later ticks do nothing but fast-forward until a newer one ships, then walk to it an edge at a time.

## Operating without sudo

After `install.sh`, a login in the service user's group runs everything itself:

```bash
systemctl start dfe-docker-update.service      # one tick, as the service user, waits for it
systemctl start --no-block dfe-docker-update.service && journalctl -u dfe-docker-update -f
git -C /opt/dfe-docker pull --ff-only          # and make stack, make ci, make post
```

A tick walks toward the newest tag in the stack-manifest repository. Any other version goes through `make stack VERSION=X.Y.Z && make ci` as the operator. The conversion of an existing install is in [docs/deploying.md](../../docs/deploying.md#updating-a-daemon-vm-without-sudo).

## Files

- `self_update.py`: one tick. `--dry-run` reports without acting and takes no lock.
- `dfe-docker-update.service`: the oneshot that runs a tick.
- `dfe-docker-update.timer`: the schedule.
- `dfe-docker-update.rules`: a polkit rule letting the service user's group start, stop and restart the update and proof units.
- `install.sh`: renders and installs the units and polkit rule, then enables the timer. It also makes the checkout bar `certs/` group-writable and setgid, closes secrets to others, sets `core.sharedRepository group` and `safe.directory` and adds the operator to the group. Its header lists its settings.
