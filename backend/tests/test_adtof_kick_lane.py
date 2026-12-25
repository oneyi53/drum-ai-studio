"""Phase 0b: ADTOF kick lane + render verifier tests."""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest

from app.adtof_kick import AdtofResult, AdtofUnavailableError, resolve_weights_path
from app.drum_events import DrumEvent, DrumInstrument, DrumPerformance
from app.engine_adapter import apply_adtof_kick_lane
from app.kick_verifier import VerifierResult, keep_count, verify_from_spec

WEIGHTS = Path(
    os.environ.get(
        "DRUMAI_ADTOF_WEIGHTS",
        "/home/hatch/workspace/.ds-scratch/stage5-pwcap10/checkpoints/"
        "adtof-stage5-pwcap10-finetuned-head-20261130-step400.pth",
    )
)


def _synthetic_spec() -> np.ndarray:
    """Spectrogram with kick-like (low-band) and snare-like (high-band) hits."""
    spec = np.zeros((32, 4000))
    kick_times = [1.0 + 0.5 * i for i in range(12)]
    snare_times = [1.25 + 0.5 * i for i in range(12)]
    for t in kick_times:
        c = int(round(t * 44100 / 256))
        spec[0:6, c : c + 10] = 10.0
    for t in snare_times:
        c = int(round(t * 44100 / 256))
        spec[20:30, c : c + 10] = 10.0
    return spec


def test_keep_count_rule() -> None:
    assert keep_count([1.0] * 10) == 11
    assert keep_count([0.5] * 10) == 2  # round(10 * 0.5**2.2 * 1.1)
    assert keep_count([]) == 0


def test_verifier_suppresses_snare_shaped_kicks() -> None:
    spec = _synthetic_spec()
    kicks = [(1.0 + 0.5 * i, 0.99) for i in range(12)] + [
        (1.25 + 0.5 * i, 0.30) for i in range(12)
    ]
    others = {"snare": [1.25 + 0.5 * i for i in range(12)], "hihat": [], "cymbal": []}
    result = verify_from_spec(spec, kicks, others)
    assert result.status.startswith("applied")
    kept_times = {round(s.time_seconds, 2) for s in result.kept}
    suppressed_times = {round(s.time_seconds, 2) for s in result.suppressed}
    # Snare-shaped predictions (at .25 offsets) should mostly be suppressed.
    assert len(suppressed_times & {round(1.25 + 0.5 * i, 2) for i in range(12)}) >= 8
    assert len(kept_times & {round(1.0 + 0.5 * i, 2) for i in range(12)}) >= 10


def test_verifier_protects_manual_kicks() -> None:
    spec = _synthetic_spec()
    kicks = [(1.0 + 0.5 * i, 0.99) for i in range(12)]
    protected = [(1.25, 0.5)]  # snare-shaped but manually corrected
    result = verify_from_spec(spec, kicks, {"snare": [1.25]}, protected)
    assert any(abs(s.time_seconds - 1.25) < 1e-9 for s in result.kept)
    assert not any(abs(s.time_seconds - 1.25) < 1e-9 for s in result.suppressed)


def test_verifier_skips_without_donors() -> None:
    spec = np.zeros((32, 4000))
    result = verify_from_spec(spec, [(1.0, 0.9)], {})
    assert result.status.startswith("skipped")
    assert len(result.kept) == 1 and not result.suppressed


def test_missing_weights_error_mentions_download(tmp_path: Path) -> None:
    with pytest.raises(AdtofUnavailableError, match="first-run download"):
        resolve_weights_path(tmp_path / "absent.pth")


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


def test_merge_replaces_kick_lane_and_keeps_manual() -> None:
    from app.kick_verifier import ScoredKick

    def fake_predict(_path):
        return AdtofResult(kicks=[(1.0, 0.99), (1.5, 0.8)], onsets={})

    def fake_verify(_stem, kicks, _others, protected):
        return VerifierResult(
            kept=[ScoredKick(1.0, 0.99, 1.9)],
            suppressed=[ScoredKick(1.5, 0.8, 0.2)],
            status="applied: kept 1 suppressed 1",
        )

    merged = apply_adtof_kick_lane(
        _performance(), Path("mix.wav"), Path("stem.wav"),
        predict_fn=fake_predict, verify_fn=fake_verify,
    )
    kick_times = sorted(
        e.time_seconds for e in merged.events if e.instrument is DrumInstrument.KICK
    )
    assert kick_times == [1.0, 3.0]  # ADTOF kept + manual preserved
    assert [e.time_seconds for e in merged.suppressed_events] == [1.5]
    assert merged.suppressed_events[0].verifier_score == 0.2
    assert merged.verifier_status.startswith("applied")
    assert any(e.instrument is DrumInstrument.SNARE for e in merged.events)


def test_merge_falls_back_when_weights_missing() -> None:
    def fake_predict(_path):
        raise AdtofUnavailableError("weights not found; first-run download")

    merged = apply_adtof_kick_lane(
        _performance(), Path("mix.wav"), Path("stem.wav"),
        predict_fn=fake_predict, verify_fn=lambda *a: None,
    )
    assert merged.verifier_status.startswith("fallback")
    kick_times = sorted(
        e.time_seconds for e in merged.events if e.instrument is DrumInstrument.KICK
    )
    assert kick_times == [1.0, 3.0]  # DrumScript lane unchanged
    assert merged.suppressed_events == []


@pytest.mark.skipif(not WEIGHTS.is_file(), reason="step400 weights not present")
def test_adtof_model_loads_step400_strict() -> None:
    import torch

    from app.adtof_kick import _build_model, _spectrogram

    spec = _spectrogram(
        Path("/home/hatch/workspace/.ds-scratch/p2-part-a/decoded/mdb/mdb-disco.wav")
    )
    assert spec.shape[1] == 84
    model = _build_model(spec.shape[1])
    state = torch.load(str(WEIGHTS), map_location="cpu")
    state = state.get("model_weights", state) if isinstance(state, dict) else state
    model.load_state_dict(state, strict=True)
    model.eval()
    with torch.no_grad():
        out = model(torch.from_numpy(spec[:200]).float().unsqueeze(0))
    assert out.shape == (1, 200, 5)
