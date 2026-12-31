# Project:   dfe-docker
# File:      Makefile
# Purpose:   Convenience targets for Docker Compose stack
# Language:  Makefile
#
# License:   BUSL-1.1
# Copyright: (c) 2026 HYPERI PTY LIMITED

.DEFAULT_GOAL := help
export PYTHONPYCACHEPREFIX := $(CURDIR)/.tmp/pycache
# The parse writes generated compose files into .tmp/, which a fresh checkout lacks
$(shell mkdir -p .tmp)

# Read only when present, because make builds a missing include before any goal
# and `make help` must not mint secrets. Goals that need .env depend on it.
-include $(wildcard .env)

# `include` makes these make-variables, not environment ones, so the helper
# scripts (post, test-flows, test-source, test_e2e) read an empty password and
# every ClickHouse query 401s. Compose reads .env itself and is unaffected.
export CLICKHOUSE_HOST
export CLICKHOUSE_HTTP_PORT
export CLICKHOUSE_PASSWORD
export CLICKHOUSE_URL
export CLICKHOUSE_USERNAME

# Strips the spaces an inline comment leaves before the `#` in a pin, which compose rejects as "invalid reference format"
$(foreach pin,$(filter DFE_%_VERSION DFE_%_VERSION_TAG,$(.VARIABLES)),$(eval $(pin) := $(strip $($(pin)))))

# The host user, which dfe-ui runs as under LIVE_UI=1, both proxies under console TLS and check-proxy's Envoy always, so what they write or read in the checkout stays its own. Its GID is also the group every stack adds to dfe-engine, which is how it writes env/<app>.custom.env into the checkout
export DFE_DEV_UID := $(shell id -u)
export DFE_DEV_GID := $(shell id -g)

# DFE_DATA_ROOT (env, else .env) rehomes every stateful volume onto that path via compose/storage.yml. STORAGE_FLAGS carries it onto the targets that pass -f themselves
DFE_DATA_ROOT ?= $(shell sed -n 's/^DFE_DATA_ROOT=//p' .env 2>/dev/null)
ifneq ($(strip $(DFE_DATA_ROOT)),)
    export DFE_DATA_ROOT
    STORAGE_CHAIN := :compose/storage.yml
    STORAGE_FLAGS := -f compose/storage.yml
endif

# Goals that run without a resolved profile, so a fresh checkout can be checked
# and a stack on a broken profile can still be stopped.
BOOTSTRAP_GOALS := init env-files creds certs up demo dev-posture e2e-posture e2e-posture-off e2e-posture-check help stack dial modes down clean demo-stop limits check check-compose check-hardfail check-dockerfile check-docs check-locks check-proxy check-python check-tests print-default-profile print-demo-container print-demo-stream publish-compose

# Resolve the active profile only when a goal actually needs the compose stack
ifneq (,$(filter-out $(BOOTSTRAP_GOALS),$(or $(MAKECMDGOALS),help)))
    include .tmp/profile.mk
    SERVICES ?=
    ifeq ($(strip $(SERVICES)),)
        ACTIVE_SERVICES := $(DFE_SERVICES)
    else
        # On a fresh checkout make parses once before .tmp/profile.mk exists, then remakes it and parses again, so the name check only means anything on the second pass, when DFE_SERVICES is populated. `apply` skips it: it names instances declared since .tmp/profile.mk was last written, so the make it starts checks them against the re-resolved list instead
        ifneq ($(strip $(DFE_SERVICES)),)
            ifeq ($(filter apply,$(MAKECMDGOALS)),)
                INVALID_SERVICES := $(filter-out $(DFE_SERVICES),$(SERVICES))
                ifneq ($(INVALID_SERVICES),)
                    $(error 'SERVICES' contains names not in the resolved stack: $(INVALID_SERVICES). Available: $(DFE_SERVICES))
                endif
            endif
        endif
        ACTIVE_SERVICES := $(filter $(SERVICES),$(DFE_SERVICES))
    endif
    # The overlay every dev compose call names, which the build writes to put what it built on `:local`. LOCAL="dfe-engine dfe-ui" builds only those
    LOCAL ?=
    LOCAL_OVERLAY := .tmp/docker-compose.local.yml
    # Empty until a build writes it, so no dev chain names a missing file
    $(if $(wildcard $(LOCAL_OVERLAY)),,$(file > $(LOCAL_OVERLAY),services: {}))
    # Expanded at use time, since UI_FLAGS is filled below. The pull runs before the build, so it names no overlay and every image resolves to its registry pin
    DEV_PULL_FLAGS = -f docker-compose.yml $(STORAGE_FLAGS) $(UI_FLAGS) $(LIVE_UI_FLAGS) $(LIVE_ENGINE_FLAGS)
    DEV_FLAGS = -f docker-compose.yml -f $(LOCAL_OVERLAY) $(STORAGE_FLAGS) $(UI_FLAGS) $(LIVE_UI_FLAGS) $(LIVE_ENGINE_FLAGS)
    # `LIVE_UI=1` runs dfe-ui from the checkout, so there is no dfe-ui image to build.
    LIVE_UI_SKIP := $(if $(strip $(LIVE_UI)),dfe-ui)
    ifeq ($(strip $(LOCAL)),)
        # DFE_SERVICES names a per-source app's instances and never the app, so the apps the profile runs per source are built beside it. The build records what it made in the overlay, which `make apply` reads to keep an instance on its local image
        DEV_BUILD := $(filter-out $(LIVE_UI_SKIP),$(ACTIVE_SERVICES)) $(DFE_PER_SOURCE_APPS)
        DEV_OVERLAY_ARG := --record $(LOCAL_OVERLAY)
    else
        # Validated against the buildable set rather than the resolved stack: a
        # name the builder skips builds nothing and leaves nothing to overlay.
        ifneq ($(strip $(DFE_BUILDABLE_SERVICES)),)
            UNBUILDABLE_LOCAL := $(filter-out $(DFE_BUILDABLE_SERVICES),$(LOCAL))
            ifneq ($(UNBUILDABLE_LOCAL),)
                $(error 'LOCAL' contains names this repo cannot build from source: $(UNBUILDABLE_LOCAL). Buildable: $(DFE_BUILDABLE_SERVICES))
            endif
        endif
        # DFE_SERVICES names a per-source app's instances and never the app, so the apps the profile runs per source are named beside it
        ifneq ($(strip $(DFE_SERVICES)),)
            INVALID_LOCAL := $(filter-out $(DFE_SERVICES) $(DFE_PER_SOURCE_APPS),$(LOCAL))
            ifneq ($(INVALID_LOCAL),)
                $(error 'LOCAL' contains names not in the resolved stack: $(INVALID_LOCAL). Available: $(DFE_SERVICES) $(DFE_PER_SOURCE_APPS))
            endif
        endif
        ifneq ($(filter $(LIVE_UI_SKIP),$(LOCAL)),)
            $(error LIVE_UI=1 runs dfe-ui from your checkout with `next dev`, so there is no dfe-ui image to build. Drop dfe-ui from LOCAL)
        endif
        DEV_BUILD := $(LOCAL)
        DEV_OVERLAY_ARG := --overlay $(LOCAL_OVERLAY)
    endif
endif

# ---------------------------------------------------------------------------
# Console TLS is on unless DFE_PROXY_TLS=false: docs/configuration.md, "Console TLS".
# Exported, so every helper a recipe runs reads the answer make acted on and not a key .env may lack.
# ---------------------------------------------------------------------------
DFE_PROXY_TLS ?= true
export DFE_PROXY_TLS

# ---------------------------------------------------------------------------
# Web UI exposure: docs/operating.md, "Web UIs: one scope dial, one kill switch".
# Below the profile block, because DFE_AUTH_RESOLVED comes from .tmp/profile.mk.
# ---------------------------------------------------------------------------
DFE_BIND_SCOPE ?= localhost
ifeq ($(strip $(DFE_BIND_SCOPE)),localhost)
    export DFE_UI_BIND_HOST := 127.0.0.1
else ifeq ($(strip $(DFE_BIND_SCOPE)),all)
    export DFE_UI_BIND_HOST := 0.0.0.0
else
    $(error DFE_BIND_SCOPE must be `localhost` or `all`, got '$(strip $(DFE_BIND_SCOPE))')
endif

# DFE_BIND_SCOPE=all needs DFE_EXTERNAL_ORIGIN on the goals that start or self-test
# the stack: docs/configuration.md, "External origin".
ORIGIN_GOALS := dev ci up apply infra post test-source test-flows test-gnmi print-compose-env
# The e2e suites start a stack per test and probe the console at DFE_EXTERNAL_ORIGIN's host under console TLS, so there they need what a start goal needs.
E2E_GOALS := test-e2e test-resilience
ifeq ($(strip $(DFE_PROXY_TLS)),true)
    ORIGIN_GOALS += $(E2E_GOALS)
endif
# Origins a browser on another machine cannot use, the wildcard bind address included.
# scripts/_common.py keeps the same set for the helpers that read the key.
LOOPBACK_ORIGINS := http://localhost https://localhost http://127.0.0.1 https://127.0.0.1 http://[::1] https://[::1] http://0.0.0.0 https://0.0.0.0
ifeq ($(strip $(DFE_BIND_SCOPE)),all)
    ifneq (,$(filter $(ORIGIN_GOALS),$(or $(MAKECMDGOALS),help)))
        ORIGIN_UNUSABLE := $(if $(strip $(DFE_EXTERNAL_ORIGIN)),$(filter $(strip $(DFE_EXTERNAL_ORIGIN)),$(LOOPBACK_ORIGINS)),unset)
        ifneq ($(ORIGIN_UNUSABLE),)
            $(error DFE_BIND_SCOPE=all publishes the UIs beyond loopback, so DFE_EXTERNAL_ORIGIN must name the address browsers use -- it is $(if $(strip $(DFE_EXTERNAL_ORIGIN)),'$(strip $(DFE_EXTERNAL_ORIGIN))',unset). dfe-hyperdx's frame-ancestors policy and every next-auth redirect are built from it, so the console loads with its observability views blocked and sends logins back to the wrong host. Set DFE_EXTERNAL_ORIGIN=$(if $(filter true,$(strip $(DFE_PROXY_TLS))),https,http)://<the address browsers use> in .env or the environment, or leave DFE_BIND_SCOPE=localhost)
        endif
    endif
endif

# Compose appends `:<port>` to each of these (next-auth's NEXTAUTH_URL, dfe-hyperdx's FRONTEND_URL, the oauth2-proxy callbacks), so a value that already carries a port, a path or a query builds a URL no browser can parse: dfe-ui answers 500 on `https://host:3000:3000`. DFE_EXTERNAL_ORIGIN and DFE_HYPERDX_APP_URL also feed dfe-proxy's frame-ancestors source list, where a `;` in the value starts a new directive. Each must be a scheme and a host only, on every stack and with TLS on or off.
APPENDED_ORIGINS := DFE_EXTERNAL_ORIGIN DFE_HYPERDX_APP_URL DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN
# The value without the surrounding quotes compose strips and make keeps.
origin_value = $(patsubst "%",%,$(patsubst '%',%,$(strip $($(1)))))
# What follows the scheme.
origin_rest = $(patsubst https://%,%,$(patsubst http://%,%,$(call origin_value,$(1))))
# The characters a host is made of: letters, digits, dot, hyphen and underscore in a name or an IPv4 address, hex digits, colon and dot inside the brackets of an IPv6 one.
ORIGIN_NAME_CHARS := a b c d e f g h i j k l m n o p q r s t u v w x y z A B C D E F G H I J K L M N O P Q R S T U V W X Y Z 0 1 2 3 4 5 6 7 8 9 . - _
ORIGIN_V6_CHARS := a b c d e f A B C D E F 0 1 2 3 4 5 6 7 8 9 : .
# The text with every character in the list removed, so what is left is what the list does not allow.
origin_strip = $(if $(2),$(call origin_strip,$(subst $(firstword $(2)),,$(1)),$(wordlist 2,$(words $(2)),$(2))),$(1))
# The characters of one host that no host holds, empty when it is all host. A bracketed host must hold a colon, as every IPv6 address does.
origin_bad = $(if $(filter [%],$(1)),$(if $(findstring :,$(1)),$(call origin_strip,$(patsubst [%],%,$(1)),$(ORIGIN_V6_CHARS)),$(1)),$(call origin_strip,$(1),$(ORIGIN_NAME_CHARS)))
# The same for everything after the scheme, once the checks for a path, a query and a port have passed.
origin_stray = $(call origin_bad,$(call origin_rest,$(1)))
# What is wrong with one origin, empty when it is a scheme and a host or unset. A bracketed IPv6 host keeps its colons.
origin_fault = $(if $(call origin_value,$(1)),$(strip \
    $(if $(word 2,$(call origin_value,$(1))),contains a space,\
    $(if $(filter http://% https://%,$(call origin_value,$(1))),\
    $(if $(call origin_rest,$(1)),\
    $(if $(findstring /,$(call origin_rest,$(1))),carries a path (a trailing slash counts),\
    $(if $(findstring ?,$(call origin_rest,$(1))),carries a query,\
    $(if $(and $(findstring :,$(call origin_rest,$(1))),$(if $(filter [%],$(call origin_rest,$(1))),,colon)),carries a port,\
    $(if $(call origin_stray,$(1)),carries characters a host cannot hold: `$(call origin_stray,$(1))`)))),\
    names no host),\
    has no http:// or https:// scheme))))
# The host the value names, a bracketed IPv6 one whole.
origin_host = $(if $(filter [%,$(call origin_rest,$(1))),$(firstword $(subst ], ,$(call origin_rest,$(1))))],$(firstword $(subst /, ,$(subst ?, ,$(subst :, ,$(call origin_rest,$(1)))))))
# The scheme and host the value meant: its own scheme, else https under console TLS and http without. A host with a character no host holds is not repeated back.
origin_fix = $(if $(filter http://%,$(call origin_value,$(1))),http,$(if $(or $(filter https://%,$(call origin_value,$(1))),$(filter true,$(strip $(DFE_PROXY_TLS)))),https,http))://$(or $(if $(call origin_bad,$(call origin_host,$(1))),,$(call origin_host,$(1))),<the host browsers use>)
ifneq (,$(filter $(ORIGIN_GOALS),$(or $(MAKECMDGOALS),help)))
    ORIGIN_MALFORMED := $(firstword $(foreach key,$(APPENDED_ORIGINS),$(if $(call origin_fault,$(key)),$(key))))
    # Why a fault matters: a port or path breaks the URLs compose builds, a stray character can rewrite the frame-ancestors policy dfe-proxy builds from the same value.
    ORIGIN_WHY_PORT = compose appends the port itself (DFE_UI_PORT for the console), so this value builds $(call origin_value,$(ORIGIN_MALFORMED)):$(or $(strip $(DFE_UI_PORT)),3000) and the console answers 500
    ORIGIN_WHY_STRAY = compose writes it into URLs and into dfe-proxy's frame-ancestors source list, where a `;` starts a new directive, so a character no host holds can rewrite the policy
    ifneq ($(ORIGIN_MALFORMED),)
        $(error $(ORIGIN_MALFORMED)='$(call origin_value,$(ORIGIN_MALFORMED))' $(call origin_fault,$(ORIGIN_MALFORMED)). It must be a scheme and a host only, no port: $(if $(findstring carries characters,$(call origin_fault,$(ORIGIN_MALFORMED))),$(ORIGIN_WHY_STRAY),$(ORIGIN_WHY_PORT)). Set $(ORIGIN_MALFORMED)=$(call origin_fix,$(ORIGIN_MALFORMED)))
    endif
endif

DFE_INFRA_UIS_EXTERNAL ?= true
DFE_UI_EXTERNAL ?= true
DFE_ENGINE_API_EXTERNAL ?= true
DFE_KAFBAT_UI_EXTERNAL ?= true
DFE_HYPERDX_UI_EXTERNAL ?= true

# A typo in an exposure flag must fail the run rather than silently pick a side.
EXPOSURE_FLAGS := DFE_INFRA_UIS_EXTERNAL DFE_UI_EXTERNAL DFE_ENGINE_API_EXTERNAL DFE_KAFBAT_UI_EXTERNAL DFE_HYPERDX_UI_EXTERNAL
BAD_EXPOSURE := $(strip $(foreach flag,$(EXPOSURE_FLAGS),$(if $(filter-out true false,$(strip $($(flag)))),$(flag)='$(strip $($(flag)))')))
ifneq ($(BAD_EXPOSURE),)
    $(error exposure flags must be `true` or `false`: $(BAD_EXPOSURE))
endif

# An infra UI is gated when the kill switch is off OR its own flag is false.
KAFBAT_GATED := $(filter-out truetrue,$(strip $(DFE_INFRA_UIS_EXTERNAL))$(strip $(DFE_KAFBAT_UI_EXTERNAL)))
HYPERDX_GATED := $(filter-out truetrue,$(strip $(DFE_INFRA_UIS_EXTERNAL))$(strip $(DFE_HYPERDX_UI_EXTERNAL)))

# One fragment onto both chains: COMPOSE_FILE for plain `docker compose` calls,
# and the explicit -f list for the targets that pass files themselves. Every
# chained fragment goes through here, not only the UI exposure ones.
define chain_fragment
UI_CHAIN := $$(UI_CHAIN):$(1)
UI_FLAGS := $$(UI_FLAGS) -f $(1)
endef

UI_CHAIN :=
UI_FLAGS :=

# The services whose host ports the exposure dials take away. dfe-proxy carries the console and dfe-hyperdx-proxy both dfe-hyperdx origins
UNPUBLISHED :=
ifeq ($(strip $(DFE_UI_EXTERNAL)),false)
    UNPUBLISHED += dfe-proxy
endif
ifeq ($(strip $(DFE_ENGINE_API_EXTERNAL)),false)
    UNPUBLISHED += dfe-engine
endif

# Infra class. With the auth profile armed each infra UI moves BEHIND its
# oauth2-proxy, so its own port is unpublished either way and the gate lands on
# the proxy instead.
ifeq ($(strip $(DFE_AUTH_RESOLVED)),true)
    UNPUBLISHED += kafka-ui dfe-hyperdx-proxy
    ifneq ($(KAFBAT_GATED),)
        UNPUBLISHED += oauth2-proxy-kafbat
    endif
    ifneq ($(HYPERDX_GATED),)
        UNPUBLISHED += oauth2-proxy-hyperdx oauth2-proxy-hyperdx-api
    endif
else
    ifneq ($(KAFBAT_GATED),)
        UNPUBLISHED += kafka-ui
    endif
    ifneq ($(HYPERDX_GATED),)
        UNPUBLISHED += dfe-hyperdx-proxy
    endif
endif

# The line break $(file) writes between a fragment's lines
define newline


endef

# The console's dfe-hyperdx embed goes with dfe-hyperdx, auth or not, keeping the console's line. dfe-proxy's own reset drops both and a second key would be duplicate YAML. dfe-ui is told of no embed it can't load
EMBED_UNPUBLISHED := $(if $(filter dfe-proxy,$(UNPUBLISHED)),,$(HYPERDX_GATED))

ifneq ($(strip $(UNPUBLISHED))$(EMBED_UNPUBLISHED),)
    $(file > .tmp/docker-compose.unpublish.yml,# Generated by make$(newline)services:)
    $(foreach service,$(UNPUBLISHED),$(file >> .tmp/docker-compose.unpublish.yml,  $(service):$(newline)    ports: !reset []))
    ifneq ($(EMBED_UNPUBLISHED),)
        $(file >> .tmp/docker-compose.unpublish.yml,  dfe-proxy:$(newline)    ports: !override$(newline)      - $${DFE_UI_BIND_HOST:-127.0.0.1}:$${DFE_UI_PORT:-3000}:8080)
    endif
    ifneq ($(HYPERDX_GATED),)
        $(file >> .tmp/docker-compose.unpublish.yml,  dfe-ui:$(newline)    environment:$(newline)      HYPERDX_PORT: "")
    endif
    $(eval $(call chain_fragment,.tmp/docker-compose.unpublish.yml))
endif

# A receiver listener's host port publishes once its key is set. The listener itself is enabled in the receiver's config
RECEIVER_LISTENERS := BEATS:5044 GRPC:6000 HEC:8088 OTLP_GRPC:4317 OTLP_HTTP:4318 SYSLOG_UDP:514/udp SYSLOG_TCP:514 SYSLOG_TLS:6514 NETFLOW:2055/udp IPFIX:4739/udp SFLOW:6343/udp
RECEIVER_PORTS_SET := $(strip $(foreach listener,$(RECEIVER_LISTENERS),$(if $(strip $(DFE_RECEIVER_$(firstword $(subst :, ,$(listener)))_PORT)),$(listener))))

ifneq ($(RECEIVER_PORTS_SET),)
    $(file > .tmp/docker-compose.receiver-ports.yml,# Generated by make$(newline)services:$(newline)  dfe-receiver:$(newline)    ports:)
    $(foreach listener,$(RECEIVER_PORTS_SET),$(file >> .tmp/docker-compose.receiver-ports.yml,      - $${DFE_INGRESS_BIND_HOST:-0.0.0.0}:$${DFE_RECEIVER_$(firstword $(subst :, ,$(listener)))_PORT}:$(lastword $(subst :, ,$(listener)))))
    $(eval $(call chain_fragment,.tmp/docker-compose.receiver-ports.yml))
endif

# A host directory mounts read only into dfe-fetcher once DFE_FETCHER_INPUT_DIR is set, for a `sources.file` source to read. `create_host_path: false` makes a mistyped path fail the start instead of mounting an empty directory Docker made
ifneq ($(strip $(DFE_FETCHER_INPUT_DIR)),)
    $(file > .tmp/docker-compose.fetcher-input.yml,# Generated by make$(newline)services:$(newline)  dfe-fetcher:$(newline)    volumes:$(newline)      - type: bind$(newline)        source: $${DFE_FETCHER_INPUT_DIR}$(newline)        target: /mnt/input$(newline)        read_only: true$(newline)        bind:$(newline)          create_host_path: false)
    $(eval $(call chain_fragment,.tmp/docker-compose.fetcher-input.yml))
endif

# One service per app instance dfe-engine has rendered a config for, generated
# with the profile (scripts/instances.py). Empty for the bootstrap goals, which
# reads as off -- the safe direction for a target that only stops a stack.
ifeq ($(strip $(DFE_INSTANCES_RESOLVED)),true)
    $(eval $(call chain_fragment,.tmp/docker-compose.instances.yml))
endif

# Container stdout to the collector only where one runs, since the driver would queue lines for an endpoint nothing listens on (the bootstrap goals resolve empty, which reads as off)
DFE_CONTAINER_LOGS_ENABLED ?= true
ifeq ($(strip $(DFE_OTEL_RESOLVED))-$(strip $(DFE_CONTAINER_LOGS_ENABLED)),true-true)
    $(eval $(call chain_fragment,compose/container-logs.yml))
endif

# LIVE_UI=1 runs dfe-ui as `next dev` on the dev goals only (docs/live-console.md). It chains after the container-logs fragment because it puts dfe-ui back on the default log driver.
# The Node image comes from the checkout's own Dockerfile rather than a second pin here, read without a shell so a path with a quote in it stays a path.
LIVE_UI_GOALS := dev dev-build apply apply-services
ifneq ($(strip $(LIVE_UI)),)
    LIVE_UI_DOCKERFILE := $(firstword $(wildcard $(call origin_value,DFE_SRC_ROOT)/dfe-ui/Dockerfile))
    DFE_UI_NODE_IMAGE := $(if $(LIVE_UI_DOCKERFILE),$(firstword $(patsubst NODE_IMAGE=%,%,$(filter NODE_IMAGE=%,$(file < $(LIVE_UI_DOCKERFILE))))))
    export DFE_UI_NODE_IMAGE
    # Next lets hot reload through only from localhost or the host it serves on. It can only serve on a name, so an IP or loopback origin keeps the all-interfaces bind.
    LIVE_UI_ORIGIN_HOST := $(call origin_host,DFE_EXTERNAL_ORIGIN)
    LIVE_UI_ORIGIN_NAME := $(and $(filter-out localhost [%,$(LIVE_UI_ORIGIN_HOST)),$(subst .,,$(subst 0,,$(subst 1,,$(subst 2,,$(subst 3,,$(subst 4,,$(subst 5,,$(subst 6,,$(subst 7,,$(subst 8,,$(subst 9,,$(LIVE_UI_ORIGIN_HOST)))))))))))))
    export DFE_UI_DEV_HOST := $(if $(LIVE_UI_ORIGIN_NAME),$(LIVE_UI_ORIGIN_HOST),0.0.0.0)
    LIVE_UI_CHAIN := :compose/live-ui.yml
    LIVE_UI_FLAGS := -f compose/live-ui.yml
    # Refused here rather than at compose interpolation, which `make dev` reaches only after `down` has stopped the stack.
    ifneq (,$(filter $(LIVE_UI_GOALS),$(MAKECMDGOALS)))
        ifeq ($(strip $(DFE_UI_NODE_IMAGE)),)
            $(error LIVE_UI=1 reads the Node image from DFE_SRC_ROOT/dfe-ui/Dockerfile, but $(if $(LIVE_UI_DOCKERFILE),$(LIVE_UI_DOCKERFILE) declares no ARG NODE_IMAGE,DFE_SRC_ROOT='$(call origin_value,DFE_SRC_ROOT)' holds no dfe-ui/Dockerfile). Set DFE_SRC_ROOT to the directory holding your dfe-ui checkout)
        endif
    endif
endif

# LIVE_ENGINE=1 runs dfe-engine over DFE_SRC_ROOT/dfe-engine's source on the same dev goals, restarting it on each change (docs/live-console.md). Its image still supplies the dependencies.
ifneq ($(strip $(LIVE_ENGINE)),)
    LIVE_ENGINE_CHAIN := :compose/live-engine.yml
    LIVE_ENGINE_FLAGS := -f compose/live-engine.yml
    ifneq (,$(filter $(LIVE_UI_GOALS),$(MAKECMDGOALS)))
        ifeq ($(wildcard $(call origin_value,DFE_SRC_ROOT)/dfe-engine/src/dfe_engine/__init__.py),)
            $(error LIVE_ENGINE=1 mounts DFE_SRC_ROOT/dfe-engine/src/dfe_engine, but DFE_SRC_ROOT='$(call origin_value,DFE_SRC_ROOT)' holds no dfe-engine checkout. Set DFE_SRC_ROOT to the directory holding it)
        endif
    endif
endif

# ---------------------------------------------------------------------------
# Console TLS: docs/configuration.md, "Console TLS".
# scripts/proxy_tls.py does the subnet arithmetic make cannot.
# ---------------------------------------------------------------------------
# Exactly `true` or `false`, so a `True` or a `1` fails here rather than quietly serving plain http. Empty reads as false.
ifneq ($(filter-out true false,$(strip $(DFE_PROXY_TLS)))$(word 2,$(DFE_PROXY_TLS)),)
    $(error DFE_PROXY_TLS must be `true` or `false`, got '$(strip $(DFE_PROXY_TLS))')
endif

# Set before the dial so `make certs` writes where a later DFE_PROXY_TLS=true start reads
DFE_PROXY_CERT_DIR ?= ./certs
# The directory goes into a quoted shell argument, so one holding a quote is refused before the shell sees it
CERT_DIR_REFUSAL = $(if $(findstring ',$(DFE_PROXY_CERT_DIR)),$(error DFE_PROXY_CERT_DIR='$(DFE_PROXY_CERT_DIR)' holds a single quote, which ends the quoted shell argument it is passed in. Set DFE_PROXY_CERT_DIR to a path without one))
ifeq ($(strip $(DFE_PROXY_TLS)),true)
    # With no origin set the console is reached on this box, a name the certificate `make` mints holds. Set after the DFE_BIND_SCOPE=all guard, which still stops an unset origin
    ifeq ($(strip $(DFE_EXTERNAL_ORIGIN)),)
        export DFE_EXTERNAL_ORIGIN := https://localhost
    endif
    # The e2e suites verify the console's certificate against the CA `make certs` minted beside it. A CA-issued pair has no ca.crt, so those verify against the system trust store
    DFE_PROXY_CA_BUNDLE ?= $(wildcard $(DFE_PROXY_CERT_DIR)/ca.crt)
    export DFE_PROXY_CA_BUNDLE
    # Private space outside Docker's stock pools (172.17-31/16, 192.168/20) and the fleet's 172.16.0.0/12 pool.
    DFE_NETWORK_SUBNET ?= 10.207.0.0/24
    export DFE_NETWORK_SUBNET
    export DFE_PROXY_CERT_DIR
    PROXY_NETWORK := $(shell python3 scripts/proxy_tls.py network '$(strip $(DFE_NETWORK_SUBNET))')
    export DFE_PROXY_IP := $(word 1,$(PROXY_NETWORK))
    export DFE_NETWORK_IP_RANGE := $(word 2,$(PROXY_NETWORK))
    $(eval $(call chain_fragment,compose/tls.yml))
endif

# Only the start goals need the certificate, for the reason ORIGIN_GOALS gives. The auth refusal is in the .tmp/profile.mk recipe instead, because it reads DFE_AUTH_RESOLVED and this pass may still hold the previous run's
PROXY_TLS_START := $(and $(filter true,$(strip $(DFE_PROXY_TLS))),$(filter $(ORIGIN_GOALS),$(or $(MAKECMDGOALS),help)))
ifneq ($(PROXY_TLS_START),)
    ifeq ($(filter https://%,$(call origin_value,DFE_EXTERNAL_ORIGIN)),)
        $(error DFE_PROXY_TLS=true serves the console over https only, so DFE_EXTERNAL_ORIGIN must start with https:// and it is $(if $(strip $(DFE_EXTERNAL_ORIGIN)),'$(strip $(DFE_EXTERNAL_ORIGIN))',unset). next-auth builds every redirect from it and the proxy no longer answers plain http. Set DFE_EXTERNAL_ORIGIN=https://<the hostname the certificate names>, or DFE_PROXY_TLS=false to serve plain http)
    endif
    ifneq ($(call origin_value,DFE_HYPERDX_APP_URL),)
        ifeq ($(filter https://%,$(call origin_value,DFE_HYPERDX_APP_URL)),)
            $(error DFE_PROXY_TLS=true serves dfe-hyperdx over https, so DFE_HYPERDX_APP_URL must start with https:// or be unset. It is '$(strip $(DFE_HYPERDX_APP_URL))'. Set DFE_PROXY_TLS=false to serve plain http)
        endif
    endif
    ifneq ($(call origin_value,DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN),)
        ifeq ($(filter https://%,$(call origin_value,DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN)),)
            $(error DFE_PROXY_TLS=true serves the oauth2-proxy gates over https, so DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN must start with https:// or be unset. It is '$(strip $(DFE_OAUTH2_PROXY_EXTERNAL_ORIGIN))'. Set DFE_PROXY_TLS=false to serve plain http)
        endif
    endif
endif

# dfe-proxy's TLS ingest listener (config/proxy/envoy.tls.yaml) publishes once its key is set. The plain config has no such listener, so the key without the dial is refused on the goals that start a stack
ifneq ($(strip $(DFE_RECEIVER_HTTPS_PORT)),)
    ifeq ($(strip $(DFE_PROXY_TLS)),true)
        $(file > .tmp/docker-compose.receiver-https.yml,# Generated by make$(newline)services:$(newline)  dfe-proxy:$(newline)    ports:$(newline)      - $${DFE_INGRESS_BIND_HOST:-0.0.0.0}:$${DFE_RECEIVER_HTTPS_PORT}:8443)
        $(eval $(call chain_fragment,.tmp/docker-compose.receiver-https.yml))
    else ifneq (,$(filter $(ORIGIN_GOALS),$(MAKECMDGOALS)))
        $(error DFE_RECEIVER_HTTPS_PORT='$(strip $(DFE_RECEIVER_HTTPS_PORT))' publishes dfe-proxy's TLS ingest listener, which only exists under DFE_PROXY_TLS=true. Set DFE_PROXY_TLS=true and run `make certs`, or unset DFE_RECEIVER_HTTPS_PORT. Plain http ingest stays on DFE_RECEIVER_HTTP_PORT)
    endif
endif

# These goals recreate services on the network that exists, with no `make down` first, and the e2e suites keep ClickHouse and its network between tests. Docker cannot re-address a live network, so a stack whose network predates a DFE_PROXY_TLS flip would leave every recreated service Exited.
NETWORK_REUSE_GOALS := apply apply-services infra $(E2E_GOALS)
PROXY_NETWORK_REUSE := $(filter $(NETWORK_REUSE_GOALS),$(or $(MAKECMDGOALS),help))
# Compose names the default network after the project, which is COMPOSE_PROJECT_NAME or this directory.
PROXY_PROJECT := $(or $(strip $(COMPOSE_PROJECT_NAME)),$(notdir $(CURDIR)))
# The certificate pair, the subnet and the network as Docker holds it now. The helper prints the first problem, and nothing when there is none.
# A helper that exits non-zero printed no problem because it checked nothing, so that exit becomes the problem and the start is refused.
ifneq ($(PROXY_TLS_START)$(PROXY_NETWORK_REUSE),)
    $(CERT_DIR_REFUSAL)
    PROXY_TLS_PROBLEM := $(shell python3 scripts/proxy_tls.py precheck $(if $(PROXY_TLS_START),--certs --mint-host '$(or $(call origin_host,DFE_EXTERNAL_ORIGIN),localhost)' --overlap) $(if $(PROXY_NETWORK_REUSE),--toggle) --cert-dir '$(DFE_PROXY_CERT_DIR)' --project '$(PROXY_PROJECT)' --subnet '$(strip $(DFE_NETWORK_SUBNET))' --tls $(if $(filter true,$(strip $(DFE_PROXY_TLS))),true,false) || echo "scripts/proxy_tls.py precheck failed before it could check the console TLS setup, so the start is refused rather than assumed safe. Its error is printed above")
    ifneq ($(strip $(PROXY_TLS_PROBLEM)),)
        $(error $(PROXY_TLS_PROBLEM))
    endif
endif

# The host goes into a quoted shell argument, so one holding a character no host holds is refused before the shell sees it
.PHONY: certs
certs: ## Mint a console TLS certificate for DFE_EXTERNAL_ORIGIN's host, localhost and 127.0.0.1 into DFE_PROXY_CERT_DIR, with a single-use CA to trust once. Never replaces a file already there
	@$(if $(call origin_bad,$(call origin_host,DFE_EXTERNAL_ORIGIN)),$(error DFE_EXTERNAL_ORIGIN='$(call origin_value,DFE_EXTERNAL_ORIGIN)' carries characters a host cannot hold: `$(call origin_bad,$(call origin_host,DFE_EXTERNAL_ORIGIN))`. Set DFE_EXTERNAL_ORIGIN=$(call origin_fix,DFE_EXTERNAL_ORIGIN)))
	@$(CERT_DIR_REFUSAL)
	@python3 scripts/proxy_tls.py mint --cert-dir '$(DFE_PROXY_CERT_DIR)' --host '$(or $(call origin_host,DFE_EXTERNAL_ORIGIN),localhost)'

# What every plain `docker compose` call this make run spawns reads. The targets that pass -f themselves ignore it
ifneq ($(strip $(STORAGE_CHAIN))$(strip $(UI_CHAIN))$(strip $(LIVE_UI_CHAIN))$(strip $(LIVE_ENGINE_CHAIN)),)
    export COMPOSE_FILE := docker-compose.yml$(STORAGE_CHAIN)$(UI_CHAIN)$(LIVE_UI_CHAIN)$(LIVE_ENGINE_CHAIN)
endif

# The gated infra UIs go to the resolver, so the engine's admin links name only
# what the host publishes. The per-source apps built locally go too, because the overlay never reaches an instance's `extends`: what LOCAL names, else every one the profile runs on `make dev`, else what the last dev build recorded on any goal but `make ci`.
ifneq ($(strip $(LOCAL)),)
    RESOLVE_LOCAL_ARGS = $(foreach app,$(LOCAL),--local $(app))
else ifneq ($(filter dev dev-build,$(MAKECMDGOALS)),)
    RESOLVE_LOCAL_ARGS = --local-per-source
else ifeq ($(filter ci,$(MAKECMDGOALS)),)
    RESOLVE_LOCAL_ARGS = --local-overlay $(LOCAL_OVERLAY)
endif
# Goals that start or feed compose, which need its CPU limits
USAGE_GOALS := dev ci up infra apply apply-services print-compose-env
.tmp/profile.mk: FORCE
	@python3 scripts/resolve_profile.py $(if $(KAFBAT_GATED),--unpublished kafbat) $(RESOLVE_LOCAL_ARGS) $(if $(filter $(USAGE_GOALS),$(MAKECMDGOALS)),--usage)

.PHONY: FORCE
FORCE:

.env:
	@python3 scripts/init.py

# ---------------------------------------------------------------------------
# Initialisation
# ---------------------------------------------------------------------------

.PHONY: init
init: ## Create .env and per-service env/<service>.env files from templates, and write access-summary.md
	@python3 scripts/init.py
	@python3 scripts/creds.py --write

# Start targets need every env/<service>.env, so this creates any a release
# added. Compose marks them optional so `make down` never needs them.
.PHONY: env-files
env-files: .env ## Assert every env/<service>.env exists, creating any the templates have gained
	@python3 scripts/env_files.py

# The hand-over of the minted logins: docs/developing.md, "Logging in the first time".
.PHONY: creds
creds: ## Print the access summary. The admin password prints on a TTY only -- a pipe, a file, a CI log or DFE_CREDS_SHOW=0 gets the env/engine.env key instead
	@python3 scripts/creds.py

# `make dev` writes the known default password and DFE_ENGINE_ENV=dev, and
# AUTH=real a minted one: docs/developing.md, "Logging in the first time".
AUTH ?=
ifeq ($(strip $(AUTH)),real)
    DEV_POSTURE_ARG := --real
else
    DEV_POSTURE_ARG :=
endif

.PHONY: dev-posture
dev-posture: env-files ## Put .env and env/engine.env into the dev posture (DFE_ENGINE_ENV=dev, known admin password until the stack replaces it); AUTH=real mints one and writes a non-dev posture instead
	@python3 scripts/dev_posture.py $(DEV_POSTURE_ARG)

.PHONY: e2e-posture
e2e-posture: env-files ## Put .env and env/engine.env into the dfe-ui Playwright suite's posture (DFE_ENGINE_ENV=test, the engine's e2e routes on), keeping both originals for e2e-posture-off
	@python3 scripts/e2e_posture.py on

.PHONY: e2e-posture-off
e2e-posture-off: ## Put back the .env and env/engine.env from before e2e-posture
	@python3 scripts/e2e_posture.py off

.PHONY: e2e-posture-check
e2e-posture-check: ## Exit 1 naming what is missing unless the env files are in the e2e posture, which the Playwright run checks first
	@python3 scripts/e2e_posture.py check

# Pinned, latest and the GitHub-release repin: docs/deploying.md, "Staying
# current". An explicit VERSION= on the command line wins over the dial's pin.
VERSION ?= $(DFE_STACK_VERSION)

.PHONY: stack
stack: .env ## Pin image versions into .env from the DFE stack SSoT (VERSION=X.Y.Z[-rc.N], or latest|rc for the newest published stack)
	@python3 scripts/stack.py $(VERSION)

# The deployment dial: docs/deploying.md, "The deployment dial".
.PHONY: dial
dial: .env ## Render deployment.yaml (the deployment dial) into .env and env/engine.env -- docker-vm slice
	@python3 scripts/render_dial.py

# Pinned against track-latest: docs/deploying.md, "Staying current". Reads local
# files only, so it is safe on a fresh checkout.
.PHONY: modes
modes: ## Show the deploy modes -- pinned vs track-latest -- and which one this checkout uses
	@python3 scripts/show_modes.py

# ---------------------------------------------------------------------------
# Dev (builds local images from source)
# ---------------------------------------------------------------------------

# The bind directories must exist before the local volume driver mounts them.
.PHONY: storage-dirs
storage-dirs:
ifneq ($(strip $(DFE_DATA_ROOT)),)
	@mkdir -p $(addprefix $(DFE_DATA_ROOT)/,clickhouse kafka-apache kafka-redpanda archiver dlq-spool fetcher-cursors transform-elastic-geoip engine-config engine-schemas hyperdx-documentdb)
endif

# `down` deletes the demo pack's sources, so `dev` and `ci` run again as a second make with STACK_DOWN set, which resolves the services that are left. COMPOSE_FILE is dropped because it can name a file `down` deleted.
STACK_IS_DOWN := $(filter command line,$(origin STACK_DOWN))
# `dev` and `dev-build` clone the public component repos over https with no token.
.PHONY: dev
dev: env-files $(if $(STACK_IS_DOWN),,dev-posture down) storage-dirs ## Build local DFE images from source and start the dev stack (LOCAL="svc ..." builds only those; AUTH=real for a minted login; LIVE_UI=1 runs the console as `next dev` from DFE_SRC_ROOT/dfe-ui and LIVE_ENGINE=1 the engine over DFE_SRC_ROOT/dfe-engine's source), then print the access summary. Clones the public component repos
ifeq ($(STACK_IS_DOWN),)
	@env -u COMPOSE_FILE $(MAKE) --no-print-directory dev STACK_DOWN=true
else
	python3 scripts/port_check.py -- $(DEV_FLAGS) $(PROFILE_FLAGS)
	docker compose $(DEV_PULL_FLAGS) $(PROFILE_FLAGS) pull
	$(if $(strip $(DEV_BUILD)),python3 scripts/build_dev_images.py $(DEV_OVERLAY_ARG) $(DEV_BUILD))
	docker compose $(DEV_FLAGS) $(PROFILE_FLAGS) up -d $(ACTIVE_SERVICES)
	@$(MAKE) --no-print-directory post || { echo "post: SELF TEST FAILED -- the stack is up, but it did not prove it moves data. Run 'make post' for detail."; exit 1; }
	@$(MAKE) --no-print-directory creds
endif

.PHONY: dev-build
dev-build: ## Build local DFE images from source (no start; honours LOCAL). Clones the public component repos
	docker compose $(DEV_PULL_FLAGS) $(PROFILE_FLAGS) pull
	$(if $(strip $(DEV_BUILD)),python3 scripts/build_dev_images.py $(DEV_OVERLAY_ARG) $(DEV_BUILD))

# ---------------------------------------------------------------------------
# CI / registry images
# ---------------------------------------------------------------------------

# A registry stack runs no local image, so the record of the last dev build goes, or `make apply` would put an instance back on it.
# Pull before down, so a failed pull leaves the running stack up.
# A hand run takes the stack lock, so no update tick or proof runs over it. A holder's own run already has it, and an updater from an older release says so with DFE_UPDATE_RUNNING alone.
.PHONY: ci
ci: env-files storage-dirs  ## Pull and start infra and registry DFE images. Prints no credentials -- run `make creds` for those
ifeq ($(strip $(STACK_IS_DOWN)$(DFE_STACK_LOCK_HELD)$(DFE_UPDATE_RUNNING)),)
	@python3 scripts/_stack_lock.py $(MAKE) --no-print-directory ci
else ifeq ($(STACK_IS_DOWN),)
	@rm -f $(LOCAL_OVERLAY)
	docker compose -f docker-compose.yml $(STORAGE_FLAGS) $(UI_FLAGS) $(PROFILE_FLAGS) pull
	docker compose -f docker-compose.yml $(STORAGE_FLAGS) $(UI_FLAGS) $(PROFILE_FLAGS) pull $(ACTIVE_SERVICES)
	@$(MAKE) --no-print-directory down
	@env -u COMPOSE_FILE $(MAKE) --no-print-directory ci STACK_DOWN=true
else
	python3 scripts/port_check.py -- -f docker-compose.yml $(STORAGE_FLAGS) $(UI_FLAGS) $(PROFILE_FLAGS)
	docker compose -f docker-compose.yml $(STORAGE_FLAGS) $(UI_FLAGS) $(PROFILE_FLAGS) up -d $(ACTIVE_SERVICES)
	@$(MAKE) --no-print-directory post || { echo "post: SELF TEST FAILED -- the stack is up, but it did not prove it moves data. Run 'make post' for detail."; exit 1; }
	@env DFE_POST_SERVICES='$(strip $(SERVICES))' python3 scripts/stack.py --settled
endif

# `make up` is a clone's one command: scripts/quickstart.py makes .env, picks the profile and pins the newest published stack, then the sub-make starts it. A sub-make because .tmp/profile.mk is resolved when make parses, before any recipe could write the profile into .env. PROFILE= and VERSION= count only from the make line, so a PROFILE in the shell's environment never moves the stack
DEFAULT_PROFILE := single
QUICKSTART_ARGS = --default-profile '$(DEFAULT_PROFILE)' --profile '$(if $(filter command line,$(origin PROFILE)),$(PROFILE))' --version '$(if $(filter command line,$(origin VERSION)),$(VERSION))'

# The operator-facing name for the registry start and the one the engine prints when it tells someone how to apply a rotated password. It is `ci` with the quickstart before it and the hand-over after it
.PHONY: up
up: ## Start the stack from the pinned registry images (PROFILE=slim and VERSION=X.Y.Z override the defaults), then print the access summary (password on a TTY only) and write access-summary.md
	@python3 scripts/quickstart.py prepare up $(QUICKSTART_ARGS)
	@$(MAKE) --no-print-directory ci
	@python3 scripts/creds.py --write

# The command dfe-engine's restart and recreate hints name: docs/per-source-apps.md.
# DEV=1 recreates from the local images.
ifneq ($(strip $(DEV)),)
    APPLY_FLAGS = $(DEV_FLAGS)
else
    APPLY_FLAGS = -f docker-compose.yml $(STORAGE_FLAGS) $(UI_FLAGS)
endif

# The apps with a config-check-<app> in compose/one-shots.yml, which a --no-deps recreate would skip
CONFIG_CHECKED_APPS := dfe-archiver dfe-loader dfe-receiver

.PHONY: apply
apply: env-files storage-dirs ## Create or recreate the named services after a config write, removing the containers of deleted sources (SERVICES="svc ..."; DEV=1 for a `make dev` stack), the command dfe-engine's hints name. With no SERVICES it only removes, for after a source is deleted
	@$(MAKE) --no-print-directory apply-services

# A second make, because it reads the .tmp/profile.mk this one just re-resolved and so checks SERVICES against the instances the engine has declared. A source the engine deleted has left that fragment, so its container is removed first
.PHONY: apply-services
apply-services:
	@python3 scripts/instances.py --prune -- $(APPLY_FLAGS) $(PROFILE_FLAGS)
# The engine names no command after a delete, and an empty SERVICES would recreate the whole stack.
ifneq ($(strip $(SERVICES)),)
	@for check in $(addprefix config-check-,$(filter $(CONFIG_CHECKED_APPS),$(ACTIVE_SERVICES))); do docker compose $(APPLY_FLAGS) $(PROFILE_FLAGS) run --rm --no-deps "$$check" || exit 1; done
	docker compose $(APPLY_FLAGS) $(PROFILE_FLAGS) up -d --force-recreate --no-deps $(ACTIVE_SERVICES)
endif
# An added or removed instance moves the CPU limits the collector reports and compose recreates it only when they did
ifeq ($(strip $(DFE_OTEL_RESOLVED)),true)
	docker compose $(APPLY_FLAGS) $(PROFILE_FLAGS) up -d --no-deps otel-collector
endif

.PHONY: ci-pull
ci-pull: ## Pull infra and registry DFE images
	docker compose -f docker-compose.yml $(PROFILE_FLAGS) pull
	docker compose -f docker-compose.yml $(PROFILE_FLAGS) pull $(ACTIVE_SERVICES)

# ---------------------------------------------------------------------------
# Infrastructure only (Kafka + ClickHouse)
# ---------------------------------------------------------------------------

# .env first: ClickHouse keeps the password its volume was created with.
.PHONY: infra
infra: .env storage-dirs ## Start infrastructure services
	docker compose $(PROFILE_FLAGS) pull
	docker compose $(PROFILE_FLAGS) up -d

# ---------------------------------------------------------------------------
# Validation: the static checks CI runs, docs/checks.md.
# ---------------------------------------------------------------------------

.PHONY: check
check: check-compose check-hardfail check-dockerfile check-docs check-proxy check-python check-tests check-locks ## Run every static check CI runs

.PHONY: limits
limits: ## Show the resource limits and totals, computed from the resolved config
	@python3 scripts/show_limits.py

# Pinned so a local run lints with the ruff CI runs. CI installs the pin and sets RUFF=ruff.
RUFF_VERSION := 0.15.22
RUFF ?= uvx ruff@$(RUFF_VERSION)

.PHONY: print-ruff-version
print-ruff-version:
	@echo $(RUFF_VERSION)

.PHONY: check-python
check-python: ## Lint the helper scripts (config in ruff.toml)
	$(RUFF) check scripts/ ops/ resources/demo/ resources/demo-*/
	$(RUFF) format --check scripts/ ops/ resources/demo/ resources/demo-*/

# Pinned like RUFF, and CI sets PYTEST=pytest.
PYTEST_VERSION := 9.2.0
# The seed tests parse resources/seed with the PyYAML scripts/seed.py pins. scripts/tests/test_script_locks.py holds the two pins equal
PYYAML_VERSION := 6.0.4
# The demo tests run scripts/demo.py's deploy repo scripts over a real repo
DULWICH_VERSION := 1.2.22
PYTEST ?= uvx --python 3.15 --with pyyaml==$(PYYAML_VERSION) --with dulwich==$(DULWICH_VERSION) pytest@$(PYTEST_VERSION)

.PHONY: print-pytest-version
print-pytest-version:
	@echo $(PYTEST_VERSION)

.PHONY: print-pyyaml-version
print-pyyaml-version:
	@echo $(PYYAML_VERSION)

.PHONY: print-dulwich-version
print-dulwich-version:
	@echo $(DULWICH_VERSION)

.PHONY: check-tests
check-tests: ## Run the helper-script unit tests (scripts/tests)
	$(PYTEST) -q scripts/tests

# Each inline-metadata script runs with `uv run --locked`, and Renovate's pep723 manager rewrites a pin but never its lock, so this fails a pin and lock that disagree.
# Pinned and installed in CI the way RUFF is (LOCK_UV=uv).
UV_VERSION := 0.13.6
LOCK_UV ?= uvx uv@$(UV_VERSION)

.PHONY: print-uv-version
print-uv-version:
	@echo $(UV_VERSION)

.PHONY: check-locks
check-locks: ## Assert each inline-metadata script's lock matches its pins (relock with `uv lock --script <script>`)
	$(LOCK_UV) lock --check --script scripts/seed.py
	$(LOCK_UV) lock --check --script scripts/test_e2e.py
	$(LOCK_UV) lock --check --script scripts/test_flows.py

# The resolved chain, for check-compose to compare the `make dev` file list against. Not a bootstrap goal: the chain depends on DFE_AUTH_RESOLVED.
.PHONY: print-compose-file
print-compose-file:
	@echo "COMPOSE_FILE=$(COMPOSE_FILE)"

# The .env lines installer.py writes for a plain compose up
empty :=
space := $(empty) $(empty)
comma := ,
# The live UI chain is a `make dev` matter and stays out
.PHONY: print-compose-env
print-compose-env:
	$(info COMPOSE_FILE=docker-compose.yml$(STORAGE_CHAIN)$(UI_CHAIN))
	$(info COMPOSE_PROFILES=$(subst $(space),$(comma),$(strip $(filter-out --profile,$(PROFILE_FLAGS)))))
	$(info DFE_DEV_GID=$(DFE_DEV_GID))
	$(info DFE_DEV_UID=$(DFE_DEV_UID))
	$(info DFE_UI_BIND_HOST=$(DFE_UI_BIND_HOST))
	$(if $(filter true,$(strip $(DFE_PROXY_TLS))),$(foreach key,DFE_NETWORK_IP_RANGE DFE_NETWORK_SUBNET DFE_PROXY_CERT_DIR DFE_PROXY_IP,$(info $(key)=$($(key)))))
	@:

# The profile `make up` and the image start when none is chosen
.PHONY: print-default-profile
print-default-profile:
	@echo $(DEFAULT_PROFILE)

# The daemon updater reads the stream container's name from here
.PHONY: print-demo-container
print-demo-container:
	@echo $(DEMO_CONTAINER)

# The replay script, protocol and rate both demos stream with
.PHONY: print-demo-stream
print-demo-stream:
	@echo $(DEMO_GENERATOR) $(DEMO_PROTOCOL) $(DEMO_RATE)

# Release compose files, for VERSION's stack or the pinned one
PUBLISH_DIR ?= .tmp/publish
# The dfe-docker image the demo's helpers run
PUBLISH_IMAGE ?= ghcr.io/hyperi-io/dfe-docker
.PHONY: publish-compose
publish-compose: ## Write the stack and demo compose files a release publishes into PUBLISH_DIR and check them (VERSION=X.Y.Z, PUBLISH_IMAGE=<dfe-docker image>)
	@python3 scripts/publish_compose.py --out-dir '$(PUBLISH_DIR)' --image '$(PUBLISH_IMAGE)' --stack '$(if $(filter command line,$(origin VERSION)),$(VERSION))'

.PHONY: check-compose
check-compose: ## Resolve compose on the registry, dev, LIVE_UI, LIVE_ENGINE and LOCAL paths, both Kafka backends
	@python3 scripts/check_compose.py

.PHONY: check-hardfail
check-hardfail: ## Assert an unpinned stack refuses to start instead of pulling `latest`
	@python3 scripts/check_hardfail.py

.PHONY: check-docs
check-docs: ## Assert every relative link in the docs set still resolves
	@python3 scripts/check_docs.py

# Gates on error severity, as hyperi-ci's hadolint step does, so warnings print
# without failing. The version tracks tools.hadolint in hyperi-ci's config/versions.yaml.
HADOLINT_IMAGE := hadolint/hadolint:v2.17.0@sha256:fcfb13bca1f605f3eb57d6afe57feb3451d1d4cbdfee1d3bdeeb3e7275b0f569

.PHONY: check-dockerfile
check-dockerfile: ## Lint the dev builder and dfe-docker image Dockerfiles (hadolint gates on error severity)
	docker run --rm -i $(HADOLINT_IMAGE) hadolint --failure-threshold error - < docker/dfe-rust-builder.Dockerfile
	docker run --rm -i $(HADOLINT_IMAGE) hadolint --failure-threshold error - < docker/dfe-docker.Dockerfile

# Validates both proxy configs on the Envoy the stack runs, with a throwaway
# P-384 pair for the TLS variants: docs/checks.md.
ENVOY_REPO := envoyproxy/envoy
# Run in the recipe, since $(shell) drops the exit status and a failed lookup would validate on an empty tag
PROXY_VERSION_COMMAND = $(if $(strip $(DFE_PROXY_VERSION)),echo '$(strip $(DFE_PROXY_VERSION))',python3 scripts/stack.py --print DFE_PROXY_VERSION $(VERSION))
PROXY_CHECK_DIR := .tmp/check-proxy
PROXY_CONFIGS := envoy hyperdx envoy.tls hyperdx.tls

.PHONY: check-proxy
check-proxy: ## Validate the Envoy proxy configs, plain and TLS, on the Envoy the stack runs
	@rm -rf $(PROXY_CHECK_DIR) && mkdir -p $(PROXY_CHECK_DIR)
	@openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-384 -nodes -days 1 -subj /CN=check-proxy -keyout $(PROXY_CHECK_DIR)/console.key -out $(PROXY_CHECK_DIR)/console.crt 2>/dev/null
	@version=$$($(PROXY_VERSION_COMMAND)) || { rm -rf $(PROXY_CHECK_DIR); exit 1; }; \
	echo "Envoy $(ENVOY_REPO):$$version"; \
	status=0; for config in $(PROXY_CONFIGS); do \
		if out=$$(docker run --rm --user $(DFE_DEV_UID):$(DFE_DEV_GID) -v "$(CURDIR)/config/proxy/$$config.yaml:/etc/envoy/envoy.yaml:ro" -v "$(CURDIR)/$(PROXY_CHECK_DIR):/etc/envoy/certs:ro" "$(ENVOY_REPO):$$version" envoy --mode validate -c /etc/envoy/envoy.yaml --log-level error 2>&1); then \
			echo "OK   config/proxy/$$config.yaml"; \
		else \
			status=1; echo "FAIL config/proxy/$$config.yaml"; echo "$$out"; \
		fi; \
	done; rm -rf $(PROXY_CHECK_DIR); exit $$status

# ---------------------------------------------------------------------------
# Testing
# ---------------------------------------------------------------------------

# The suite starts each test's stack from its own -f list. Under console TLS that stack needs the TLS fragment and the network it pins, so the suite takes every fragment `make ci` chains, the exposure opt-outs and container logs included. With TLS off it keeps its own list. DFE_E2E_COMPOSE_FILES follows either way, and the suite skips the empty entries the colons leave.
E2E_COMPOSE_FILES = $(if $(filter true,$(strip $(DFE_PROXY_TLS))),$(UI_CHAIN)):$(strip $(DFE_E2E_COMPOSE_FILES))

# The scripts that import packages beyond the standard library declare them inline (PEP 723) and lock them beside the script, so uv installs exactly the hashed set and a host needs only uv.
UV ?= uv

.PHONY: test-e2e
test-e2e: ## End-to-end test executor (pass test names via E2E_TESTS)
	@DFE_E2E_COMPOSE_FILES='$(E2E_COMPOSE_FILES)' $(UV) run --locked --script ./scripts/test_e2e.py $(E2E_TESTS)

# Opt-in, never part of test-e2e: each test stops a backing service or a DFE app
# under load.
.PHONY: test-resilience
test-resilience: ## Outage tests: stop a service under load and prove the rest survives (pass test names via E2E_TESTS)
	@DFE_E2E_COMPOSE_FILES='$(E2E_COMPOSE_FILES)' $(UV) run --locked --script ./scripts/test_e2e.py --outages $(E2E_TESTS)

.PHONY: test-flows
test-flows: ## Flow shapes against a running stack (needs DFE_ENGINE_REPO; FLOW_ARGS passes flags)
	@$(UV) run --locked --script ./scripts/test_flows.py $(FLOW_ARGS)

# The post-deploy source test, on dfe-infra's runner: docs/checks.md.
.PHONY: test-source
test-source: ## Post-deploy source test against a running stack (needs DFE_INFRA_DIR + DFE_ENGINE_REPO; SOURCE_ARGS passes flags)
	@python3 ./scripts/test_source.py $(SOURCE_ARGS)

# The gNMI acceptance test: docs/gnmi.md.
.PHONY: test-gnmi
test-gnmi: ## gNMI telemetry reaches the otel tables, from a device emulator on a running stack (GNMI_ARGS passes flags)
	@python3 ./scripts/test_gnmi.py $(GNMI_ARGS)

# For a host that keeps a stack running and updates itself on a timer: it ends
# with the standing stack back up and deletes everything it created.
.PHONY: proof
proof: ## Unattended acceptance: test-e2e, restore the stack (make ci), then test-source from fresh checkouts; cleans up after itself
	@python3 ./scripts/proof.py

# ---------------------------------------------------------------------------
# Power-on self test: docs/self-test.md
# ---------------------------------------------------------------------------

.PHONY: post
post: ## Prove the RUNNING stack moves data end to end (DFE_POST_ENABLED=false to skip)
	@env DFE_POST_SERVICES='$(strip $(SERVICES))' python3 ./scripts/post.py

# ---------------------------------------------------------------------------
# Seed: docs/seeding.md
# ---------------------------------------------------------------------------

.PHONY: orgs
orgs: ## Create the resources/seed orgs the running engine lacks
	@$(UV) run --locked --script ./scripts/seed.py orgs

.PHONY: accounts
accounts: ## Create the resources/seed orgs and accounts the running engine lacks, recording each new account's minted password in env/engine.env for `make creds`
	@$(UV) run --locked --script ./scripts/seed.py accounts

.PHONY: sources
sources: ## Create the resources/seed sources the running engine lacks, deploying each
	@$(UV) run --locked --script ./scripts/seed.py sources

.PHONY: rules
rules: ## Create the resources/seed rules the running engine lacks
	@$(UV) run --locked --script ./scripts/seed.py rules

.PHONY: hunts
hunts: ## Create the resources/seed orgs, rules and hunts the running engine lacks
	@$(UV) run --locked --script ./scripts/seed.py hunts

.PHONY: events
events: ## Send the fake resources/seed events through the receiver, after `make sources`, for the seeded hunt to find
	@$(UV) run --locked --script ./scripts/seed.py events

# ---------------------------------------------------------------------------
# Demo: docs/evaluating.md, "Raw syslog, parsed per device"
# ---------------------------------------------------------------------------

# The replay script inside the dfe-transform-elastic checkout, fetched at the tag DFE_TRANSFORM_ELASTIC_VERSION pins or, with DEV=1, read from DFE_SRC_ROOT/dfe-transform-elastic
DEMO_GENERATOR ?= scripts/replay_syslog.py
DEMO_PROTOCOL ?= tcp
DEMO_RATE ?= 20
# The stream's container, one per compose project, so a second `make demo` replaces it and `make down` finds it
DEMO_CONTAINER := $(PROXY_PROJECT)-demo-syslog-stream
# Keeps the archive to its retention and size cap while the demo runs, one per compose project
DEMO_PRUNER := $(PROXY_PROJECT)-demo-archive-prune
# The generator is standard-library Python and dfe-transform-elastic's image has none, so it runs here, pinned like the hadolint image above
DEMO_PYTHON_IMAGE := python:3.15-slim-trixie@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

# On a clone with no stack this is the whole path: make up, then the stream. A running stack is left as it is and a profile with no dfe-transform-elastic is refused before anything starts. The stream runs under a bare python3: demo.py reads its Sources through the engine's PyYAML and drives docker, make and git
.PHONY: demo
demo: ## Start the stack when it is not running, then stream live firewall syslog through it, detected per line by dfe-transform-elastic into one table per vendor beside two fetchers pulling into their own, until `make demo-stop` or a receiver restart (Sources in resources/demo/sources, PROFILE=, VERSION=, DEMO_RATE, DEMO_PROTOCOL=tcp|udp, DEV=1 for a `make dev` stack)
	@python3 scripts/quickstart.py prepare demo $(QUICKSTART_ARGS) $(if $(strip $(DEV)),--dev)
	@python3 scripts/quickstart.py running || { $(MAKE) --no-print-directory ci && python3 scripts/creds.py --write; }
	@$(MAKE) --no-print-directory demo-run

# Under the stack lock, so no update tick or proof takes the stack down while the pack goes in
.PHONY: demo-run
demo-run: env-files
ifeq ($(DFE_STACK_LOCK_HELD),)
	@python3 scripts/_stack_lock.py $(MAKE) --no-print-directory demo-run
else
	@python3 ./scripts/demo.py --container '$(DEMO_CONTAINER)' --generator '$(DEMO_GENERATOR)' --image '$(DEMO_PYTHON_IMAGE)' --protocol '$(DEMO_PROTOCOL)' --pruner '$(DEMO_PRUNER)' --rate '$(DEMO_RATE)' $(if $(strip $(DEV)),--dev)
endif

DEMO_REMOVE = python3 ./scripts/demo.py --remove --container '$(DEMO_CONTAINER)' --pruner '$(DEMO_PRUNER)' --image '$(DEMO_PYTHON_IMAGE)' $(if $(strip $(DEV)),--dev)

.PHONY: demo-stop
demo-stop: ## Remove the `make demo` pack: the stream, the archive pruner, its hunts and rules, the sources it created, the console dashboards and searches, and the archived files (the tables, the setup org, the ops and demo-analyst accounts stay)
	@$(DEMO_REMOVE)

# The stack comes down whatever the demo leaves behind, so `down` and `clean` drop the exit code `demo-stop` passes on
.PHONY: demo-clear
demo-clear:
	@$(DEMO_REMOVE) || echo 'demo-stop: part of the demo pack was not removed, see above. `make down` and `make clean` go on regardless'

# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

# `docker compose ps` lists a deleted source's container like any other, so the check names it as left behind.
.PHONY: ps
ps: ## Show running containers, and warn about a deleted source's container still running (`make apply` removes it)
	docker compose ps
	@python3 scripts/instances.py --stale -- $(APPLY_FLAGS) $(PROFILE_FLAGS)

# A demo the daemon updater did not see fails that update, which would otherwise remove it. A failed listing may hide one
.PHONY: demo-hold
demo-hold:
	@if [ "$${DFE_UPDATE_RUNNING:-}" = 1 ]; then found="$$(docker ps --quiet --filter 'name=^$(DEMO_CONTAINER)$$')" || { echo 'demo-hold: containers cannot be listed, so a demo may be running and the stack stays up'; exit 1; }; if [ -n "$$found" ] && [ "$$found" != "$${DFE_UPDATE_DEMO_LEFT:-}" ]; then echo 'demo-hold: $(DEMO_CONTAINER) started during this update, so the stack stays up'; exit 1; fi; fi

# Tears down every profile and keeps volumes. `make clean` deletes data.
.PHONY: down
down: demo-hold demo-clear ## Stop and remove containers across all profiles and the `make demo` pack (keeps volumes)
	docker compose -f docker-compose.yml --profile "*" down --remove-orphans

# The volumes take the engine's sources and every table, so what env/ and .tmp/ record about them goes too.
.PHONY: clean
clean: demo-hold demo-clear ## Stop and remove all containers and volumes across every profile, the `make demo` pack and dfe-engine's per-source instance indexes
	docker compose -f docker-compose.yml --profile "*" down -v --remove-orphans
	rm -f env/*.instances .tmp/demo/installed.json .tmp/seed-refused-sources.json

# ---------------------------------------------------------------------------
# Help
# ---------------------------------------------------------------------------

.PHONY: help
help: ## Show this help
	@grep -hE '^[a-zA-Z0-9_-]+:.*?## .*$$' $(MAKEFILE_LIST) | \
    	awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'
	@printf '\nProfiles (PROFILE=<name>), working set and sum of container limits:\n'
	@printf '  \033[36m%-15s\033[0m %s\n' 'slim' 'gRPC, core data path. 2.1 GiB working set, 11 GiB of limits'
	@printf '  \033[36m%-15s\033[0m %s\n' 'single' 'Kafka, every per-source app. 2.5 GiB working set, 15.8 GiB of limits'
