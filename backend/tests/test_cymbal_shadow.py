import copy
import json

import numpy as np
import soundfile as sf

from app.cymbal_shadow import dedup_times, run_shadow, shadow_enabled
from app.drum_events import DrumEvent, DrumInstrument, DrumPerformance, TempoChange


def _performance():
    return DrumPerformance(
        duration_seconds=4.0,
        tempo_map=[TempoChange(time_seconds=0.0, bpm=120.0)],
        events=[
            DrumEvent(time_seconds=0.5, instrument=DrumInstrument.KICK),
            DrumEvent(
                time_seconds=1.0,
                instrument=DrumInstrument.OPEN_HIHAT,
                manually_corrected=True,
            ),
        ],
    )


def _stem(tmp_path):
    sr = 44100
    t = np.arange(sr * 4) / sr
    y = (0.3 * np.sin(2 * np.pi * 6000 * t) * np.exp(-3 * (t % 0.5))).astype(np.float32)
    path = tmp_path / "drums.wav"
    sf.write(path, np.column_stack([y, y]), sr)
    return path


def test_shadow_logs_and_never_mutates(tmp_path, monkeypatch):
    monkeypatch.delenv("DRUMAI_CYMBAL_SHADOW_LOG", raising=False)
    perf = _performance()
    before = copy.deepcopy(perf)
    record = run_shadow(_stem(tmp_path), [0.5, 1.0, 1.01, 1.5, 2.0], perf, tmp_path)
    assert perf == before
    assert record["status"] == "ok"
    assert record["model_version"] and record["dataset_version"]
    assert record["candidates"] == 4  # 30ms dedup
    lines = (tmp_path / "cymbal-shadow.jsonl").read_text().strip().splitlines()
    logged = json.loads(lines[-1])
    assert logged["shadow_counts"].keys() == {"closed", "open", "crash", "ride"}
    assert logged["production_counts"]["kick"] == 1


def test_shadow_failure_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("DRUMAI_CYMBAL_SHADOW_MODEL", str(tmp_path / "missing.npz"))
    perf = _performance()
    before = copy.deepcopy(perf)
    record = run_shadow(_stem(tmp_path), [0.5], perf, tmp_path)
    assert perf == before
    assert record["status"].startswith("failed:")
    assert (tmp_path / "cymbal-shadow.jsonl").exists()


def test_shadow_flag_default_off(monkeypatch):
    monkeypatch.delenv("DRUMAI_CYMBAL_SHADOW", raising=False)
    assert shadow_enabled() is False
    monkeypatch.setenv("DRUMAI_CYMBAL_SHADOW", "1")
    assert shadow_enabled() is True


def test_dedup_times():
    assert dedup_times([1.0, 0.5, 0.51, -1.0, 2.0]) == [0.5, 1.0, 2.0]
