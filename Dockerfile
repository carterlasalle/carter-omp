# syntax=docker/dockerfile:1.7-labs
###############################################################################
# trace:exempt reason=deploy-packaging-no-runtime-behavior
# carter-omp — explicitly-invoked GitHub coding-agent orchestrator.
#
# Standalone image: no oh-my-pi monorepo checkout required. OMP arrives as a
# pinned prebuilt binary (verified by sha256); the compatible `omp-rpc`
# Python package is vendored under `vendor/omp-rpc`. The SolidJS dashboard
# is built in the `web-builder` stage (Yarn) and copied into the Python
# package before install.
#
# Build:
#     docker build -t carter-omp:dev .
#
# Run (recommended):
#     cp .env.example .env
#     docker compose up -d --build
###############################################################################

# Pinned OMP release. Bump deliberately; keep vendor/omp-rpc in sync (same
# release tag's sdk/python/omp-rpc tree).
# Checksums from the v19.7.0 SHA256SUMS.txt release asset.
ARG OMP_VERSION=19.7.0
ARG OMP_SHA256_X64=105989583211dddb13a9c56c0e671f380e33f15ab7f7e4a04250e7eaa441a216
ARG OMP_SHA256_ARM64=00f305e4c1f233ff96893ed0c2483a00caa2b73277da087e3d6284c4c9372435
# Rustup-init is baked so Rust repos (e.g. scc) have cargo/rustc/clippy/rustfmt
# from the first tool call. Slots have no root and a read-only HOME, so they
# cannot bootstrap a toolchain at run time.
ARG RUSTUP_VERSION=1.29.3
ARG RUSTUP_SHA256_X64=b1c8cb14e30889e7e2999e6b69e62d9e9b9ffc0f4df8180564d306d9680e6c55
ARG RUSTUP_SHA256_ARM64=9f608c142e0e38a78957d0661ba1dfaf0b6fb37184cfaa4b9a0aa57af6184282
ARG BUN_VERSION=1.3.12
# Node.js runtime, shipped next to Bun: `bun run <script>` delegates a
# node-shebang `.bin` entrypoint to the `node` on PATH, and silently substitutes
# Bun's own runtime when there is none (Bun's own documented default). Bump
# deliberately; keep the checksums in sync with the release's SHASUMS256.txt.
ARG NODE_VERSION=24.21.0
ARG NODE_SHA256_X64=6e1db87ef58b8819e5d5402eff1536491b18edd8eb7bee5ef7897876e88dc5ff
ARG NODE_SHA256_ARM64=724282c3b43aec998aa9527380465b45d229e021b58035f5f4f63095eabfe5d5
ARG PYTHON_VERSION=3.12
ARG YARN_VERSION=4.9.2

############################
# 1) web-builder — Yarn + Vite, builds the SolidJS dashboard bundle.
############################
FROM node:22-slim AS web-builder
ARG YARN_VERSION
WORKDIR /work
ENV COREPACK_ENABLE_PROJECT_SPEC=1
COPY web/package.json web/yarn.lock* ./web/
COPY web/tsconfig.json web/vite.config.ts ./web/
RUN corepack enable && yarn --cwd=web install --immutable
COPY web/ ./web/
RUN yarn --cwd=web build

############################
# 2) runtime — Python + uv + pinned OMP + carter-omp
############################
FROM python:${PYTHON_VERSION}-slim AS runtime

ARG OMP_VERSION
ARG OMP_SHA256_X64
ARG OMP_SHA256_ARM64
ARG RUSTUP_VERSION
ARG RUSTUP_SHA256_X64
ARG RUSTUP_SHA256_ARM64
ARG BUN_VERSION
ARG NODE_VERSION
ARG NODE_SHA256_X64
ARG NODE_SHA256_ARM64
ARG YARN_VERSION
ARG TARGETARCH

# curl + CA certs for the pinned binary downloads below (python-slim
# omits both). No `curl | sh`; every download is checksum-verified.
#
# The rest is the sandbox's working set. A run has no root and no package
# manager, so a repo's own gate can only pass if the tool is already here —
# each miss has cost a real run (Node for a Node-pinned repo, yarn for a
# yarn-pinned repo, Chromium's shared libraries). Prefer including a small,
# boring tool over having a run stall on it: `jq` for the JSON that repo
# scripts pipe around, `ripgrep` to search without a full walk, `procps`/
# `psmisc` because `ps`/`pgrep` are how a run checks what it started, `tree`/
# `file` for inspection, `make`/`g++`/`pkg-config` because `node-gyp` and
# native builds need a compiler, `openssl` for TLS debugging, `shellcheck`
# because repos lint their own scripts, and `git-lfs` so an LFS repo clones
# its assets instead of pointers.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
    ca-certificates curl unzip zip xz-utils git git-lfs tini sqlite3 \
    jq ripgrep less procps psmisc tree file make g++ pkg-config openssl shellcheck \
 && rm -rf /var/lib/apt/lists/*
# Chromium runtime libraries, so a *repo's own* browser suite can run
# (`npx playwright test`, `npm run test:e2e`). The sandbox has no root, so
# `playwright install-deps` can never fix this at run time: the browser
# downloads fine and then dies with `libglib-2.0.so.0: cannot open shared object
# file` (carter-omp#40). Debian trixie renamed several of these to `*t64`; the
# pre-trixie names do not resolve there. This adds no tool: OMP's own
# `browser`/`computer` built-ins stay forbidden (OMP_FORBIDDEN_BUILTINS), and
# the image ships no browser binary — a repo fetches the one its suite pins.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
    libglib2.0-0t64 libnss3 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64 \
    libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 \
    libxshmfence1 libgbm1 libpango-1.0-0 libcairo2 libasound2t64 fonts-liberation \
 && rm -rf /var/lib/apt/lists/*
# Pinned OMP prebuilt binary (no `curl | sh`; checksum-verified download).
# Release assets: omp-linux-x64 / omp-linux-arm64 (bare binaries, not zips).
RUN case "${TARGETARCH:-amd64}" in \
        arm64) OMP_ASSET=omp-linux-arm64; OMP_SHA256="${OMP_SHA256_ARM64}" ;; \
        *) OMP_ASSET=omp-linux-x64; OMP_SHA256="${OMP_SHA256_X64}" ;; \
    esac \
    && curl -fsSL -o /tmp/omp \
        "https://github.com/can1357/oh-my-pi/releases/download/v${OMP_VERSION}/${OMP_ASSET}" \
    && echo "${OMP_SHA256}  /tmp/omp" | sha256sum -c - \
    && mv /tmp/omp /usr/local/bin/omp \
    && chmod +x /usr/local/bin/omp \
    && omp --version

# Rust toolchain, checksum-verified rustup-init, minimal profile + clippy and
# rustfmt (scc runs both). RUSTUP_HOME stays in the image; runtime CARGO_HOME
# points at the group-writable /data cache so slots share the registry cache
# without root. CARGO_TARGET_DIR is set per workspace by the worker.
RUN case "${TARGETARCH:-amd64}" in \
        arm64) RUSTUP_ARCH=aarch64-unknown-linux-gnu; RUSTUP_SHA256="${RUSTUP_SHA256_ARM64}" ;; \
        *) RUSTUP_ARCH=x86_64-unknown-linux-gnu; RUSTUP_SHA256="${RUSTUP_SHA256_X64}" ;; \
    esac \
    && curl -fsSL -o /tmp/rustup-init \
        "https://static.rust-lang.org/rustup/archive/${RUSTUP_VERSION}/${RUSTUP_ARCH}/rustup-init" \
    && echo "${RUSTUP_SHA256}  /tmp/rustup-init" | sha256sum -c - \
    && chmod +x /tmp/rustup-init \
    && RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo \
        /tmp/rustup-init -y --no-modify-path --profile minimal --default-toolchain stable \
    && RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo \
        /usr/local/cargo/bin/rustup component add clippy rustfmt \
    && rm -f /tmp/rustup-init \
    && chmod -R a+rX /usr/local/rustup /usr/local/cargo \
    && RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo /usr/local/cargo/bin/cargo --version \
    && RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo /usr/local/cargo/bin/rustc --version \
    && RUSTUP_HOME=/usr/local/rustup CARGO_HOME=/usr/local/cargo /usr/local/cargo/bin/cargo clippy --version

# Bun is required only as the OMP runtime fallback (pinned npm package path);
# carter-omp's own JS development uses Yarn (see web/).
RUN case "${TARGETARCH:-amd64}" in \
        arm64) BUN_ASSET=bun-linux-aarch64 ;; \
        *) BUN_ASSET=bun-linux-x64 ;; \
    esac \
    && curl -fsSL "https://github.com/oven-sh/bun/releases/download/bun-v${BUN_VERSION}/${BUN_ASSET}.zip" \
        -o /tmp/bun.zip \
    && unzip -o /tmp/bun.zip -d /tmp/bun-extract \
    && mv "/tmp/bun-extract/${BUN_ASSET}/bun" /usr/local/bin/bun \
    && chmod +x /usr/local/bin/bun \
    && rm -rf /tmp/bun.zip /tmp/bun-extract \
    && bun --version

# Node.js — the interpreter the target repo's own tooling expects. `bun run
# <script>` delegates a node-shebang `.bin` entrypoint to the `node` on PATH and
# silently falls back to Bun's runtime when there is none, which aborts
# Node-internals tooling at load (jest: "Attempted to assign to readonly
# property", 0 tests) — so the pre-publish `bun check` / `bun run test` gate
# could not pass for a Node-pinned repo on any diff. Bun stays the
# installer/runner; this is the runtime its scripts ask for.
RUN case "${TARGETARCH:-amd64}" in \
        arm64) NODE_ARCH=arm64; NODE_SHA256="${NODE_SHA256_ARM64}" ;; \
        *) NODE_ARCH=x64; NODE_SHA256="${NODE_SHA256_X64}" ;; \
    esac \
    && curl -fsSL -o /tmp/node.tar.gz \
        "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${NODE_ARCH}.tar.gz" \
    && echo "${NODE_SHA256}  /tmp/node.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/node.tar.gz --strip-components=1 -C /usr/local \
    && rm -f /tmp/node.tar.gz \
    && node --version \
    && npm --version

# Package-manager shims for JS repos. `corepack` ships with Node but stays
# inert until enabled, so a yarn- or pnpm-pinned repo's own gate failed with
# `yarn: command not found` (exit 127) *before* the pre-publish check could run
# at all — which is why autolight#7's finished fix sat on a branch with no PR.
# Enabling it makes `yarn workspaces foreach` / `pnpm -r` behave in a repo that
# pins either, and corepack fetches the exact pinned version at run time. The
# activated 1.22.22 is only the default for a repo that pins nothing; the
# version this repo itself uses comes from its own `packageManager` field.
RUN corepack enable \
    && corepack prepare yarn@1.22.22 --activate \
    && yarn --version

# Pre-installed org-tool MCP servers. `npx -y <pkg>` would fetch at run time;
# a cold fetch blows past omp's MCP startup timeout and the run loses the
# server exactly when it needs it. Pinning here matches the image's pinned
# OMP/Node/Bun policy; bump alongside `org_tools.toml.example`.
RUN npm install --global --no-audit --no-fund @sentry/mcp-server@0.42.0 \
    && sentry-mcp --version
# Agent-visible shim in front of `corepack`. Enabling it writes into the
# root-owned Node bin dir, so a run executing as its slot uid gets EACCES and
# burns minutes working around it (autolight#7 did). The image already enabled
# corepack above; this makes exactly those subcommands no-ops for the agent.
# `worker._build_extra_env` puts this directory first on the agent's PATH, so the
# orchestrator and repo tooling never see the shim.
COPY scripts/agent-bin/ /opt/agent-bin/
RUN chmod 0755 /opt/agent-bin/corepack

# TraceLayer (`trace`) is deliberately NOT installed. Some repos wire their own
# agent hooks/instructions to it (`.pi/hooks.json` -> `.pi/trace-hook.sh`), and
# running a repo-provided gate inside this sandbox would bind our runs to that
# repo's tooling. Leaving the binary absent is worse than it sounds: the
# adapter's fallback is `uv run trace`, which hangs ~180s per call resolving
# dependencies, so runs stall for minutes between tool calls and then abort.
# A fast-failing shim makes any attempt cheap and explicit instead.
RUN printf '%s\n' \
      '#!/bin/sh' \
      'echo "trace: TraceLayer CLI is not available in this sandbox; TraceLayer gating is skipped. Note it in your summary and continue." >&2' \
      'exit 1' > /usr/local/bin/trace \
    && chmod 0755 /usr/local/bin/trace \
    && /usr/local/bin/trace; test $? -eq 1

WORKDIR /app

COPY pyproject.toml uv.lock* ./
COPY vendor/ ./vendor/
COPY src/ ./src/
COPY --from=web-builder /work/web/dist/ ./src/carter_omp/static/

RUN pip install --no-cache-dir uv \
    && uv sync --frozen --no-dev \
    && uv pip install --no-deps .
# uv sync created /app/.venv holding the deps + project, but the image's
# default `python` is system python. Point PATH at the venv so runtime
# `python -m carter_omp` and the `carter-omp` console script resolve there.
ENV VIRTUAL_ENV=/app/.venv
# Rust: toolchain/proxies baked above; shared registry cache in /data; the
# worker overrides CARGO_TARGET_DIR per workspace (cargo locks a target dir
# for the whole build, so a single shared target serializes all slots).
ENV RUSTUP_HOME=/usr/local/rustup
ENV CARGO_HOME=/data/cache/cargo
ENV PATH="/app/.venv/bin:/usr/local/cargo/bin:${PATH}"

# Host agent config is mounted read-only under /srv/agent-home-stage with
# host-controlled permissions (see compose.yaml). The entrypoint copies it
# into root-owned world-readable files under /srv/agent-home; the agent
# subprocess runs with HOME=/srv/agent-home.
RUN mkdir -p /srv/agent-home/.agent /srv/agent-home/.omp/agent \
    && mkdir -p /srv/agent-home-stage/.agent /srv/agent-home-stage/.omp/agent

COPY entrypoint.sh /usr/local/bin/carter-omp-entrypoint
RUN chmod +x /usr/local/bin/carter-omp-entrypoint

ARG OMP_SLOT_COUNT=32
ENV CARTER_OMP_BAKED_SLOT_COUNT=${OMP_SLOT_COUNT}
# Slot identities are baked into the image: /etc is immutable runtime config,
# /data is mutable runtime state. The entrypoint only validates them.
RUN set -eux; \
    groupadd --gid 2000 omp; \
    i=1; \
    while [ "$i" -le "$OMP_SLOT_COUNT" ]; do \
        slot_id=$((2000 + i)); \
        groupadd --gid "$slot_id" "omp-$i"; \
        useradd --uid "$slot_id" --gid "$slot_id" --groups omp \
            --no-create-home --no-user-group --shell /usr/sbin/nologin "omp-$i"; \
        i=$((i + 1)); \
    done; \
    useradd -u 10000 -m -U -s /usr/sbin/nologin carter-omp \
    && mkdir -p /data/workspaces /data/logs \
    && chown -R carter-omp:carter-omp /app /data

VOLUME ["/data"]
EXPOSE 8080
EXPOSE 8081

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/carter-omp-entrypoint"]
CMD ["python", "-m", "carter_omp", "serve"]
