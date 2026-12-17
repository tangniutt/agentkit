"""Config-defaults audit (the 0.3.35 bug class): a config read must fall back to the
documented default when the key is absent, and an explicit value -- including an explicit
``0``, which is the documented "off"/"no bound" for every count -- must win over that default.

Pristine 0.3.35 fails these: ``config.group_settings`` kept a hard-coded allow-list of keys
where an explicit 0 was honoured, so ``restart_cap = 0``, ``evidence_tokens = 0``,
``alias_min_requests = 0``, ``budget_alarm_pct = 0`` and every ``weight_*`` (all validated as
``>= 0`` by ``_RULES``) were silently replaced by the non-zero default. The documented
"explicit values still win" rule did not hold.
"""

from agentkit import config, lifecycle, pack, sandbox, tasks
from agentkit import decision


# Every [groups] key whose validator is a nonnegative kind: an explicit 0 is valid and must win.
NONNEGATIVE_GROUP_KEYS = (
    "evidence_tokens",
    "explore_path_limit",
    "alias_min_requests",
    "alias_min_success",
    "restart_cap",
    "budget_reserve_pct",
    "budget_alarm_pct",
    "weight_explore",
    "weight_write",
    "weight_multifile",
    "weight_multifile_paths",
)


def test_absent_groups_table_yields_documented_defaults():
    assert config.group_settings({}) == config.GROUP_DEFAULTS


def test_absent_groups_keys_keep_documented_defaults():
    out = config.group_settings({"groups": {}})
    for key, default in config.GROUP_DEFAULTS.items():
        assert out[key] == default, key


def test_explicit_zero_wins_over_nonzero_default():
    for key in NONNEGATIVE_GROUP_KEYS:
        assert config.GROUP_DEFAULTS[key] != 0, key
        out = config.group_settings({"groups": {key: 0}})
        assert out[key] == 0, f"[groups] {key} = 0 must win over the default"


def test_explicit_value_wins_over_default():
    out = config.group_settings({"groups": {
        "restart_cap": 7, "budget_alarm_pct": 55.5, "weight_write": 2.5, "evidence_tokens": 1200,
    }})
    assert out["restart_cap"] == 7
    assert out["budget_alarm_pct"] == 55.5
    assert out["weight_write"] == 2.5
    assert out["evidence_tokens"] == 1200


def test_invalid_value_keeps_documented_default():
    out = config.group_settings({"groups": {
        "restart_cap": -1, "budget_alarm_pct": "x", "evidence_tokens": True,
    }})
    assert out["restart_cap"] == config.GROUP_DEFAULTS["restart_cap"]
    assert out["budget_alarm_pct"] == config.GROUP_DEFAULTS["budget_alarm_pct"]
    assert out["evidence_tokens"] == config.GROUP_DEFAULTS["evidence_tokens"]


def test_tasks_defaults_documented_and_explicit_zero_wins():
    # [tasks] snapshot_tokens/zero_change_resumes default ON and 0 disables: both directions.
    assert config.task_settings({}) == config.TASK_DEFAULTS
    assert config.task_settings({"tasks": {"snapshot_tokens": 0}})["snapshot_tokens"] == 0
    assert config.task_settings({"tasks": {"zero_change_resumes": 0}})["zero_change_resumes"] == 0


def test_language_defaults_when_table_absent():
    assert config.language_settings({}) == config.LANGUAGE_DEFAULTS


def test_usage_off_by_default():
    assert config.usage_settings({}) == config.USAGE_DEFAULTS


# --- the other reads the audit checked: absent config must keep the documented default ---


def test_auto_retry_handoffs_absent_uses_documented_default():
    # The dispatch loop fell back to the [worker] table only; a config with the documented
    # [tasks] max_handoffs never reached the auto-retry. Absent everywhere = 2.
    assert tasks.auto_retry_handoffs({}) == 2
    assert tasks.auto_retry_handoffs({"tasks": None, "worker": None}) == 2


def test_auto_retry_handoffs_explicit_value_wins():
    assert tasks.auto_retry_handoffs({"tasks": {"max_handoffs": 0}}) == 0
    assert tasks.auto_retry_handoffs({"worker": {"max_handoffs": 1}}) == 1
    # [tasks] is the documented table and wins over the legacy [worker] fallback.
    assert tasks.auto_retry_handoffs(
        {"tasks": {"max_handoffs": 3}, "worker": {"max_handoffs": 1}}) == 3


def test_documented_defaults_hold_when_config_is_empty():
    assert tasks.concurrency({}) == 2
    assert tasks.max_handoffs({}) == 2
    assert lifecycle.retain_days({}) == 7
    assert sandbox.mode({}) == "auto"
    assert sandbox.network_enabled({}) is True
    assert decision.decision_settings({})["enabled"] is False
    st = pack.settings({})
    assert st["enabled"] is True and st["tools_deferred"] is False
    assert st["budget"]["tools"] == pack.DEFAULT_BUDGET["tools"]
