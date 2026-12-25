"""Rust kick-lane integration tests (step 1 of the Rust integration scheme).

The Rust binary is faked with small scripts so these tests exercise the
subprocess contract, fallback statuses, and manual-kick preservation
without needing a built drum-transcribe.
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from app.adtof_kick import AdtofResult
from app.drum_events import DrumEvent, DrumInstrument, DrumPerformance
from app.engine_adapter import apply_adtof_kick_lane
from app.kick_verifier import ScoredKick, VerifierResult


def _performance() -> DrumPerformance:
    return DrumPerformance(
        duration_seconds=10.0,
        events=[
            DrumEvent(time_seconds=1.0, instrument=DrumInstrument.KICK),
            DrumEvent(time_seconds=2.0, instrument=DrumInstrument.SNARE),
            DrumEvent(
                time_seconds=3.0,
                instrument=DrumInstrument.KICK,
                manually_corrected=True,
                source="manual",
            ),
        ],
    )


def _fake_bin(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake-drum-transcribe"
    script.write_text("#!/usr/bin/env python3\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _env_rust(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, binary: Path) -> None:
    model = tmp_path / "model.onnx"
    model.write_bytes(b"fake")
    monkeypatch.setenv("DRUMAI_RUST_KICK_BIN", str(binary))
    monkeypatch.setenv("DRUMAI_ADTOF_ONNX", str(model))


def _python_fakes():
    def fake_predict(_path):
        return AdtofResult(kicks=[(1.0, 0.99), (1.5, 0.8)], onsets={})

    def fake_verify(_stem, kicks, _others, protected):
        return VerifierResult(
            kept=[ScoredKick(1.0, 0.99, 1.9)],
            suppressed=[ScoredKick(1.5, 0.8, 0.2)],
            status="applied: kept 1 suppressed 1",
        )

    return fake_predict, fake_verify


def _kick_times(merged: DrumPerformance) -> list[float]:
    return sorted(
        e.time_seconds for e in merged.events if e.instrument is DrumInstrument.KICK
    )


def test_rust_path_success_and_manual_preserved(tmp_path, monkeypatch) -> None:
    payload = {
        "status": "applied: kept 2 suppressed 1",
        "K": 2,
        "kept": [
            {"t": 1.0, "prob": 0.99, "score": 1.9},
            {"t": 3.0, "prob": 0.97, "score": 1.8},  # collides with manual kick
        ],
        "suppressed": [{"t": 1.5, "prob": 0.8, "score": 0.2}],
        "other_onsets": {"snare": [], "hihat": [], "cymbal": [], "tom": []},
    }
    binary = _fake_bin(
        tmp_path,
        "import json, sys\n"
        "out = sys.argv[sys.argv.index('--out') + 1]\n"
        f"json.dump({payload!r}, open(out, 'w'))\n",
    )
    _env_rust(monkeypatch, tmp_path, binary)

    def forbidden_predict(_path):
        raise AssertionError("python path must not run when rust succeeds")

    merged = apply_adtof_kick_lane(
        _performance(), Path("mix.wav"), Path("stem.wav"),
        predict_fn=forbidden_predict, verify_fn=lambda *a: None,
    )
    assert merged.verifier_status == "rust: applied: kept 2 suppressed 1"
    assert _kick_times(merged) == [1.0, 3.0]
    manual = [e for e in merged.events if e.time_seconds == 3.0]
    assert len(manual) == 1 and manual[0].source == "manual"
    assert [e.time_seconds for e in merged.suppressed_events] == [1.5]
    assert merged.suppressed_events[0].verifier_score == 0.2
    kept_model = [e for e in merged.events if e.time_seconds == 1.0][0]
    assert kept_model.verifier_score == 1.9 and kept_model.confidence == 0.99


def test_rust_missing_falls_back_to_python_with_status(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DRUMAI_RUST_KICK_BIN", str(tmp_path / "no-such-binary"))
    monkeypatch.setenv("DRUMAI_ADTOF_ONNX", str(tmp_path / "model.onnx"))
    predict, verify = _python_fakes()
    merged = apply_adtof_kick_lane(
        _performance(), Path("mix.wav"), Path("stem.wav"),
        predict_fn=predict, verify_fn=verify,
    )
    assert _kick_times(merged) == [1.0, 3.0]
    assert merged.verifier_status.startswith("applied: kept 1 suppressed 1")
    assert "rust kick-lane unavailable (binary not found" in merged.verifier_status
    assert merged.verifier_status.endswith("python path used")


def test_rust_crash_falls_back_to_python_with_status(tmp_path, monkeypatch) -> None:
    binary = _fake_bin(
        tmp_path,
        "import sys\nprint('boom: model exploded', file=sys.stderr)\nsys.exit(3)\n",
    )
    _env_rust(monkeypatch, tmp_path, binary)
    predict, verify = _python_fakes()
    merged = apply_adtof_kick_lane(
        _performance(), Path("mix.wav"), Path("stem.wav"),
        predict_fn=predict, verify_fn=verify,
    )
    assert _kick_times(merged) == [1.0, 3.0]
    assert "rust kick-lane unavailable (exit 3: boom: model exploded)" in (
        merged.verifier_status
    )


def test_rust_invalid_json_falls_back(tmp_path, monkeypatch) -> None:
    binary = _fake_bin(
        tmp_path,
        "import sys\nout = sys.argv[sys.argv.index('--out') + 1]\n"
        "open(out, 'w').write('not json')\n",
    )
    _env_rust(monkeypatch, tmp_path, binary)
    predict, verify = _python_fakes()
    merged = apply_adtof_kick_lane(
        _performance(), Path("mix.wav"), Path("stem.wav"),
        predict_fn=predict, verify_fn=verify,
    )
    assert _kick_times(merged) == [1.0, 3.0]
    assert "invalid output JSON" in merged.verifier_status


def test_rust_skipped_status_falls_back_to_python(tmp_path, monkeypatch) -> None:
    payload = {
        "status": "skipped: insufficient kick donor patches for a template",
        "K": 0,
        "kept": [{"t": 1.0, "prob": 0.99, "score": 0.0}],
        "suppressed": [],
        "other_onsets": {"snare": [], "hihat": [], "cymbal": [], "tom": []},
    }
    binary = _fake_bin(
        tmp_path,
        "import json, sys\n"
        "out = sys.argv[sys.argv.index('--out') + 1]\n"
        f"json.dump({payload!r}, open(out, 'w'))\n",
    )
    _env_rust(monkeypatch, tmp_path, binary)
    predict, verify = _python_fakes()
    merged = apply_adtof_kick_lane(
        _performance(), Path("mix.wav"), Path("stem.wav"),
        predict_fn=predict, verify_fn=verify,
    )
    assert _kick_times(merged) == [1.0, 3.0]
    assert merged.verifier_status.startswith("applied")
    assert "rust verifier skipped:" in merged.verifier_status


def test_rust_and_python_both_fail_records_both_reasons(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DRUMAI_RUST_KICK_BIN", str(tmp_path / "no-such-binary"))
    monkeypatch.setenv("DRUMAI_ADTOF_ONNX", str(tmp_path / "model.onnx"))

    def fake_predict(_path):
        from app.adtof_kick import AdtofUnavailableError

        raise AdtofUnavailableError("weights not found; first-run download")

    merged = apply_adtof_kick_lane(
        _performance(), Path("mix.wav"), Path("stem.wav"),
        predict_fn=fake_predict, verify_fn=lambda *a: None,
    )
    assert merged.verifier_status.startswith("fallback: weights not found")
    assert "rust kick-lane unavailable" in merged.verifier_status
    assert _kick_times(merged) == [1.0, 3.0]  # DrumScript lane unchanged
    assert merged.suppressed_events == []
