#!/usr/bin/env python3
#  Project:      dfe-docker
#  File:         resources/demo/archive.py
#  Purpose:      Count, show, prune and purge the files dfe-archiver writes for the demo
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Read and clear the archive volume for `make demo`.

dfe-archiver files each source's lines under <root>/<source>_land/ and has no retention of its own. `make demo` runs this in a throwaway Python container with the volume at /a: `prune` runs in a loop beside the stack so the demo's own files stay small, `count` and `show` back the demo's PASS check, and `purge` deletes what was created since the demo made a source, when the demo is removed.

Standard library only.
"""

import argparse
import errno
import os
import stat
import sys
import time
from pathlib import Path
from typing import NamedTuple

LAND_SUFFIX = "_land"
SAMPLE_CHARS = 200


class Stored(NamedTuple):
    """One file as a listing saw it."""

    modified: float
    path: Path
    size: int


def objects(
    *, root: Path, sources: list[str], written_since: float = 0.0
) -> list[Stored]:
    """Every file under root, or under the named sources' directories, modified since `written_since`, oldest first."""
    bases = [root / f"{name}{LAND_SUFFIX}" for name in sources] if sources else [root]
    found = []
    for base in bases:
        if base.is_dir():
            for path in base.rglob("*"):
                # The archiver rolls files away while this scans, so one that has gone is skipped
                try:
                    info = path.stat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_mtime >= written_since:
                    found.append(Stored(info.st_mtime, path, info.st_size))
    return sorted(found)


def born(*, path: Path) -> float:
    """When the file was created, refused where the filesystem keeps no such time."""
    found = os.statx(path, os.STATX_BTIME)
    if not found.stx_mask & os.STATX_BTIME:
        raise OSError(f"{path} has no creation time, so it may predate the demo")
    return found.stx_btime


def _born_since(*, path: Path, when: float) -> bool:
    try:
        return born(path=path) >= when
    except FileNotFoundError:
        return False


def made_since(
    *, root: Path, since: dict[str, float] | None, sources: list[str]
) -> list[Stored]:
    """Each named source's files created since its time, oldest first, or all of them when no times are given. A source with no time has none."""
    if since is None:
        return objects(root=root, sources=sources)
    # The archiver appends to a file it opened earlier, so only its creation time says whose it is
    found = [
        stored
        for name in sources
        if name in since
        for stored in objects(root=root, sources=[name])
        if _born_since(path=stored.path, when=since[name])
    ]
    return sorted(found)


def _delete(*, path: Path) -> bool:
    """Delete the file, and say whether it was still there."""
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def _remove_if_empty(*, directory: Path) -> None:
    try:
        directory.rmdir()
    except OSError as error:
        # It holds files, or it has gone already
        if error.errno not in (errno.ENOTEMPTY, errno.ENOENT):
            raise


def empty_directories(*, root: Path, sources: list[str]) -> None:
    """Remove each directory under the named sources that holds nothing. The archiver recreates one it rolls into again."""
    for name in sources:
        base = root / f"{name}{LAND_SUFFIX}"
        for directory in sorted(
            (path for path in base.rglob("*") if path.is_dir()), reverse=True
        ):
            _remove_if_empty(directory=directory)


def prune(
    *,
    max_age_seconds: float,
    max_bytes: int,
    now: float,
    root: Path,
    since: dict[str, float] | None = None,
    sources: list[str],
) -> int:
    """Delete the named sources' files older than the age, then the oldest until the rest fit the cap, and return how many went."""
    removed = 0
    kept = []
    for stored in made_since(root=root, since=since, sources=sources):
        if now - stored.modified > max_age_seconds:
            removed += _delete(path=stored.path)
        else:
            kept.append(stored)
    total = sum(stored.size for stored in kept)
    for stored in kept:
        if total <= max_bytes:
            break
        total -= stored.size
        removed += _delete(path=stored.path)
    empty_directories(root=root, sources=sources)
    return removed


def purge(
    *, root: Path, since: dict[str, float] | None = None, sources: list[str]
) -> int:
    """Delete the named sources' files created since their times, then each directory left empty, and return how many files went."""
    found = made_since(root=root, since=since, sources=sources) if sources else []
    removed = 0
    for stored in found:
        removed += _delete(path=stored.path)
    empty_directories(root=root, sources=sources)
    for name in sources:
        _remove_if_empty(directory=root / f"{name}{LAND_SUFFIX}")
    return removed


def sample(*, path: Path) -> str:
    """The first line of an archived object, decompressed when it is zstd, cut short."""
    try:
        if path.suffix == ".zst":
            from compression import zstd

            with zstd.open(path, "rt", encoding="utf-8") as handle:
                line = handle.readline()
        else:
            with path.open(encoding="utf-8", errors="replace") as handle:
                line = handle.readline()
    except (ImportError, OSError, ValueError) as error:
        return f"(unreadable: {error})"
    line = line.strip()
    return line if len(line) <= SAMPLE_CHARS else f"{line[:SAMPLE_CHARS]}..."


def show(*, limit: int, root: Path, sources: list[str]) -> list[str]:
    """Lines naming the newest few objects with their size, then a sample of the newest."""
    found = objects(root=root, sources=sources)
    lines = [
        f"{stored.path.relative_to(root)}  {stored.size} bytes"
        for stored in found[-limit:]
    ]
    if found:
        lines.append(f"first line of the newest: {sample(path=found[-1].path)}")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("action", choices=("count", "show", "prune", "purge"))
    parser.add_argument("--root", default="/a", type=Path)
    parser.add_argument("--sources", default="", help="comma-separated source names")
    parser.add_argument(
        "--since",
        help="comma-separated <source>=<epoch seconds>, before which prune and purge leave files",
    )
    parser.add_argument(
        "--written-since",
        default=0.0,
        help="epoch seconds, before which count ignores a file",
        type=float,
    )
    parser.add_argument("--limit", default=3, type=int)
    parser.add_argument("--max-age-minutes", default=15.0, type=float)
    parser.add_argument("--max-megabytes", default=200.0, type=float)
    parser.add_argument("--interval-minutes", default=0.0, type=float)
    args = parser.parse_args(argv)
    sources = [name for name in args.sources.split(",") if name]
    since = None
    if args.since is not None:
        pairs = (pair.rpartition("=") for pair in args.since.split(",") if pair)
        since = {name: float(when) for name, _, when in pairs}
    if args.action == "count":
        found = objects(
            root=args.root, sources=sources, written_since=args.written_since
        )
        print(len(found))
    elif args.action == "show":
        print("\n".join(show(limit=args.limit, root=args.root, sources=sources)))
    elif args.action == "purge":
        print(purge(root=args.root, since=since, sources=sources))
    else:
        # With an interval this is the demo's pruner, which runs until its container is removed
        while True:
            try:
                removed = prune(
                    max_age_seconds=args.max_age_minutes * 60,
                    max_bytes=int(args.max_megabytes * 1024 * 1024),
                    now=time.time(),
                    root=args.root,
                    since=since,
                    sources=sources,
                )
            except OSError as error:
                if args.interval_minutes <= 0:
                    raise
                # The container is `--rm`, so ending on one failed sweep would leave nothing pruning
                print(error, file=sys.stderr, flush=True)
            else:
                print(f"pruned {removed} file(s)", flush=True)
            if args.interval_minutes <= 0:
                break
            time.sleep(args.interval_minutes * 60)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as error:
        sys.exit(str(error))
