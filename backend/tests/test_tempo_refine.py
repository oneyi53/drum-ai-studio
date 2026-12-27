from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from app.drum_events import TempoChange
from app.tempo_refine import refine_tempo, refine_tempo_map

GEORGY_EQ = Path.home() / "workspace/.ds-scratch/georgy-diag/work/eq.json"


def _grid_onsets(bpm: float, seconds: float, phase: float = 0.37,
                 jitter_ms: float = 4.0, seed: int = 7, density: float = 0.75):
    rng = random.Random(seed)
    step = 15.0 / bpm
    onsets = []
    t = phase
    while t < seconds:
        if rng.random() < density:
            onsets.append((t + rng.gauss(0, jitter_ms / 1000), 1.0))
        t += step
    return onsets


def test_refines_coarse_bin_bias_to_true_tempo():
    # True 98, coarse tempogram bin 99.38 (Georgy Porgy case).
    result = refine_tempo(_grid_onsets(98.0, 340), 99.384)
    assert result.applied
    assert abs(result.bpm - 98.0) <= 0.2


def test_phase_is_fitted_not_assumed_zero():
    result = refine_tempo(_grid_onsets(120.0, 180, phase=0.11), 121.5)
    assert result.applied
    assert abs(result.bpm - 120.0) <= 0.2
    assert 0.0 <= result.phase_seconds < 15.0 / result.bpm


def test_random_onsets_keep_coarse_low_confidence():
    rng = random.Random(3)
    onsets = [(rng.uniform(0, 300), 1.0) for _ in range(1500)]
    result = refine_tempo(onsets, 100.0)
    assert not result.applied
    assert result.bpm == 100.0
    assert result.status.startswith("low_confidence")


def test_too_few_onsets_keep_coarse():
    result = refine_tempo(_grid_onsets(98.0, 20), 99.384)
    assert not result.applied
    assert result.bpm == 99.384


def test_peak_outside_window_keeps_coarse():
    # True tempo 5% away: best in-window candidate sits on the boundary.
    result = refine_tempo(_grid_onsets(105.0, 300), 100.0)
    assert not result.applied
    assert result.bpm == 100.0


def test_never_returns_half_or_double():
    for true_bpm, coarse in [(60.0, 118.0), (180.0, 92.0), (98.0, 99.384)]:
        result = refine_tempo(_grid_onsets(true_bpm, 300), coarse)
        assert abs(result.bpm / coarse - 0.5) > 0.03
        assert abs(result.bpm / coarse - 2.0) > 0.06
        assert abs(result.bpm - coarse) / coarse <= 0.03


def test_high_confidence_onsets_drive_fit():
    # Dense low-confidence noise on a wrong grid must not outvote the
    # sparse high-confidence true grid.
    true_onsets = [(t, 1.0) for t, _ in _grid_onsets(98.0, 300, density=0.5)]
    noise = [(t, 0.05) for t, _ in _grid_onsets(101.0, 300, phase=0.02, seed=11)]
    result = refine_tempo(true_onsets + noise, 99.384)
    assert result.applied
    assert abs(result.bpm - 98.0) <= 0.2


def test_refine_tempo_map_single_and_multi():
    onsets = _grid_onsets(98.0, 340)
    refined, status = refine_tempo_map([TempoChange(time_seconds=0, bpm=99.384)], onsets)
    assert abs(refined[0].bpm - 98.0) <= 0.2
    assert status.startswith("refined")
    multi = [TempoChange(time_seconds=0, bpm=99.384),
             TempoChange(time_seconds=100, bpm=100.0)]
    kept, status = refine_tempo_map(multi, onsets)
    assert kept == multi
    assert status.startswith("low_confidence")


@pytest.mark.skipif(not GEORGY_EQ.is_file(), reason="Georgy cached onsets unavailable")
def test_georgy_cached_onsets_refine_to_98():
    doc = json.loads(GEORGY_EQ.read_text())
    result = refine_tempo([(t, 1.0) for t in doc["onsets"]], doc["tempo"])
    assert result.applied
    assert abs(result.bpm - 98.0) <= 0.2
