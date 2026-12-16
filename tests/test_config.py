from __future__ import annotations

import pytest
from pydantic import ValidationError

from carter_omp.config import Settings, reset_settings_cache


def test_settings_load_from_env(env: dict[str, str]) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.bot_login == "carter_omp-bot"
    assert cfg.repo_allowlist == frozenset({"octo/widget"})
    assert cfg.allows("octo/widget")
    assert cfg.allows("Octo/Widget")
    assert not cfg.allows("other/widget")


def test_settings_missing_required(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    """Empty out every credential source: validator MUST trip the
    'no GitHub access configured' branch. The `env` fixture keeps the other
    required fields satisfied so we isolate the credential-validator path."""
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("CARTER_OMP_GH_PROXY_URL", "")
    monkeypatch.setenv("CARTER_OMP_GH_PROXY_HMAC_KEY", "")
    reset_settings_cache()
    with pytest.raises(ValidationError, match="no GitHub access configured"):
        Settings()  # type: ignore[call-arg]


def test_orchestrator_mode_loads_proxy_config(env: dict[str, str]) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.github_token is None
    assert cfg.github_proxy_url == "http://github-proxy.invalid:8081"
    assert cfg.github_proxy_hmac_key is not None
    assert cfg.github_proxy_hmac_key.get_secret_value().startswith("test-hmac-key")


def test_rejects_token_and_proxy_together(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    reset_settings_cache()
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_rejects_proxy_url_without_key(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_GH_PROXY_HMAC_KEY", "")
    reset_settings_cache()
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_proxy_mode_loads_pat(proxy_env: dict[str, str]) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.github_token is not None
    assert cfg.github_token.get_secret_value() == "ghp_test_token_value_xxxxxxxxxxxxxxxx"
    assert cfg.github_proxy_url is None
    assert cfg.github_proxy_hmac_key is None


def test_allowlist_csv_parsing(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_REPO_ALLOWLIST", "  alpha/one ,beta/two, ,gamma/three ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.repo_allowlist == frozenset({"alpha/one", "beta/two", "gamma/three"})


def test_blank_replay_token_treated_as_disabled(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_REPLAY_TOKEN", "")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.replay_token is None


def test_whitespace_replay_token_treated_as_disabled(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_REPLAY_TOKEN", "   ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.replay_token is None


def test_real_replay_token_preserved(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_REPLAY_TOKEN", "abc")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.replay_token is not None
    assert cfg.replay_token.get_secret_value() == "abc"


def test_blank_bot_login_rejected(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_BOT_LOGIN", "   ")
    reset_settings_cache()
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "raw_login",
    [
        "carter-omp",
        " @carter-omp ",
        " @CARTER-OMP ",
        "carter-omp[bot]",
        "@carter-omp[bot]",
        " @CARTER-OMP[BOT] ",
    ],
)
def test_bot_login_normalizes_mention_case_and_app_suffix(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], raw_login: str
) -> None:
    monkeypatch.setenv("CARTER_OMP_BOT_LOGIN", raw_login)
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.bot_login == "carter-omp"


def test_maintainer_logins_normalize_csv_entries(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_MAINTAINER_LOGINS", " can1357, @CARTER-OMP , @Alice[bot] ,, ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.maintainer_logins == frozenset({"can1357", "carter-omp", "alice"})


def test_pr_review_skip_bots_normalize_csv_entries(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_PR_REVIEW_SKIP_BOTS", " renovate-bot , @Renovate-Bot ,, ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.pr_review_skip_bots == frozenset({"renovate-bot"})


@pytest.mark.parametrize(
    ("raw_login", "expected"),
    [
        ("carter-omp", "carter-omp"),
        (" @carter-omp ", "carter-omp"),
        (" @CARTER-OMP ", "carter-omp"),
        ("carter-omp[bot]", "carter-omp"),
        ("@carter-omp[bot]", "carter-omp"),
        (" @CARTER-OMP[BOT] ", "carter-omp"),
    ],
)
def test_maintainer_logins_common_entry_forms(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], raw_login: str, expected: str
) -> None:
    monkeypatch.setenv("CARTER_OMP_MAINTAINER_LOGINS", raw_login)
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.maintainer_logins == frozenset({expected})


def test_model_pool_single(env: dict[str, str]) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.model_pool == (cfg.model,)
    assert cfg.pick_model() == cfg.model


def test_model_pool_csv_parses(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv(
        "CARTER_OMP_MODEL",
        " codex/gpt-5.4 , anthropic/claude-sonnet-4-6 ,, anthropic/claude-opus-4-7 ",
    )
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.model_pool == (
        "codex/gpt-5.4",
        "anthropic/claude-sonnet-4-6",
        "anthropic/claude-opus-4-7",
    )


def test_pick_model_covers_full_pool(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    """With a 3-item pool and 500 picks, each option appears at least once."""
    monkeypatch.setenv("CARTER_OMP_MODEL", "a,b,c")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    seen = {cfg.pick_model() for _ in range(500)}
    assert seen == {"a", "b", "c"}


def test_release_model_falls_back_to_general_pool(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_MODEL", "a")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.release_model_pool == ("a",)
    assert cfg.pick_release_model() == "a"


def test_release_model_pool_csv_parses(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_MODEL", "fallback")
    monkeypatch.setenv("CARTER_OMP_RELEASE_MODEL", " release-a, release-b ,, ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.release_model_pool == ("release-a", "release-b")


def test_max_concurrency_default_is_8(env: dict[str, str]) -> None:
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.max_concurrency == 8


def test_task_timeout_hard_grace_env_parses(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_TASK_TIMEOUT_HARD_GRACE_SECONDS", "12.5")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.task_timeout_hard_grace_seconds == 12.5


def test_max_event_history_env_overrides(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_MAX_EVENT_HISTORY", "500000")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.max_event_history == 500_000


def test_max_event_history_below_minimum_rejected(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_MAX_EVENT_HISTORY", "500")
    reset_settings_cache()
    with pytest.raises(ValidationError):
        Settings()  # type: ignore[call-arg]


def test_strict_mode_requires_authorized_user_ids(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    from carter_omp.config import reset_settings_cache

    monkeypatch.setenv("CARTER_OMP_TRIGGER_MODE", "strict")
    monkeypatch.setenv("CARTER_OMP_AUTHORIZED_USER_IDS", "")
    reset_settings_cache()
    with pytest.raises(ValidationError, match="AUTHORIZED_USER_IDS"):
        Settings()  # type: ignore[call-arg]


def test_strict_mode_requires_repo_ids(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    from carter_omp.config import reset_settings_cache

    monkeypatch.setenv("CARTER_OMP_TRIGGER_MODE", "strict")
    monkeypatch.setenv("CARTER_OMP_REPO_IDS", "")
    reset_settings_cache()
    with pytest.raises(ValidationError, match="REPO_IDS"):
        Settings()  # type: ignore[call-arg]


def test_strict_mode_rejects_ambient_triggers(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    from carter_omp.config import reset_settings_cache

    monkeypatch.setenv("CARTER_OMP_TRIGGER_MODE", "strict")
    monkeypatch.setenv("CARTER_OMP_AUTO_ISSUE_TRIAGE", "true")
    reset_settings_cache()
    with pytest.raises(ValidationError, match="ambient triggers"):
        Settings()  # type: ignore[call-arg]


def test_strict_mode_rejects_bot_in_allowlist(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    from carter_omp.config import reset_settings_cache

    monkeypatch.setenv("CARTER_OMP_TRIGGER_MODE", "strict")
    monkeypatch.setenv("CARTER_OMP_AUTHORIZED_LOGINS", "carter_omp-bot")
    reset_settings_cache()
    with pytest.raises(ValidationError, match="bot login"):
        Settings()  # type: ignore[call-arg]


def test_fallback_model_csv_parsing(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    monkeypatch.setenv("CARTER_OMP_FALLBACK_MODEL", " openrouter/deepseek/deepseek-v4.1-flash , opencode-zen/x,, ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.fallback_models == ("openrouter/deepseek/deepseek-v4.1-flash", "opencode-zen/x")
    monkeypatch.delenv("CARTER_OMP_FALLBACK_MODEL")
    reset_settings_cache()
    assert Settings().fallback_models == ()  # type: ignore[call-arg]


def test_installation_ids_csv_parsing(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    """One deployment serves several accounts/orgs: the env var is a list, and
    `github_installation_id` stays a single anchor for the startup probe."""
    monkeypatch.setenv("CARTER_OMP_GITHUB_INSTALLATION_ID", " 111 ,222, ,333 ")
    reset_settings_cache()
    cfg = Settings()  # type: ignore[call-arg]
    assert cfg.github_installation_ids == frozenset({111, 222, 333})
    assert cfg.github_installation_id == 111

    monkeypatch.setenv("CARTER_OMP_GITHUB_INSTALLATION_ID", "")
    reset_settings_cache()
    assert Settings().github_installation_ids == frozenset()  # type: ignore[call-arg]


def test_disabled_features_are_per_repo(env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """`repo:feature` switches apply only to the named repo, case-insensitively."""
    monkeypatch.setenv(
        "CARTER_OMP_DISABLED_FEATURES",
        "Phoenix-Fire-Labs/mockingbird:ci_fix, octo/widget:ci_fix",
    )
    cfg = Settings()  # type: ignore[call-arg]

    assert not cfg.feature_enabled("Phoenix-Fire-Labs/mockingbird", "ci_fix")
    assert not cfg.feature_enabled("phoenix-fire-labs/Mockingbird", "ci_fix")
    assert cfg.feature_enabled("octo/widget", "other")
    assert cfg.feature_enabled("carterlasalle/autolight", "ci_fix")


def test_web_search_env_parses_forwarded_keys(env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CARTER_OMP_WEB_SEARCH_ENV", "BRAVE_API_KEY, EXA_API_KEY,")
    cfg = Settings()  # type: ignore[call-arg]

    assert cfg.web_search_env == ("BRAVE_API_KEY", "EXA_API_KEY")


def test_linked_repos_parses_dependencies_and_is_case_insensitive() -> None:
    cfg = Settings.model_construct(
        linked_repos_raw="Phoenix-Fire-Labs/mockingbird=Phoenix-Fire-Labs/jetson-infra, octo/dep; broken-entry"
    )
    assert cfg.links_for("phoenix-fire-labs/mockingbird") == ("phoenix-fire-labs/jetson-infra", "octo/dep")
    assert cfg.links_for("octo/other") == ()


def test_maintainer_logins_default_to_authorized_logins(env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty maintainer list must not mean 'nobody': the trigger actor then
    never earns the authority block, and every run defers to the maintainer
    who is the one asking."""
    monkeypatch.setenv("CARTER_OMP_AUTHORIZED_LOGINS", "carterlasalle")
    monkeypatch.setenv("CARTER_OMP_MAINTAINER_LOGINS", "")
    reset_settings_cache()
    assert Settings().maintainer_logins == frozenset({"carterlasalle"})  # type: ignore[call-arg]

    monkeypatch.setenv("CARTER_OMP_MAINTAINER_LOGINS", "@CarterLaSalle")
    reset_settings_cache()
    assert Settings().maintainer_logins == frozenset({"carterlasalle"})  # type: ignore[call-arg]
