#  Project:      dfe-docker
#  File:         scripts/_registry.py
#  Purpose:      Discover the newest published version of a stack or image and resolve its digest
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Version discovery for the pin tooling.

Internal support module - imported by the runnable scripts, not executed directly. Two callers ask "what is the newest thing published here", and they ask two different sources.

The track-latest daemon and `make stack VERSION=latest` ask the signed stack-manifest repo for its newest TAG, through `oras` or its pinned image when the host has docker and no `oras`. Only semver tags are ranked, so the `sha-<commit>` build tags and the floating `latest` are ignored rather than compared. An optional leading `v` is carried through verbatim, because the tag itself is what goes into the pin. A release ranks above its own pre-releases, and a `-fix.N` re-cut counts as a release that ranks above the one it re-cuts. What happens when a repo has published only pre-releases is the caller's `prereleases` choice.

With `DFE_STACK_REPIN_IMAGES=1`, `make stack VERSION=latest` then asks each DFE component for its newest GitHub RELEASE, through `gh`, and pins that release's image. That is the only call here that leaves the public OCI registry, and `gh` needs read access to every component repo. Without `gh` the releases are read anonymously, which covers public repos within GitHub's limit of 60 requests an hour per IP. Version order is not release order: a fork can carry a release tagged above its own line, and a version ranking pins that one ahead of every later release. GitHub's own `releases/latest` answer is the authority -- the one the repo page labels Latest, ranked by creation date.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from collections.abc import Iterable
from pathlib import Path

# The signed stack-manifest artifact repo -- the certified pin set's home.
DEFAULT_MANIFEST_REPO = "ghcr.io/hyperi-io/dfe-stack-manifest"

# Joins a version to the digest of the pins laid over it
IMAGES_INFIX = "+images."

# oras for a host with docker and no oras, pinned by digest like the cosign image in stack.py
ORAS_IMAGE = "ghcr.io/oras-project/oras:v1.4.0@sha256:5fabb4e523de1781443c227fca62782a51aeacd044413c07f54dc64935d7f013"
# Where that image sees the directory a pull writes to
OUT_DIR = "/out"

# The VERSION= words meaning "discover the newest", mapped to how each treats a
# pre-release. Anything else is an explicit version.
#
# `latest` FALLS BACK rather than excluding, because a repo can be entirely
# pre-release: dfe-stack-manifest has published nothing but -rc.N, so a
# stable-only `latest` resolves to nothing there.
DISCOVERY_WORDS = {"latest": "fallback", "rc": "include"}

# What `latest_tag` does with a pre-release tag.
PRERELEASES = ("exclude", "fallback", "include")

# The only digest a pin carries: anything else is not the manifest it names.
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# X.Y.Z with an optional `v` prefix and an optional -rc.N / -beta.N suffix.
_SEMVER = re.compile(
    r"^v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-(?P<pre>[0-9A-Za-z.-]+))?$"
)
# The suffix of a re-cut (2.2.2-fix.1), which ships at release maturity and supersedes the release it re-cuts
_RECUT = re.compile(r"fix\.(?P<number>\d+)")

# How `gh api` reports a resource that is not there.
_GH_NOT_FOUND = "(HTTP 404)"
# GitHub's largest page, and the base of the anonymous lookups
_GITHUB_PAGE_SIZE = 100
_GITHUB_API = "https://api.github.com"


class RegistryError(Exception):
    """Raised when a registry cannot be listed or a reference cannot be resolved."""


def _created_order(release: dict) -> str:
    """Key function for ``max`` over releases: ISO 8601 UTC stamps sort as text."""
    return str(release.get("created_at", ""))


def _github_get(*, path: str) -> object | None:
    """Return one anonymous GitHub API answer, None when the resource is not there."""
    request = urllib.request.Request(
        f"{_GITHUB_API}/{path}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "dfe-docker"},
    )
    try:
        # The base URL is a constant https address
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise RegistryError(
            f"GitHub answered {error.code} for {path!r}, anonymous lookups are limited to 60 an hour per IP"
        ) from error
    except (OSError, ValueError) as error:
        raise RegistryError(f"cannot read {path!r} from GitHub: {error}") from error


def _github_releases(*, repo: str) -> list[dict]:
    """Return every release on a public repo, read anonymously page by page."""
    releases = []
    page = 1
    while True:
        rows = _github_get(
            path=f"repos/{repo}/releases?per_page={_GITHUB_PAGE_SIZE}&page={page}"
        )
        if not (isinstance(rows, list)):
            raise RegistryError(f"{repo} has no readable releases on GitHub")
        releases.extend(rows)
        if len(rows) < _GITHUB_PAGE_SIZE:
            return releases
        page += 1


def _is_stable(*, version: str) -> bool:
    """Whether a tag is a release or a re-cut of one, rather than a pre-release."""
    match = _SEMVER.match(version)
    if match is None:
        return False
    return match["pre"] is None or _RECUT.fullmatch(match["pre"]) is not None


def _pre_key(*, pre: str) -> tuple:
    """Pre-release precedence: all-digit identifiers compare numerically and rank below alphanumeric ones."""
    return tuple(
        (0, int(ident), "") if ident.isdigit() else (1, 0, ident)
        for ident in pre.split(".")
    )


def _run(*, cmd: list[str]) -> subprocess.CompletedProcess:
    """Run a tool capturing text output as explicit UTF-8.

    ``text=True`` alone uses the locale encoding, so one non-ASCII byte under
    ``LC_ALL=C`` would raise ``UnicodeDecodeError`` rather than degrade.
    """
    return subprocess.run(
        cmd,
        capture_output=True,
        check=False,
        encoding="utf-8",
        errors="replace",
        text=True,
    )


def _sort_key(*, version: str) -> tuple:
    """Semver sort key. A release ranks ABOVE its own pre-releases, and a re-cut above the release it re-cuts."""
    match = _SEMVER.match(version)
    if match is None:
        raise RegistryError(f"not a semver tag: {version!r}")
    core = (int(match["major"]), int(match["minor"]), int(match["patch"]))
    if match["pre"] is None:
        return (*core, 1)
    recut = _RECUT.fullmatch(match["pre"])
    if recut is not None:
        return (*core, 2, int(recut["number"]))
    return (*core, 0, _pre_key(pre=match["pre"]))


def _tag_order(tag: str) -> tuple:
    """Key function for ``max`` over a tag list."""
    return _sort_key(version=tag)


def is_downgrade(*, applied: str, target: str) -> bool:
    """Return whether the target ranks below the applied version, an image mix ranked by the stack under it.

    A pair that cannot be ranked, such as a hand-written state file, is not a downgrade because there is no order to refuse on.
    """
    try:
        return _sort_key(version=target.partition(IMAGES_INFIX)[0]) < _sort_key(
            version=applied.partition(IMAGES_INFIX)[0]
        )
    except RegistryError:
        return False


def images_version(*, pins: Iterable[str], version: str) -> str:
    """Return a version naming the set of image pins laid over it, whatever their order."""
    joined = "\n".join(sorted(pins))
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()[:12]
    return f"{version}{IMAGES_INFIX}{digest}"


def latest_tag(*, prereleases: str = "exclude", repo: str) -> str:
    """Return the highest semver tag published on ``repo``, verbatim.

    ``prereleases`` is one of ``PRERELEASES``: ``exclude`` ranks releases only,
    ``include`` ranks everything, ``fallback`` prefers a release and takes the
    newest pre-release when the repo has published no release at all.
    """
    if prereleases not in PRERELEASES:
        raise RegistryError(f"prereleases={prereleases!r} is not one of {PRERELEASES}")
    tags = [tag for tag in list_tags(repo=repo) if _SEMVER.match(tag)]
    if not (tags):
        raise RegistryError(f"no semver tags found on {repo}")
    releases = [tag for tag in tags if _is_stable(version=tag)]
    if prereleases == "exclude":
        if not (releases):
            raise RegistryError(f"no stable semver tags found on {repo}")
        return max(releases, key=_tag_order)
    if prereleases == "fallback" and releases:
        return max(releases, key=_tag_order)
    return max(tags, key=_tag_order)


def latest_release(*, prereleases: str = "exclude", repo: str) -> str:
    """Return the tag of the newest GitHub release of ``repo`` (``owner/name``), verbatim.

    ``prereleases`` is one of ``PRERELEASES``. ``exclude`` takes the release GitHub
    marks Latest, ``fallback`` does the same and takes the newest pre-release when
    nothing is marked, and ``include`` takes the newest release of either kind.
    Newest is by ``created_at``, the order GitHub ranks Latest by, never by version
    number. Drafts never count.
    """
    if prereleases not in PRERELEASES:
        raise RegistryError(f"prereleases={prereleases!r} is not one of {PRERELEASES}")
    if prereleases != "include":
        marked = marked_latest_release(repo=repo)
        if marked:
            return marked
        if prereleases == "exclude":
            raise RegistryError(
                f"{repo} has no release marked Latest -- GitHub also answers that "
                "way for a repo this `gh` login cannot read"
            )
    published = [
        release for release in list_releases(repo=repo) if not release.get("draft")
    ]
    if not (published):
        raise RegistryError(f"{repo} has published no release")
    return str(max(published, key=_created_order)["tag_name"])


def list_releases(*, repo: str) -> list[dict]:
    """Return every release on ``repo`` as ``{tag_name, draft, created_at}``."""
    if shutil.which("gh") is None:
        return _github_releases(repo=repo)
    out = _run(
        cmd=[
            "gh",
            "api",
            "--paginate",
            f"repos/{repo}/releases?per_page=100",
            "--jq",
            ".[] | {tag_name, draft, created_at}",
        ]
    )
    if out.returncode != 0:
        detail = out.stderr.strip() or out.stdout.strip()
        raise RegistryError(f"`gh api repos/{repo}/releases` failed: {detail}")
    try:
        return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]
    except json.JSONDecodeError as error:
        raise RegistryError(
            f"`gh api repos/{repo}/releases` returned unreadable JSON: {error}"
        ) from error


def list_tags(*, repo: str) -> list[str]:
    """Return every tag on an OCI repo via `oras repo tags`."""
    out = _run(cmd=[*oras_command(), "repo", "tags", repo])
    if out.returncode != 0:
        detail = out.stderr.strip() or out.stdout.strip()
        raise RegistryError(f"`oras repo tags {repo}` failed: {detail}")
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def marked_latest_release(*, repo: str) -> str | None:
    """Return the tag GitHub marks Latest on ``repo``, or None when it marks none.

    GitHub answers 404 when every release is a draft or a pre-release, which is an
    answer here rather than a failure.
    """
    if shutil.which("gh") is None:
        release = _github_get(path=f"repos/{repo}/releases/latest")
        return release.get("tag_name") if isinstance(release, dict) else None
    out = _run(cmd=["gh", "api", f"repos/{repo}/releases/latest", "--jq", ".tag_name"])
    if out.returncode == 0:
        return out.stdout.strip() or None
    if _GH_NOT_FOUND in out.stderr + out.stdout:
        return None
    detail = out.stderr.strip() or out.stdout.strip()
    raise RegistryError(f"`gh api repos/{repo}/releases/latest` failed: {detail}")


def manifest_repo() -> str:
    """Return the stack-manifest repo, honouring the DFE_STACK_MANIFEST_REPO override."""
    return (
        os.environ.get("DFE_STACK_MANIFEST_REPO", "").strip() or DEFAULT_MANIFEST_REPO
    )


def oras_command(*, mount: Path | None = None) -> list[str]:
    """The command that runs oras: the one on PATH, else the pinned image through docker.

    mount is a host directory the image sees as OUT_DIR, for a pull that writes files. The image runs as the caller's user, so the caller can remove what it writes.
    """
    if shutil.which("oras") is not None:
        return ["oras"]
    if shutil.which("docker") is None:
        raise RegistryError(
            "neither `oras` nor `docker` is installed, so tags and digests cannot be "
            "read from the registry (see the README prerequisites)"
        )
    volume = [] if mount is None else ["--volume", f"{mount}:{OUT_DIR}"]
    return [
        "docker",
        "run",
        "--rm",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        *volume,
        ORAS_IMAGE,
    ]


def resolve_digest(*, reference: str) -> str:
    """Return the ``sha256:...`` digest a tagged reference currently points at.

    A tag is a moving pointer, so the digest is what makes the pin reproducible --
    every pin this repo writes carries one.
    """
    out = _run(cmd=[*oras_command(), "manifest", "fetch", "--descriptor", reference])
    if out.returncode != 0:
        detail = out.stderr.strip() or out.stdout.strip()
        raise RegistryError(f"cannot resolve {reference}: {detail}")
    try:
        digest = json.loads(out.stdout)["digest"]
    except (json.JSONDecodeError, KeyError, TypeError):
        digest = None
    if not (isinstance(digest, str) and _DIGEST.fullmatch(digest)):
        raise RegistryError(
            f"`oras manifest fetch --descriptor {reference}` returned no digest: "
            f"{out.stdout.strip()!r}"
        )
    return digest
