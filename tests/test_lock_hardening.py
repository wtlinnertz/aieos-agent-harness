"""FR-025: calibration lock hardening (expiry + judged-input fingerprints).

Two holes from the 2026-08 variance work: check_lock compared only the
prompt sha and model, so a spec, template or gold-set edit left the lock
reading fresh, and a judge drifting under a pinned model id was invisible to
any hash. The lock now records every file the verdict depends on and an
expiry. Decisions (Todd, 2026-11-29): 7-day TTL; hash the spec, the template
only when the judge receives it, and the whole gold set.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.calibration import (
    LOCK_TTL_DAYS,
    CalibrationError,
    CalibrationReport,
    check_lock,
    hash_inputs,
    write_lock,
)
from src.judge_inputs import judge_receives_template

CALIBRATED_AT = "2026-11-29T03:00:00Z"
AT = datetime(2026, 11, 29, 3, 0, 0, tzinfo=timezone.utc)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _kit(tmp_path: Path) -> Path:
    (tmp_path / "docs" / "specs").mkdir(parents=True)
    (tmp_path / "docs" / "specs" / "sad-spec.md").write_bytes(b"spec line\r\nmore\r\n")
    (tmp_path / "gold").mkdir()
    (tmp_path / "gold" / "c1.yaml").write_text("case_id: c1\n", encoding="utf-8")
    return tmp_path


def _report(inputs: dict[str, str], verdict: str = "PASS") -> CalibrationReport:
    return CalibrationReport(
        report_version="1.1",
        validator="sad-validator",
        artifact_type="SAD",
        role="freeze-gate",
        judge={"provider": "p", "model": "m", "prompt_sha256": "ps"},
        run_date=CALIBRATED_AT,
        case_count=13,
        runs_per_case=3,
        gate_agreement=0.95,
        false_pass_count=0,
        stability_flips=[],
        kappa=0.9,
        verdict=verdict,
        gates={},
        inputs=inputs,
    )


def _locked(tmp_path: Path) -> Path:
    kit = _kit(tmp_path)
    inputs = hash_inputs(kit, [kit / "docs/specs/sad-spec.md", kit / "gold/c1.yaml"])
    return write_lock(_report(inputs), kit / "calibration.lock", report_ref="r.json")


def _check(lock: Path, now: datetime = AT + timedelta(days=1)):
    return check_lock("ps", "m", lock, validator="sad-validator", now=now)


class TestHashInputs:
    def test_hash_inputs_keys_are_kit_relative_forward_slash_paths(self, tmp_path):
        kit = _kit(tmp_path)
        inputs = hash_inputs(kit, [kit / "docs/specs/sad-spec.md"])
        assert list(inputs) == ["docs/specs/sad-spec.md"]

    def test_hash_inputs_crlf_and_lf_content_hash_equal(self, tmp_path):
        kit = _kit(tmp_path)
        inputs = hash_inputs(kit, [kit / "docs/specs/sad-spec.md"])
        assert inputs["docs/specs/sad-spec.md"] == _sha("spec line\nmore\n")

    def test_hash_inputs_file_outside_kit_refuses(self, tmp_path):
        kit = _kit(tmp_path / "kit")
        outside = tmp_path / "elsewhere.md"
        outside.write_text("x", encoding="utf-8")
        with pytest.raises(CalibrationError) as err:
            hash_inputs(kit, [outside])
        assert err.value.code == "input_outside_kit"

    def test_hash_inputs_missing_file_refuses(self, tmp_path):
        kit = _kit(tmp_path)
        with pytest.raises(CalibrationError) as err:
            hash_inputs(kit, [kit / "docs/specs/nope.md"])
        assert err.value.code == "input_missing"


class TestWriteLock:
    def test_write_lock_entry_carries_inputs_and_seven_day_expiry(self, tmp_path):
        lock = _locked(tmp_path)
        entry = json.loads(lock.read_text(encoding="utf-8"))["validators"]["sad-validator"]
        assert set(entry["inputs"]) == {"docs/specs/sad-spec.md", "gold/c1.yaml"}
        assert entry["expires_at"] == "2026-12-06T03:00:00Z"
        assert LOCK_TTL_DAYS == 7

    def test_write_lock_empty_inputs_refuses(self, tmp_path):
        with pytest.raises(CalibrationError) as err:
            write_lock(_report({}), tmp_path / "calibration.lock", report_ref="r.json")
        assert err.value.code == "no_inputs"
        assert not (tmp_path / "calibration.lock").exists()

    def test_write_lock_version_is_1_1(self, tmp_path):
        lock = _locked(tmp_path)
        assert json.loads(lock.read_text(encoding="utf-8"))["lock_version"] == "1.1"


class TestCheckLock:
    def test_check_lock_unchanged_inputs_within_ttl_fresh(self, tmp_path):
        result = _check(_locked(tmp_path))
        assert (result.fresh, result.reason) == (True, "fresh")

    def test_check_lock_crlf_checkout_of_same_content_fresh(self, tmp_path):
        lock = _locked(tmp_path)
        (tmp_path / "gold" / "c1.yaml").write_bytes(b"case_id: c1\r\n")
        assert _check(lock).fresh is True

    def test_check_lock_edited_input_stale_input_changed(self, tmp_path):
        lock = _locked(tmp_path)
        (tmp_path / "docs/specs/sad-spec.md").write_text("edited\n", encoding="utf-8")
        result = _check(lock)
        assert (result.fresh, result.reason) == (False, "input_changed")
        assert result.detail == "docs/specs/sad-spec.md"

    def test_check_lock_deleted_input_stale_input_changed(self, tmp_path):
        lock = _locked(tmp_path)
        (tmp_path / "gold" / "c1.yaml").unlink()
        result = _check(lock)
        assert (result.reason, result.detail) == ("input_changed", "gold/c1.yaml")

    def test_check_lock_at_expiry_stale_expired(self, tmp_path):
        result = _check(_locked(tmp_path), now=AT + timedelta(days=7))
        assert (result.fresh, result.reason) == (False, "expired")

    def test_check_lock_one_second_before_expiry_fresh(self, tmp_path):
        result = _check(_locked(tmp_path), now=AT + timedelta(days=7, seconds=-1))
        assert result.fresh is True

    def test_check_lock_v1_0_entry_without_new_fields_stale_outdated(self, tmp_path):
        lock = tmp_path / "calibration.lock"
        lock.write_text(
            json.dumps({
                "lock_version": "1.0",
                "validators": {"sad-validator": {"prompt_sha256": "ps", "model": "m"}},
            }),
            encoding="utf-8",
        )
        assert _check(lock).reason == "outdated_entry"

    def test_check_lock_prompt_change_reported_before_input_change(self, tmp_path):
        lock = _locked(tmp_path)
        (tmp_path / "docs/specs/sad-spec.md").write_text("edited\n", encoding="utf-8")
        result = check_lock("other", "m", lock, validator="sad-validator", now=AT)
        assert result.reason == "prompt_changed"


class TestJudgeReceivesTemplate:
    def test_judge_receives_template_sad_false(self):
        assert judge_receives_template("SAD") is False

    def test_judge_receives_template_other_type_true(self):
        assert judge_receives_template("PRD") is True
