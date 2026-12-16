"""Common pytest fixtures."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from carter_omp.config import Settings, reset_settings_cache
from carter_omp.dashboard import reset_index_cache, static_dir
from carter_omp.db import Database, close_database

# Minimum HTML the dashboard handler needs to render: `<title>` plus a script
# block carrying the `__CARTER_OMP_CONFIG__` sentinel. The real Vite-built bundle
# adds JS/CSS asset links; tests only care about the rendering contract.
_PLACEHOLDER_INDEX_HTML = (
    "<!doctype html>\n"
    '<html lang="en">\n'
    '  <head><meta charset="utf-8"><title>carter_omp</title></head>\n'
    "  <body>\n"
    '    <div id="app"></div>\n'
    '    <script id="carter_omp-config" type="application/json">__CARTER_OMP_CONFIG__</script>\n'
    "  </body>\n"
    "</html>\n"
)


@pytest.fixture(autouse=True, scope="session")
def _ensure_dashboard_bundle() -> None:
    """Guarantee a renderable dashboard bundle for the whole session.

    The real bundle is produced by `bun run web:build`; CI and fresh clones
    might not have run it yet. We only synthesise an `index.html` when one
    isn't already present, so a developer's locally-built bundle isn't
    clobbered by the test run.
    """
    directory = static_dir()
    index = directory / "index.html"
    if not index.exists():
        index.write_text(_PLACEHOLDER_INDEX_HTML, encoding="utf-8")
    reset_index_cache()


@pytest.fixture(autouse=True)
def _open_tmp_path_for_slot_traversal(tmp_path: Path) -> None:
    """Grant traverse (`+x`) on tmp_path's root-owned ancestors so slot
    subprocesses can reach the workspace.

    pytest's default ``tmp_path`` lives under ``/tmp/pytest-of-<user>/`` with
    mode ``0700``. On macOS dev that's irrelevant (no slot subprocess ever
    drops uid). On Linux+root the slot UID (e.g. 2001) is non-zero and
    every directory between ``/`` and the workspace needs at least the
    `o+x` bit or the slot's stat fails with EACCES. Adds `o+x` (NOT `o+r`)
    so directory contents stay private; only path-traversal is allowed.
    """
    import os
    import platform
    import stat

    if platform.system() != "Linux" or os.geteuid() != 0:
        return
    cursor = tmp_path.resolve()
    while cursor != cursor.parent:
        try:
            st = cursor.stat()
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(st.st_mode):
            break
        if not (st.st_mode & 0o001):
            try:
                cursor.chmod(st.st_mode | 0o001)
            except PermissionError:
                break
        cursor = cursor.parent


def _baseline_env(tmp_path: Path) -> dict[str, str]:
    return {
        # Orchestrator-mode: no PAT in this container; talk to github-proxy instead.
        "CARTER_OMP_GH_PROXY_URL": "http://github-proxy.invalid:8081",
        "CARTER_OMP_GH_PROXY_HMAC_KEY": "test-hmac-key-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "GITHUB_WEBHOOK_SECRET": "test-webhook-secret",
        "CARTER_OMP_BOT_LOGIN": "carter_omp-bot",
        "CARTER_OMP_GIT_AUTHOR_NAME": "carter_omp-bot",
        "CARTER_OMP_GIT_AUTHOR_EMAIL": "carter_omp-bot@example.invalid",
        "CARTER_OMP_REPO_ALLOWLIST": "octo/widget",
        "CARTER_OMP_TRIGGER_MODE": "legacy",
        "CARTER_OMP_AUTHORIZED_USER_IDS": "12345678",
        "CARTER_OMP_AUTHORIZED_LOGINS": "carterlasalle",
        "CARTER_OMP_REPO_IDS": "987654321",
        "CARTER_OMP_REPOS": "octo/widget",
        "CARTER_OMP_MODEL": "anthropic/claude-sonnet-4-5",
        "CARTER_OMP_THINKING": "high",
        "CARTER_OMP_WORKSPACE_ROOT": str(tmp_path / "workspaces"),
        "CARTER_OMP_SQLITE_PATH": str(tmp_path / "carter-omp.sqlite"),
        "CARTER_OMP_LOG_DIR": str(tmp_path / "logs"),
        # Production default is `/data/natives-cache` (provisioned by the
        # container entrypoint). Tests need a writable, isolated path; we also
        # default-disable the cache so its background GC loop doesn't add
        # noise to event-dispatcher timing assertions. Tests that want the
        # cache flip `CARTER_OMP_NATIVES_CACHE_ENABLED=true` explicitly.
        "CARTER_OMP_NATIVES_CACHE_ROOT": str(tmp_path / "natives-cache"),
        "CARTER_OMP_NATIVES_CACHE_ENABLED": "false",
        # Same reasoning for the issue-index reconciler: its first tick would
        # spin connect-retries against the .invalid proxy URL inside server
        # tests. Tests that want it construct IssueIndexSync directly.
        "CARTER_OMP_ISSUE_INDEX_SYNC_SECONDS": "0",
        # Same for the own-PR watcher: no GitHub calls in unit tests unless a
        # test enables it explicitly.
        "CARTER_OMP_PR_WATCH_INTERVAL_SECONDS": "0",
    }


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[dict[str, str]]:
    env = _baseline_env(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # Defensive: a stray `.env` or shell export must not flip us into PAT mode.
    # `monkeypatch.delenv` would let pydantic_settings fall back to the .env
    # file; setenv("") is what actually shadows the file value, and the
    # `_blank_token_disables` validator treats empty strings as unset.
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.delenv("CARTER_OMP_PROVIDER", raising=False)
    monkeypatch.setenv("CARTER_OMP_REPLAY_TOKEN", "")
    # Owner scope must not leak from a developer .env into tests (same
    # defense as GITHUB_TOKEN above): setenv("") shadows the file value.
    # setenv("") shadows any developer .env (delenv would fall back to it);
    # _blank_app_disables + str-optional App fields make "" safe here.
    for _key in (
        "CARTER_OMP_REPO_OWNERS",
        "CARTER_OMP_GITHUB_APP_ID",
        "CARTER_OMP_GITHUB_INSTALLATION_ID",
        "CARTER_OMP_GITHUB_PRIVATE_KEY_FILE",
        # Shadow harness runtime env: pydantic-settings falls back to real
        # process env for any key the fixture omits, so the runner's model
        # routing and telemetry leak into status-contract + worker assertions.
        "CARTER_OMP_FALLBACK_MODEL",
        "CARTER_OMP_RELEASE_MODEL",
        "SENTRY_ACCESS_TOKEN",
    ):
        monkeypatch.setenv(_key, "")
    # The harness exports its own runner model; force the fixture default
    # rather than inheriting whatever model invoked pytest.
    monkeypatch.setenv("CARTER_OMP_MODEL", _baseline_env(tmp_path)["CARTER_OMP_MODEL"])
    reset_settings_cache()
    yield env
    reset_settings_cache()
    close_database()


@pytest.fixture
def proxy_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[dict[str, str]]:
    """Baseline env for the github-proxy container: holds the PAT, no proxy vars."""
    baseline = _baseline_env(tmp_path)
    baseline.pop("CARTER_OMP_GH_PROXY_URL", None)
    baseline.pop("CARTER_OMP_GH_PROXY_HMAC_KEY", None)
    baseline["GITHUB_TOKEN"] = "ghp_test_token_value_xxxxxxxxxxxxxxxx"
    for key, value in baseline.items():
        monkeypatch.setenv(key, value)
    # Same defense-in-depth as `env`: setenv("") rather than delenv so
    # pydantic_settings doesn't fall back to the on-disk `.env` file.
    monkeypatch.setenv("CARTER_OMP_GH_PROXY_URL", "")
    monkeypatch.setenv("CARTER_OMP_GH_PROXY_HMAC_KEY", "")
    monkeypatch.delenv("CARTER_OMP_PROVIDER", raising=False)
    monkeypatch.setenv("CARTER_OMP_REPLAY_TOKEN", "")
    # Shadow every key a developer .env may set that _baseline_env omits,
    # else pydantic-settings falls back to the on-disk file (see `env`).
    # setenv("") shadows any developer .env (delenv would fall back to it);
    # _blank_app_disables + str-optional App fields make "" safe here.
    for _key in (
        "CARTER_OMP_REPO_OWNERS",
        "CARTER_OMP_GITHUB_APP_ID",
        "CARTER_OMP_GITHUB_INSTALLATION_ID",
        "CARTER_OMP_GITHUB_PRIVATE_KEY_FILE",
        # Same harness-env shadowing as `env` (model routing + telemetry).
        "CARTER_OMP_FALLBACK_MODEL",
        "CARTER_OMP_RELEASE_MODEL",
        "SENTRY_ACCESS_TOKEN",
    ):
        monkeypatch.setenv(_key, "")
    monkeypatch.setenv("CARTER_OMP_MODEL", baseline["CARTER_OMP_MODEL"])
    reset_settings_cache()
    yield baseline
    reset_settings_cache()
    close_database()


@pytest.fixture
def settings(env: dict[str, str]) -> Settings:
    # The dependency is load-bearing: `env` installs the baseline environment
    # before `Settings()` reads it. The value itself is not needed here.
    assert env, "baseline env fixture must install variables"
    cfg = Settings()  # type: ignore[call-arg]
    cfg.ensure_paths()
    return cfg


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    path = tmp_path / "test.sqlite"
    database = Database(path)
    yield database
    database.close()
