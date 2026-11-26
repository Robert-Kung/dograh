"""Write-time validation of per-tenant settings (mt-s1-tenant-settings 2.4, 2.6).

tenant-settings〈設定值的寫入期與讀出期驗證〉: the write-time validator and the
boot-time env validators share one set of checks. R31 pins that
*behaviourally* — the same bad value yields the same offending fields at both
enforcement points — not by function identity.
"""

from __future__ import annotations

import pytest

from api.services.ccp import tenant_settings as ts
from api.services.pipecat.capacity_gate import validate_capacity_config
from api.services.pipecat.livekit_safetynet import validate_safetynet_config
from api.services.pipecat.transfer_call_config import (
    _DEPLOYMENT_ENV_KEYS,
    validate_transfer_config,
)
from api.tests.support.platform_artifacts import SUPPORT_DIR, requires_sip_uri

ENV_BY_KEY = dict(_DEPLOYMENT_ENV_KEYS)
GOOD = {
    "destination": "tel:+886212340000",
    "queueHealthUrl": "http://queue:8080/internal/health",
    "queueHealthToken": "t0k3n",
}


@pytest.fixture(autouse=True)
def _health_url_canon(monkeypatch):
    """The canon shape that carries an allowlist for ``queueHealthUrl``."""
    from api.services import platform_scope

    platform_scope.reset_cache()
    monkeypatch.setenv(
        "PLATFORM_FEATURE_SCOPE", str(SUPPORT_DIR / "feature_scope_health_url.json")
    )
    yield
    platform_scope.reset_cache()


def _boot_fields(monkeypatch, group: dict) -> set[str]:
    """Run the boot validator over ``group`` supplied as env; offending fields."""
    for key, env_name in _DEPLOYMENT_ENV_KEYS:
        if key in group:
            monkeypatch.setenv(env_name, str(group[key]))
        else:
            monkeypatch.delenv(env_name, raising=False)
    try:
        validate_transfer_config()
    except RuntimeError as exc:
        message = str(exc)
        # NB: QUEUE_HEALTH_TOKEN would also match inside nothing else; the six
        # env names are not substrings of one another.
        return {key for key, env_name in _DEPLOYMENT_ENV_KEYS if env_name in message}
    return set()


def _write_fields(group: dict) -> set[str]:
    return set(ts.check_group(ts.TRANSFER, group))


@requires_sip_uri
@pytest.mark.parametrize(
    "bad",
    [
        pytest.param({"destination": "tel:+19005551212"}, id="premium-rate"),
        pytest.param({"destination": "sip:queue@x@886204.example"}, id="illegal-shape"),
        pytest.param({"alternateDestination": "tel:+886204123456"}, id="premium-alt"),
        pytest.param({"queueHealthUrl": "ftp://queue/health"}, id="health-scheme"),
        pytest.param({"queueHealthUrl": "http://evil:8080/health"}, id="health-host"),
        pytest.param({"queueHealthTimeoutSeconds": 0.01}, id="below-floor"),
        pytest.param({"queueHealthTimeoutSeconds": float("nan")}, id="nan"),
        pytest.param({"queueHealthCacheTtlSeconds": -1.0}, id="negative"),
    ],
)
def test_same_bad_value_same_fields_at_boot_and_write(monkeypatch, bad):
    group = {**GOOD, **bad}
    boot = _boot_fields(monkeypatch, group)
    write = _write_fields(group)
    assert boot, "the boot validator accepted a value the test calls bad"
    assert boot == write


def test_missing_health_token_flagged_at_both(monkeypatch):
    group = {k: v for k, v in GOOD.items() if k != "queueHealthToken"}
    assert (
        _boot_fields(monkeypatch, group) == _write_fields(group) == {"queueHealthToken"}
    )


@requires_sip_uri
def test_good_group_passes_both(monkeypatch):
    assert _boot_fields(monkeypatch, GOOD) == set()
    assert _write_fields(GOOD) == set()


@pytest.mark.parametrize(
    ("env_name", "key", "value"),
    [
        ("SAFETYNET_FALLBACK_QUEUE", ts.FALLBACK, "tel:+19005551212"),
        ("SAFETYNET_FALLBACK_QUEUE", ts.FALLBACK, "queue-without-scheme"),
        ("CAPACITY_OVERFLOW_TRANSFER_TO", ts.OVERFLOW, "tel:+886204123456"),
        ("CAPACITY_OVERFLOW_TRANSFER_TO", ts.OVERFLOW, "http://not-a-refer-uri"),
    ],
)
def test_destination_groups_same_verdict(monkeypatch, env_name, key, value):
    monkeypatch.delenv("SAFETYNET_FALLBACK_QUEUE", raising=False)
    monkeypatch.delenv("CAPACITY_OVERFLOW_TRANSFER_TO", raising=False)
    monkeypatch.setenv(env_name, value)
    validator = (
        validate_safetynet_config
        if env_name == "SAFETYNET_FALLBACK_QUEUE"
        else validate_capacity_config
    )
    with pytest.raises(RuntimeError):
        validator()
    assert ts.check_group(key, {"destination": value}) == ["destination"]


def test_destination_group_good_value():
    assert ts.check_group(ts.FALLBACK, {"destination": "tel:+886212340000"}) == []
    assert ts.check_group(ts.OVERFLOW, {"destination": "sip:queue@pbx.example"}) == []


# ── per-rule positive / negative (2.6) ─────────────────────────────────────


def test_unknown_key_refused():
    with pytest.raises(ts.UnknownSettingKey):
        ts.validate_group("CCP_MAX_CONCURRENT_CALLS", {"n": 10})
    ts.validate_group(ts.SYSTEM_NAME, {"name": "客服中心"})


def test_group_must_be_object():
    assert ts.check_group(ts.RETENTION, [180, 30]) == ["value"]


@requires_sip_uri
def test_transfer_shape_rules():
    assert ts.check_group(ts.TRANSFER, {**GOOD, "messageType": "x"}) == ["messageType"]
    assert ts.check_group(ts.TRANSFER, {**GOOD, "destination": 886212340000}) == [
        "destination"
    ]
    assert ts.check_group(ts.TRANSFER, {**GOOD, "queueHealthTimeoutSeconds": "2"}) == [
        "queueHealthTimeoutSeconds"
    ]
    assert ts.check_group(ts.TRANSFER, {**GOOD, "queueHealthTimeoutSeconds": True}) == [
        "queueHealthTimeoutSeconds"
    ]
    assert ts.check_group(ts.TRANSFER, {**GOOD, "queueHealthTimeoutSeconds": 2}) == []


def test_transfer_existence_rule():
    # no destination: a tenant without human transfer is a valid shape
    assert ts.check_group(ts.TRANSFER, {}) == []
    assert set(ts.check_group(ts.TRANSFER, {"destination": GOOD["destination"]})) == {
        "queueHealthUrl",
        "queueHealthToken",
    }


def test_consent_rules():
    good = {"text": "本通電話將錄音", "script_version": "v2"}
    assert ts.check_group(ts.CONSENT, good) == []
    assert ts.check_group(ts.CONSENT, {**good, "text": "   "}) == ["text"]
    assert ts.check_group(ts.CONSENT, {**good, "text": "x" * 1001}) == ["text"]
    assert ts.check_group(ts.CONSENT, {"text": good["text"]}) == ["script_version"]
    assert ts.check_group(ts.CONSENT, {**good, "extra": 1}) == ["extra"]


def test_consent_changed_text_needs_new_version():
    current = {"text": "本通電話將錄音", "script_version": "v2"}
    changed = {"text": "本通電話將錄音以維護服務品質", "script_version": "v2"}
    assert ts.check_group(ts.CONSENT, changed, current) == ["script_version"]
    assert (
        ts.check_group(ts.CONSENT, {**changed, "script_version": "v3"}, current) == []
    )
    # same text, same version: a no-op rewrite is fine
    assert ts.check_group(ts.CONSENT, current, current) == []


def test_retention_rules():
    assert (
        ts.check_group(ts.RETENTION, {"audio_days": 180, "transcript_days": 30}) == []
    )
    assert (
        ts.check_group(ts.RETENTION, {"audio_days": 90, "transcript_days": "never"})
        == []
    )
    assert ts.check_group(ts.RETENTION, {"audio_days": 0, "transcript_days": 30}) == [
        "audio_days"
    ]
    assert ts.check_group(
        ts.RETENTION, {"audio_days": True, "transcript_days": 30}
    ) == ["audio_days"]
    assert ts.check_group(ts.RETENTION, {"audio_days": 180}) == ["transcript_days"]
    assert ts.check_group(
        ts.RETENTION, {"audio_days": 180, "transcript_days": "30"}
    ) == ["transcript_days"]


def test_system_name_rules():
    assert ts.check_group(ts.SYSTEM_NAME, {"name": "華信客服"}) == []
    assert ts.check_group(ts.SYSTEM_NAME, {"name": 42}) == ["name"]
    assert ts.check_group(ts.SYSTEM_NAME, {"name": "名" * 129}) == ["name"]


def test_invalid_error_names_fields_not_values():
    with pytest.raises(ts.SettingInvalid) as info:
        ts.validate_group(ts.FALLBACK, {"destination": "tel:+19005551212"})
    assert info.value.fields == ["destination"]
    assert "19005551212" not in str(info.value)


def test_env_invalid_still_blocks_boot(monkeypatch):
    monkeypatch.setenv("SAFETYNET_FALLBACK_QUEUE", "tel:+19005551212")
    with pytest.raises(RuntimeError):
        validate_safetynet_config()
