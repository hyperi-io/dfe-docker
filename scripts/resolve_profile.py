#!/usr/bin/env python3
#  Project:      dfe-docker
#  File:         scripts/resolve_profile.py
#  Purpose:      Read service_profiles.yaml and output Make-consumable profile variables
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Resolve DFE service profile from service_profiles.yaml.

Reads service_profiles.yaml, resolves the active profile (overridable via DFE_PROFILE env var), validates config paths exist and writes to the .tmp/profile.mk file.
For kafka transport, KAFKA_BACKEND selects the backend (defaults to redpanda).

A profile declares its whole FOOTPRINT, not just the data plane. The optional
``core`` / ``kafbat`` / ``hyperdx`` / ``clickhouse`` / ``otel`` / ``gnmic`` / ``auth`` keys
say which of those components run; an absent key keeps the historical default, so
a profile that declares none behaves exactly as it did before the keys existed.

``auth`` defaults OFF and is the only key whose settings are validated here: the
oauth2-proxies it starts need an OIDC issuer, and no dfe-docker profile may
require one to exist.

The ``*_enabled`` keys in ``PER_SOURCE_APP_KEYS`` say which apps dfe-engine may start one container per source of. An instance index naming any other app is left out of everything the resolve writes, with a warning, because dfe-engine has to start for an operator to delete those sources.

The matching env var wins over the profile key, because ``.env`` is what a deploy
writes (via the deployment dial) while the profile is the committed shape -- the
same precedence ``DFE_PROFILE`` already has over ``active_profile``.

The Makefile passes ``--unpublished <ui>`` for each infra UI its exposure dials
take off the host, so the admin links handed to the engine name only the UIs a
browser can open.
"""

import argparse
import json
import os
import sys
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

# Bytecode for the repo modules imported below goes to .tmp/pycache, as it does under make
sys.pycache_prefix = str(Path(__file__).resolve().parent.parent / ".tmp" / "pycache")

import instances  # noqa: E402
import usage_cores  # noqa: E402
from _common import (  # noqa: E402
    CONFIG_DIR,
    EXTERNAL_ORIGIN_KEY,
    FALSY,
    PER_SOURCE_APP_KEYS,
    PER_SOURCE_APPS_VAR,
    PROFILE_MK,
    RENDERED_PROFILES,
    SERVICE_CONFIG_FILE,
    SERVICE_PROFILES_FILE,
    SERVICE_TO_RENDERED_CONFIG_VAR,
    SHARED_SOURCE_APPS,
    _load_dotenv,
    _print,
    _rel_path,
    proxy_tls_on,
)
from build_dev_images import (  # noqa: E402
    buildable_components,
    local_image_services,
    overlay_components,
)

AUTH_ENABLED_ENV_VAR = "DFE_AUTH_ENABLED"
# One proxy per infra-UI ORIGIN, not per UI: oauth2-proxy serves a single
# --http-address, and dfe-hyperdx's app and API are two origins of one UI. Each list
# rides on its UI being in the footprint -- a proxy in front of a UI that is not
# running is a port bound to nothing.
AUTH_KAFBAT_SERVICES = ["oauth2-proxy-kafbat"]
AUTH_HYPERDX_SERVICES = ["oauth2-proxy-hyperdx", "oauth2-proxy-hyperdx-api"]

# The auth profile needs a real issuer, client and cookie secret. Compose cannot
# demand them: it interpolates the whole file before it filters by profile, so a
# hard-fail key inside a profiled service aborts a stack that never armed that
# profile. This is the only place that knows the auth footprint resolved on.
AUTH_REQUIRED_ENV_VARS = (
    "DFE_OIDC_ISSUER_URL",
    "DFE_OIDC_CLIENT_ID",
    "DFE_OIDC_CLIENT_SECRET",
    "DFE_OAUTH2_PROXY_COOKIE_SECRET",
)
# Absent is fine (compose supplies the default group list). Set-but-BLANK is the
# dangerous shape: oauth2-proxy with no allowed group authenticates but checks no
# membership, which is authn alone -- exactly what the infra gate exists to stop.
AUTH_NON_BLANK_IF_SET = ("DFE_OIDC_ALLOWED_GROUPS",)

ENGINE_BROKER_ENV_VAR = "DFE_KAFKA_BOOTSTRAP_SERVERS"
IN_STACK_BROKER = "kafka:9092"
# The tier dfe-engine runs as and the one transport the tier binds its stages to, in the engine's own vocabulary
STACK_PROFILE_VAR = "DFE_STACK_PROFILE"
TRANSPORT_BUS_PRESENT_VAR = "DFE_TRANSPORT_BUS_PRESENT"
TRANSPORT_DEFAULT_VAR = "DFE_TRANSPORT_DEFAULT"
PROFILE_ENV_NAME = "profile.env"
# The receiver's dead-letter backend, unset to keep its cascade of Kafka first and the spool file behind it
RECEIVER_DLQ_MODE_VAR = "DFE_RECEIVER_DLQ_MODE"

# `make stack` pins dfe-ui as a container reference (tag@sha256:...), which is
# what the image line needs and is not a version anyone reads. The engine reports
# the console's version, so it is handed the tag under its own name.
UI_VERSION_ENV_VAR = "DFE_UI_VERSION"
UI_VERSION_TAG_VAR = "DFE_UI_VERSION_TAG"

CORE_ENABLED_ENV_VAR = "DFE_CORE_ENABLED"
CORE_SERVICES = ["dfe-engine", "dfe-hunt-runner", "dfe-ui", "dfe-proxy"]

HYPERDX_ENABLED_ENV_VAR = "DFE_HYPERDX_ENABLED"
# What the ENGINE is handed, so its dfe-hyperdx control surface follows the resolved
# footprint rather than a second switch an operator has to remember.
HYPERDX_RESOLVED_VAR = "DFE_HYPERDX_RESOLVED"
HYPERDX_RESOLVED_BASE_URL_VAR = "DFE_HYPERDX_RESOLVED_BASE_URL"
# The in-stack API by service name and container port; .env names an external
# dfe-hyperdx instead, the same precedence the broker above has.
HYPERDX_BASE_URL_ENV_VAR = "DFE_HYPERDX_BASE_URL"
IN_STACK_HYPERDX = "http://dfe-hyperdx:8000"
# dfe-dashboards is the one-shot that writes the engine's shipped dashboards into
# the volume dfe-hyperdx's provisioner reads; it exits before dfe-hyperdx starts.
# dfe-hyperdx-proxy carries the two dfe-hyperdx host ports, so the infra exposure
# dials and the `auth` profile govern one service.
HYPERDX_SERVICES = [
    "dfe-dashboards",
    "dfe-hyperdx",
    "dfe-hyperdx-proxy",
    "hyperdx-documentdb",
    "hyperdx-documentdb-tls",
]

OTEL_ENABLED_ENV_VAR = "DFE_OTEL_ENABLED"
OTEL_SERVICES = ["otel-collector"]

# gnmic pushes OTLP to the bundled collector, so needs otel
GNMIC_ENABLED_ENV_VAR = "DFE_GNMIC_ENABLED"
GNMIC_SERVICES = ["gnmic"]

# Where the services push when the bundled collector runs and .env names no
# endpoint of its own. Empty exports nothing, which is the stack default.
OTEL_ENDPOINT_ENV_VAR = "DFE_OTEL_EXPORTER_ENDPOINT"
OTEL_BUNDLED_ENDPOINT = "http://otel-collector:4317"
# dfe-ui's exporter speaks OTLP over HTTP only, so it gets the gRPC endpoint's
# HTTP twin: the same collector on 4318.
OTEL_HTTP_ENDPOINT_ENV_VAR = "DFE_OTEL_EXPORTER_HTTP_ENDPOINT"


def otel_http_endpoint(endpoint: str) -> str:
    """The OTLP/HTTP endpoint beside an OTLP/gRPC one; any other port is kept."""
    if endpoint.endswith(":4317"):
        return endpoint[: -len("4317")] + "4318"
    return endpoint


# What the engine is handed as DFE_ENGINE_ADMIN_LINKS: the JSON list of admin UIs a
# browser can open on this stack.
ADMIN_LINKS_VAR = "DFE_ADMIN_LINKS_RESOLVED"
# Compose's own fallback for DFE_EXTERNAL_ORIGIN, and the override the
# oauth2-proxy callbacks are built from instead of it.
DEFAULT_EXTERNAL_ORIGIN = "http://localhost"
OAUTH2_PROXY_ORIGIN_VAR = "DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN"


@dataclass(frozen=True, slots=True)
class _AdminUi:
    """One infra-class UI as an admin link describes it.

    Attributes:
        name: What the UI is.
        purpose: What an admin opens it for, in one line.
        port_var: The variable holding its host port.
        default_port: The host port compose publishes when port_var is unset.
        probe_url: Its address on the compose network, which the engine GETs.
        origin_var: The per-surface origin compose builds this UI's own URLs
            from, empty where it has none.
    """

    name: str
    purpose: str
    port_var: str
    default_port: str
    probe_url: str
    origin_var: str


# Keyed by footprint component, in the order the console lists them. Infra class
# only: ClickHouse Play is an operator port on DFE_BIND_HOST, loopback by design
# and outside the UI exposure dials, and dfe-ui and the engine API are the product.
ADMIN_UIS = {
    "kafbat": _AdminUi(
        name="Kafbat",
        purpose="Topics, consumer groups and lag",
        port_var="KAFBAT_PORT",
        default_port="8081",
        probe_url="http://kafka-ui:8080",
        origin_var="",
    ),
}

# Footprint components a profile may declare: yaml key -> (env override, default
# when neither the key nor the env var is set). kafbat's default only applies on
# the kafka transport; there is no Kafka UI without a broker.
FOOTPRINT_KEYS = {
    "auth": (AUTH_ENABLED_ENV_VAR, False),
    "clickhouse": ("DFE_CLICKHOUSE_ENABLED", True),
    "core": (CORE_ENABLED_ENV_VAR, True),
    "gnmic": (GNMIC_ENABLED_ENV_VAR, False),
    "hyperdx": (HYPERDX_ENABLED_ENV_VAR, False),
    "kafbat": ("KAFBAT_ENABLED", True),
    "otel": (OTEL_ENABLED_ENV_VAR, False),
}

PROFILE_ENV_VAR = "DFE_PROFILE"
PROFILE_ACTIVE_YAML_FIELD = "active_profile"
PROFILE_LIST_YAML_FIELD = "profiles"
PROFILE_SERVICE_CONFIG_YAML_FIELD = "config_path"
# The transport each profile runs, which its `transport` key must agree with
PROFILE_TRANSPORTS = {"slim": "grpc", "single": "kafka"}
# Every retired profile name and the profile its refusal names instead. A name that ran a per-source app or an archiver moves to single, the rest of the gRPC ones to slim, and every Kafka one to single because slim has no broker
RETIRED_PROFILES = {
    "grpc-fetcher": "single",
    "grpc-full": "single",
    "grpc-minimal": "slim",
    "grpc-receiver": "slim",
    "grpc-receiver-transform-vrl": "single",
    "kafka-elastic-cisco-ios": "single",
    "kafka-fetcher": "single",
    "kafka-filebeat": "single",
    "kafka-filebeat-vector": "single",
    "kafka-full": "single",
    "kafka-full-transform-elastic": "single",
    "kafka-full-transform-vrl": "single",
    "kafka-minimal": "single",
    "kafka-receiver": "single",
    "kafka-receiver-archiver": "single",
    "kafka-receiver-transform-vector": "single",
    "kafka-resilience": "single",
    "single-grpc": "slim",
    "single-kafka": "single",
    "slim-grpc": "slim",
    "slim-kafka": "single",
}

SERVICE_KAFKA_DEFAULT = "redpanda"
SERVICE_KAFKA_OPTIONS = {
    "apache": "kafka-apache",
    "redpanda": "kafka-redpanda",
}
SERVICE_TO_CONFIG_VAR = {
    "dfe-archiver": "DFE_ARCHIVER_CONFIG",
    "dfe-loader": "DFE_LOADER_CONFIG",
    "dfe-receiver": "DFE_RECEIVER_CONFIG",
}

# The engine is the Compose stand-in for the ConfigMap an app's chart renders on
# Kubernetes: it merges each instance's values overlay over the committed config
# above and writes the app's own config file into a volume the container mounts.
# It runs on every profile while the core footprint does.
ENGINE_APP_CONFIG_DIR_VAR = "DFE_ENGINE_APP_CONFIG_DIR"
ENGINE_APP_CONFIG_DIR = "/app/app-config"
ENGINE_APP_CONFIG_BASE_DIR_VAR = "DFE_ENGINE_APP_CONFIG_BASE_DIR"
ENGINE_APP_CONFIG_BASE_DIR = "/app/app-config-base"
APP_CONFIG_MOUNT_VAR = "DFE_APP_CONFIG_MOUNT"
APP_CONFIG_MOUNT = "/etc/dfe/apps"
# The volume the engine writes that layout into. Named here so the wiring test
# can require the mount beside the path, rather than the path alone.
APP_CONFIG_VOLUME = "dfe-app-config"
# Where the contract one-shots write each app's container contract, and where the
# engine reads it back from, under the content volume's mount.
ENGINE_CONTENT_DIR = "/app/content"
ENGINE_CONTRACT_DIR_VAR = "DFE_ENGINE_CONTRACT_DIR"
ENGINE_CONTRACT_SUBDIR = "contract"
# The per-source apps are absent: a profile runs each with its PER_SOURCE_APP_KEYS key set true,
# a SHARED_SOURCE_APPS one as its committed service and any other one instance per source.
SERVICES = [
    "dfe-archiver",
    "dfe-loader",
    "dfe-receiver",
]

TRANSPORT_TYPES = ["grpc", "kafka"]


def _retired_message(*, name: str, replacement: str) -> str:
    """Refuse a retired profile name, saying so where the replacement moves the stack to the other transport."""
    parts = name.split("-")
    old = next((part for part in (parts[0], parts[-1]) if part in TRANSPORT_TYPES), "")
    new = PROFILE_TRANSPORTS[replacement]
    moved = (
        f", which runs on {new} where {name!r} ran on {old}"
        if old not in ("", new)
        else ""
    )
    return f"Profile {name!r} is retired. Set {PROFILE_ENV_VAR!r} or {PROFILE_ACTIVE_YAML_FIELD!r} to {replacement!r} instead{moved}"


class ProfileError(Exception):
    """Raised when the active profile cannot be resolved or validated."""

    def __init__(self, *, header: str | None = None, msg: str) -> None:
        """Carry the failure header and message for reporting at the boundary."""
        super().__init__(msg)
        self.header = header
        self.msg = msg


def _env_truthy(*, default: bool, name: str) -> bool:
    """Return True unless the env var is explicitly set to a falsy value."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in FALSY


def _validate_auth() -> None:
    """Raise unless every setting the armed auth profile needs carries a real value.

    Naming the missing key matters more than the count: an oauth2-proxy started
    without an issuer accepts connections and redirects them nowhere, which reads
    as a broken UI rather than as configuration nobody supplied.
    """
    missing = [
        name for name in AUTH_REQUIRED_ENV_VARS if not os.environ.get(name, "").strip()
    ]
    blank = [
        name
        for name in AUTH_NON_BLANK_IF_SET
        if name in os.environ and not os.environ[name].strip()
    ]
    if not (missing) and not (blank):
        return
    detail = [f"- {name} is empty or unset" for name in missing]
    detail += [
        f"- {name} is set to an empty value, which allows any group" for name in blank
    ]
    raise ProfileError(
        header="auth",
        msg="The auth profile is armed but its OIDC settings are incomplete:\n"
        + "\n".join(detail)
        + f"\nSet them in .env, or turn the profile off with {AUTH_ENABLED_ENV_VAR}=false",
    )


def _disabled_instances(*, found: Mapping[str, Sequence[str]]) -> str:
    """Name each app the index declares instances of and the profile does not run, with the key that runs it."""
    lines = []
    for app, names in sorted(found.items()):
        key = PER_SOURCE_APP_KEYS.get(app)
        if key:
            fix = f"set {key}: true"
        else:
            fix = "no profile key runs it per source"
        lines.append(f"- {app} (sources {', '.join(names)}): {fix}")
    return (
        "WARNING: dfe-engine declared instances of apps this profile does not run, "
        "so none of them starts:\n"
        + "\n".join(lines)
        + "\nSet the key on the profile to run them, or delete those sources through "
        f"dfe-engine. It lists them in {instances.ENV_DIR.name}/<app>{instances.INDEX_SUFFIX}"
    )


def _instance_services(
    *,
    container_logs: bool = False,
    enabled: Collection[str],
    local: Collection[str],
    profile: str,
    renders: bool,
) -> list[str]:
    """The per-source containers this tier declares, writing their compose fragment.

    Only where the engine renders the app config: anywhere else the index is a
    leftover from a tier this checkout ran earlier, and declaring containers off
    it would start apps this profile does not run.

    An instance of an app in `local` runs that app's local image, because `extends` reads the committed service and never the overlay that repoints it.

    An instance of an app not in `enabled` is left out with a warning rather than failing the resolve, because dfe-engine has to start for its source to be deleted.
    """
    if not renders:
        instances.write({})
        return []
    found = instances.declared()
    unknown = instances.unknown_apps(found)
    if unknown:
        raise ProfileError(
            header=profile,
            msg=f"dfe-engine named instances of {', '.join(unknown)}, which this repo "
            "declares no compose service for. Add one, or every source bound to it is "
            "stored and never run",
        )
    disabled = {app: names for app, names in found.items() if app not in enabled}
    if disabled:
        _print(header=profile, msg=_disabled_instances(found=disabled))
    running = {app: names for app, names in found.items() if app in enabled}
    images = local_image_services(components=[app for app in running if app in local])
    instances.write(container_logs=container_logs, images=images, instances=running)
    return instances.services(instances=running)


def _footprint(*, profile: dict[str, object], profile_name: str) -> dict[str, bool]:
    """Resolve which footprint components run: env var, else profile key, else default."""
    resolved: dict[str, bool] = {}
    for key, (env_var, default) in FOOTPRINT_KEYS.items():
        declared = profile.get(key)
        if declared is not None and not (isinstance(declared, str)):
            raise ProfileError(
                header=profile_name,
                msg=f"Footprint key {key!r} must be true or false, not a block",
            )
        fallback = (
            default if declared is None else declared.strip().lower() not in FALSY
        )
        resolved[key] = _env_truthy(default=fallback, name=env_var)
    # dfe-hyperdx signs callers in with dfe-engine's token, so without core nobody could sign in
    resolved["hyperdx"] = resolved["hyperdx"] and resolved["core"]
    if resolved["gnmic"] and not (resolved["otel"]):
        raise ProfileError(
            header=profile_name,
            msg=f"gnmic pushes to the bundled collector, so {GNMIC_ENABLED_ENV_VAR!r} needs the otel footprint on",
        )
    return resolved


def _resolve_profile(
    *, data: dict[str, object]
) -> tuple[str, str, dict[str, object], dict[str, bool]]:
    """Resolve active profile and return (name, transport, services_dict, footprint)."""
    active_profile = os.environ.get(PROFILE_ENV_VAR, "") or data.get(
        PROFILE_ACTIVE_YAML_FIELD, None
    )
    if not (active_profile):
        raise ProfileError(
            msg=f"No active profile. Set {PROFILE_ACTIVE_YAML_FIELD!r} in {Path(SERVICE_PROFILES_FILE).name!r} or use the {PROFILE_ENV_VAR!r} environment variable"
        )

    profiles = data.get(PROFILE_LIST_YAML_FIELD)
    if not (profiles) or not (isinstance(profiles, dict)):
        raise ProfileError(
            msg=f"{Path(SERVICE_PROFILES_FILE).name!r} missing {PROFILE_LIST_YAML_FIELD!r} section"
        )

    replacement = RETIRED_PROFILES.get(active_profile)
    if replacement:
        raise ProfileError(
            msg=_retired_message(name=active_profile, replacement=replacement)
        )
    if (active_profile not in RENDERED_PROFILES) or (active_profile not in profiles):
        available_profiles = [
            f"- {profile_name}"
            for profile_name in RENDERED_PROFILES
            if profile_name in profiles
        ]
        raise ProfileError(
            msg=f"Profile {active_profile!r} not found. Available profiles:\n{'\n'.join(available_profiles)}"
        )

    _print(msg=f"Using profile {active_profile!r}...")
    profile = profiles[active_profile]

    # A typo like `cor: true` would otherwise resolve to the default and start a
    # footprint nobody asked for, silently.
    known_keys = {"transport", "services", *PER_SOURCE_APP_KEYS.values()} | set(
        FOOTPRINT_KEYS
    )
    unknown = sorted(set(profile) - known_keys)
    if unknown:
        raise ProfileError(
            header=active_profile,
            msg=f"Unknown profile key(s) {', '.join(unknown)}. Known keys:\n{'\n'.join(f'- {key}' for key in sorted(known_keys))}",
        )

    transport = profile.get("transport", "")
    if transport not in TRANSPORT_TYPES:
        raise ProfileError(
            header=active_profile,
            msg=f"Transport type {transport!r} unknown. Available transport types:\n{'\n'.join([f'- {transport_type}' for transport_type in TRANSPORT_TYPES])}",
        )
    named_transport = PROFILE_TRANSPORTS[active_profile]
    if transport != named_transport:
        raise ProfileError(
            header=active_profile,
            msg=f"Transport {transport!r} disagrees with the profile name, which says {named_transport!r}",
        )

    services = profile.get("services", {})
    if not (services):
        raise ProfileError(header=active_profile, msg="Undefined services")

    for service_name, service_config in services.items():
        if service_name in PER_SOURCE_APP_KEYS:
            raise ProfileError(
                header=active_profile,
                msg=f"{service_name} runs one container per source, never as a profile's service. Set {PER_SOURCE_APP_KEYS[service_name]}: true instead",
            )
        if service_name not in SERVICES:
            raise ProfileError(
                header=active_profile,
                msg=f"Service {service_name!r} unknown. Available services:\n{'\n'.join([f'- {service}' for service in SERVICES])}",
            )
        if not (isinstance(service_config, dict)) or (
            PROFILE_SERVICE_CONFIG_YAML_FIELD not in service_config
        ):
            raise ProfileError(
                header=active_profile,
                msg=f"Missing {PROFILE_SERVICE_CONFIG_YAML_FIELD!r} value for service {service_name!r}",
            )
        config_file = CONFIG_DIR / service_config[PROFILE_SERVICE_CONFIG_YAML_FIELD]
        if not (config_file.is_file()):
            raise ProfileError(
                header=active_profile,
                msg=f"Config file {_rel_path(path=config_file)!r} not found.",
            )

    return (
        active_profile,
        transport,
        services,
        _footprint(profile=profile, profile_name=active_profile),
    )


def _origin(*, environ: Mapping[str, str], keys: Sequence[str]) -> str:
    """Return the first of keys holding a value, else compose's default origin."""
    for key in keys:
        value = environ.get(key, "").strip().rstrip("/")
        if value:
            return value
    return DEFAULT_EXTERNAL_ORIGIN


def _admin_links(
    *,
    auth: bool,
    environ: Mapping[str, str],
    running: Collection[str],
    unpublished: Collection[str],
) -> list[dict[str, str]]:
    """Return the admin UIs this stack runs and publishes, as DFE_ENGINE_ADMIN_LINKS entries.

    Each URL is the one docker-compose.yml builds for that surface: its origin
    override, else DFE_EXTERNAL_ORIGIN, then the host port. Behind the auth
    profile the override is the oauth2-proxy one, because the proxy's callback is
    where the browser lands after sign-in. Under console TLS the UI itself serves
    plain http and only its oauth2-proxy serves https, so an ungated link takes the
    http scheme.
    """
    links: list[dict[str, str]] = []
    for component, ui in ADMIN_UIS.items():
        if component not in running or component in unpublished:
            continue
        override = OAUTH2_PROXY_ORIGIN_VAR if auth else ui.origin_var
        origin = _origin(
            environ=environ,
            keys=[key for key in (override, EXTERNAL_ORIGIN_KEY) if key],
        )
        if proxy_tls_on(values=environ) and not (auth):
            origin = f"http://{origin.partition('://')[2] or origin}"
        port = environ.get(ui.port_var, "").strip() or ui.default_port
        links.append(
            {
                "name": ui.name,
                "purpose": ui.purpose,
                "url": f"{origin}:{port}",
                "probe_url": ui.probe_url,
            }
        )
    return links


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Resolve the active service profile into .tmp/profile.mk."
    )
    parser.add_argument(
        "--unpublished",
        action="append",
        choices=sorted(ADMIN_UIS),
        default=[],
        help="an infra UI the exposure dials take off the host (repeatable)",
    )
    parser.add_argument(
        "--local",
        action="append",
        default=[],
        help="a component `make dev LOCAL=...` builds, whose per-source instances "
        "then run its local image (repeatable)",
    )
    parser.add_argument(
        "--local-overlay",
        default=None,
        help="the overlay a `make dev` build recorded, whose per-source apps then run "
        "their local image",
        type=Path,
    )
    parser.add_argument(
        "--local-per-source",
        action="store_true",
        help="put every per-source app the profile runs on its local image, as a "
        "`make dev` with no LOCAL builds each one",
    )
    parser.add_argument(
        "--usage",
        action="store_true",
        help="also export the CPU limit of each service the stack runs, which the "
        "collector reports as cores deployed. It asks docker compose, so only the "
        "goals that start services pass it",
    )
    return parser.parse_args(list(argv))


def engine_tier(
    *,
    configured_broker: str,
    profile_name: str,
    renders: bool,
    transport: str,
) -> dict[str, str]:
    """What dfe-engine is told about one tier, keyed by the variable .tmp/profile.mk exports each setting as.

    The rendered-config, contract and catalogue paths are empty where the engine renders nothing.
    """
    bus = transport == "kafka"
    return {
        APP_CONFIG_MOUNT_VAR: APP_CONFIG_MOUNT,
        ENGINE_APP_CONFIG_BASE_DIR_VAR: ENGINE_APP_CONFIG_BASE_DIR if renders else "",
        ENGINE_APP_CONFIG_DIR_VAR: ENGINE_APP_CONFIG_DIR if renders else "",
        ENGINE_BROKER_ENV_VAR: tier_broker(
            configured=configured_broker, transport=transport
        ),
        ENGINE_CONTRACT_DIR_VAR: (
            f"{ENGINE_CONTENT_DIR}/{ENGINE_CONTRACT_SUBDIR}" if renders else ""
        ),
        # docker-slim or docker-single, which the engine seeds its default app instances from and reports as its deployment profile
        STACK_PROFILE_VAR: f"docker-{profile_name}",
        # The engine refuses a source on the other transport at save
        TRANSPORT_BUS_PRESENT_VAR: "true" if bus else "false",
        TRANSPORT_DEFAULT_VAR: "bus" if bus else "direct",
    }


def parse_yaml(*, text: str) -> dict[str, object]:
    """Parse a minimal YAML subset into nested dicts with string values."""
    root = {}
    stack = [(root, -1)]

    for line_num, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not (line) or (line.isspace()) or (line.startswith("#")):
            continue

        indent = len(raw_line) - len(raw_line.lstrip())
        while len(stack) > 1 and stack[-1][1] >= indent:
            stack.pop()
        parent = stack[-1][0]

        if ": " in line:
            key, value = line.split(": ", 1)
            value = value.strip('"')
            parent[key] = value
        elif line.endswith(":"):
            key = line[:-1]
            child = {}
            parent[key] = child
            stack.append((child, indent))
        else:
            raise ProfileError(msg=f"Line {line_num} cannot be parsed: {line!r}")
    return root


def per_source_apps(
    *, profile: dict[str, object], profile_name: str, renders: bool
) -> list[str]:
    """The apps this profile runs one container per source of, each reading the config dfe-engine renders for its source.

    A profile with its core footprint switched off renders nothing, so it runs none there rather than failing.
    """
    enabled = []
    for app, key in PER_SOURCE_APP_KEYS.items():
        declared = profile.get(key, "false")
        if not (isinstance(declared, str)) or (
            declared.strip().lower() not in ("false", "true")
        ):
            raise ProfileError(
                header=profile_name, msg=f"{key!r} must be true or false"
            )
        if declared.strip().lower() == "false":
            continue
        enabled.append(app)
    return enabled if renders else []


def profile_env(*, lines: Sequence[str]) -> str:
    """The `export NAME := value` lines of profile.mk as a dotenv file, so a bare `docker compose --env-file .tmp/profile.env` gets what make hands it."""
    out = []
    for line in lines:
        name, sep, value = line.removeprefix("export ").partition(" := ")
        if not (sep) or not (name.startswith("DFE_")):
            continue
        if "'" in value:
            escaped = (
                value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
            )
            out.append(f'{name}="{escaped}"')
        else:
            out.append(f"{name}='{value}'")
    return "\n".join(out) + "\n"


def tier_broker(*, configured: str, transport: str) -> str:
    """The broker a tier's apps and dfe-engine dial: `configured`, else the in-stack one, on the bus and none on direct gRPC, so no app opens a Kafka client there."""
    if transport != "kafka":
        return ""
    return (configured.strip()) or (IN_STACK_BROKER)


def tier_receiver_dlq_mode(*, transport: str) -> str:
    """The receiver's dead-letter backend: the spool file alone on direct gRPC, where no broker exists to try first, else unset for its cascade."""
    return "" if transport == "kafka" else "file_only"


def main(argv: Sequence[str] = ()) -> int:
    args = _parse_args(argv)
    try:
        if not (SERVICE_PROFILES_FILE.is_file()):
            raise ProfileError(
                header=_rel_path(path=SERVICE_PROFILES_FILE),
                msg=f"File not found at {_rel_path(path=SERVICE_PROFILES_FILE)!r}",
            )

        _load_dotenv()
        data = parse_yaml(
            text=SERVICE_PROFILES_FILE.read_text(encoding="utf-8", errors="replace")
        )
        active_profile, transport, services, footprint = _resolve_profile(data=data)

        # Build infra compose profile flags
        profiles = []
        if footprint["auth"]:
            _validate_auth()
            profiles.append("auth")
        if footprint["clickhouse"]:
            profiles.append("clickhouse")
        if footprint["otel"]:
            profiles.append("otel")
        if footprint["gnmic"]:
            profiles.append("gnmic")
        kafka_ui_enabled = False
        if transport == "kafka":
            backend = (
                os.environ.get("KAFKA_BACKEND", SERVICE_KAFKA_DEFAULT).strip().lower()
            )
            if backend not in SERVICE_KAFKA_OPTIONS:
                raise ProfileError(
                    msg=f"Kafka backend {backend!r} unknown. Available Kafka backends:\n{'\n'.join([f'- {option}' for option in SERVICE_KAFKA_OPTIONS])}",
                )
            profiles.append(SERVICE_KAFKA_OPTIONS[backend])
            # No broker, no Kafka UI -- the grpc transport starts neither.
            if footprint["kafbat"]:
                profiles.append("kafka-ui")
                kafka_ui_enabled = True

        # Write to .tmp/profile.mk ($(shell) collapses newlines)
        lines = []
        profile_flags = " ".join(f"--profile {profile}" for profile in profiles)
        lines.append(f"export PROFILE_FLAGS := {profile_flags}")
        # Whether the ENGINE renders this tier's app config, which is also what
        # decides whether its instance index is this deployment's or a leftover.
        renders = footprint["core"]
        source_apps = per_source_apps(
            profile=data[PROFILE_LIST_YAML_FIELD][active_profile],
            profile_name=active_profile,
            renders=renders,
        )
        local = list(args.local)
        if args.local_overlay is not None:
            local += overlay_components(path=args.local_overlay)
        if args.local_per_source:
            local += source_apps
        instance_services = _instance_services(
            container_logs=footprint["otel"]
            and _env_truthy(default=True, name="DFE_CONTAINER_LOGS_ENABLED"),
            enabled=[app for app in source_apps if app not in SHARED_SOURCE_APPS],
            local=local,
            profile=active_profile,
            renders=renders,
        )

        # ClickHouse stays out of this list -- it starts via its compose profile
        # and the depends_on of whatever needs it. DFE_SERVICES is also what
        # build_dev_images.py builds and what `SERVICES=` narrows against.
        service_list = sorted(services.keys())
        service_list.extend(app for app in source_apps if app in SHARED_SOURCE_APPS)
        # A generated instance service nothing names is a container never started.
        service_list.extend(instance_services)
        if kafka_ui_enabled:
            service_list.append("kafka-ui")
        if footprint["core"]:
            service_list.extend(CORE_SERVICES)
        if footprint["hyperdx"]:
            service_list.extend(HYPERDX_SERVICES)
        if footprint["otel"]:
            service_list.extend(OTEL_SERVICES)
        if footprint["gnmic"]:
            service_list.extend(GNMIC_SERVICES)
        if footprint["auth"]:
            if kafka_ui_enabled:
                service_list.extend(AUTH_KAFBAT_SERVICES)
            if footprint["hyperdx"]:
                service_list.extend(AUTH_HYPERDX_SERVICES)
        lines.append(f"export DFE_SERVICES := {' '.join(service_list)}")

        # The limits the collector reports, read from the services this resolve starts, so only a stack with a collector needs them
        if args.usage and footprint["otel"]:
            fragment = instances.COMPOSE_INSTANCES_FILE if instance_services else None
            lines += usage_cores.profile_lines(
                fragment=fragment,
                profiles=profiles,
                services=service_list,
            )

        # What the engine is told about this tier, each line emitted unconditionally and empty where it does not apply, so the included file settles. .env may name another broker and move the content volume's mount
        tier = engine_tier(
            configured_broker=os.environ.get(ENGINE_BROKER_ENV_VAR, ""),
            profile_name=active_profile,
            renders=renders,
            transport=transport,
        )
        lines += [f"export {name} := {value}" for name, value in tier.items()]

        lines.append(
            f"export {RECEIVER_DLQ_MODE_VAR} := {tier_receiver_dlq_mode(transport=transport)}"
        )

        # The console version the engine reports. Emitted unconditionally, empty
        # when nothing is pinned, so the included file settles on every make pass.
        ui_ref = os.environ.get(UI_VERSION_ENV_VAR, "").strip()
        lines.append(f"export {UI_VERSION_TAG_VAR} := {ui_ref.split('@', 1)[0]}")

        # `LOCAL=` names components to BUILD, which is a smaller set than the
        # services a profile runs, so make validates it against the builder's own
        # list rather than against DFE_SERVICES.
        lines.append(
            f"export DFE_BUILDABLE_SERVICES := {' '.join(buildable_components())}"
        )

        # The Makefile decides the compose fragment chain from this, so profile
        # key and env var can never disagree about whether auth is armed.
        # Emitted unconditionally -- a line that vanishes when its own value is
        # false would make the included file re-settle on every make pass.
        lines.append(
            f"export DFE_AUTH_RESOLVED := {'true' if footprint['auth'] else 'false'}"
        )

        # Same contract for the collector: container stdout is shipped to it, so
        # the log-driver fragment only makes sense where it is running.
        lines.append(
            f"export DFE_OTEL_RESOLVED := {'true' if footprint['otel'] else 'false'}"
        )

        # The engine drives dfe-hyperdx's team, connections and sources, so it is
        # pointed at dfe-hyperdx exactly when the resolved footprint runs it. Both
        # lines are emitted unconditionally, so the included file settles.
        lines.append(
            f"export {HYPERDX_RESOLVED_VAR} := "
            f"{'true' if footprint['hyperdx'] else 'false'}"
        )
        hyperdx_base = (
            os.environ.get(HYPERDX_BASE_URL_ENV_VAR, "").strip() or IN_STACK_HYPERDX
        )
        lines.append(
            f"export {HYPERDX_RESOLVED_BASE_URL_VAR} := "
            f"{hyperdx_base if footprint['hyperdx'] else ''}"
        )

        # The admin UIs the engine lists, from the footprint that starts them and
        # the dials that publish them. Emitted unconditionally, `[]` when none.
        running = set()
        if kafka_ui_enabled:
            running.add("kafbat")
        if footprint["hyperdx"]:
            running.add("hyperdx")
        links = _admin_links(
            auth=footprint["auth"],
            environ=os.environ,
            running=running,
            unpublished=args.unpublished,
        )
        lines.append(
            f"export {ADMIN_LINKS_VAR} := {json.dumps(links, separators=(',', ':'))}"
        )

        # Point the services at the endpoint .env names, an external OTLP backend,
        # else at the bundled collector when it runs, else nowhere.
        #
        # Emitted UNCONDITIONALLY, taking the env value when there is one. Make
        # re-execs after rebuilding an included makefile, so a line that appears
        # only when its own variable is unset removes itself on the next pass and
        # the file never settles -- `make ci` then restarts forever.
        endpoint = os.environ.get(OTEL_ENDPOINT_ENV_VAR, "").strip() or (
            OTEL_BUNDLED_ENDPOINT if footprint["otel"] else ""
        )
        lines.append(f"export {OTEL_ENDPOINT_ENV_VAR} := {endpoint}")
        lines.append(
            f"export {OTEL_HTTP_ENDPOINT_ENV_VAR} := "
            f"{otel_http_endpoint(endpoint) if endpoint else ''}"
        )

        for service_name, service_config in services.items():
            var_name = SERVICE_TO_CONFIG_VAR[service_name]
            lines.append(f"export {var_name} := {service_config['config_path']}")

        for service_name, var_name in SERVICE_TO_RENDERED_CONFIG_VAR.items():
            rendered = (
                f"{APP_CONFIG_MOUNT}/{service_name}/{SERVICE_CONFIG_FILE[service_name]}"
                if renders and service_name in services
                else ""
            )
            lines.append(f"export {var_name} := {rendered}")

        # Whether the Makefile chains the generated fragment. Emitted
        # unconditionally, for the reason the keys above are.
        lines.append(
            f"export DFE_INSTANCES_RESOLVED := {'true' if instance_services else 'false'}"
        )
        # The per-source apps this profile runs, which `make sources` seeds and `LOCAL=` may build, emitted unconditionally for the reason the keys above are
        lines.append(f"export {PER_SOURCE_APPS_VAR} := {' '.join(source_apps)}")

        new_content = "\n".join(lines) + "\n"
        if (
            not (PROFILE_MK.exists())
            or PROFILE_MK.read_text(encoding="utf-8") != new_content
        ):
            PROFILE_MK.parent.mkdir(exist_ok=True, parents=True)
            PROFILE_MK.write_text(new_content, encoding="utf-8")
        # Same values for a bare `docker compose`, which never reads make's environment
        env_content = profile_env(lines=lines)
        profile_env_file = PROFILE_MK.with_name(PROFILE_ENV_NAME)
        if not (profile_env_file.exists()) or (
            profile_env_file.read_text(encoding="utf-8") != env_content
        ):
            profile_env_file.write_text(env_content, encoding="utf-8")
    except ProfileError as error:
        PROFILE_MK.unlink(missing_ok=True)
        PROFILE_MK.with_name(PROFILE_ENV_NAME).unlink(missing_ok=True)
        _print(header=error.header, msg=error.msg)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
