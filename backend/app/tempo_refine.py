"""Tempo grid refinement from raw (pre-quantization) onsets.

The stock DrumScript tempo estimator picks a tempogram peak, whose
frequency bins are discrete (60*22050/512/integer): near 98 BPM the only
bins are 103.36 / 99.38 / 95.70, so a true 98 BPM song is reported as
99.38 — a systematic +1.4% bias that also drifts the quantization grid
(Georgy Porgy diagnosis, 2026-12-27). Fitting the raw onsets to a 16th
grid over BPM+phase recovers 98.0 exactly on that song (mean grid
distance 5.8 ms vs 33 ms at the coarse value).

Guards (pre-registered before regression runs):
- Search is limited to coarse +/-3%, so half/double-tempo answers are
  unreachable; an explicit octave penalty additionally taxes candidates
  near coarse/2 or coarse*2 if the range is ever widened.
- Phase is fitted jointly per candidate (robust phase histogram +
  local search), never assumed to start at t=0.
- Loss is the weighted mean distance to the nearest 16th grid point,
  capped at a quarter grid step, so off-grid hits (fills, grace notes,
  false onsets) cannot dominate. Weights are onset confidences when
  available (clipped), so high-confidence onsets drive the fit.
- Peak-depth gate: the refined tempo is applied only when the best
  loss is at most MAX_BEST_LOSS_SECONDS and the median candidate loss
  is at least MIN_DEPTH_RATIO times the best loss. Otherwise the
  coarse tempo is kept and the status is flagged low-confidence.
  A best candidate sitting on the search boundary also fails the gate
  (the real peak may lie outside the window).
- Quantized event times must NEVER be fed here: they were snapped to
  the coarse grid and would "prove" the coarse tempo correct. Callers
  pass raw detector onsets only.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from statistics import median

from .drum_events import TempoChange

SEARCH_FRACTION = 0.03
MIN_ONSETS = 64
MIN_SPAN_SECONDS = 30.0
MAX_BEST_LOSS_SECONDS = 0.015
MIN_DEPTH_RATIO = 1.8
# Candidates within this ratio of coarse/2 or coarse*2 are taxed.
_OCTAVE_PENALTY = 2.0
_OCTAVE_TOLERANCE = 0.03


@dataclass(frozen=True)
class TempoRefinement:
    bpm: float
    coarse_bpm: float
    phase_seconds: float
    best_loss_seconds: float
    baseline_loss_seconds: float
    depth_ratio: float
    applied: bool
    status: str


def _prepare(onsets: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    """Dedupe near-simultaneous onsets (keep max weight), clip weights."""
    cleaned: dict[int, tuple[float, float]] = {}
    for time_seconds, weight in onsets:
        if not math.isfinite(time_seconds) or time_seconds < 0:
            continue
        w = min(1.0, max(0.05, weight)) if math.isfinite(weight) else 1.0
        key = round(time_seconds * 200)  # 5 ms buckets
        if key not in cleaned or w > cleaned[key][1]:
            cleaned[key] = (time_seconds, w)
    return sorted(cleaned.values())


def _loss_at(
    fracs: Sequence[float], weights: Sequence[float], phase_frac: float, step: float
) -> float:
    """Weighted mean capped distance (seconds) to the grid at a phase."""
    cap = 0.25  # in grid-step units
    total = 0.0
    weight_sum = 0.0
    for frac, weight in zip(fracs, weights):
        d = abs(frac - phase_frac) % 1.0
        d = min(d, 1.0 - d, cap)
        total += weight * d
        weight_sum += weight
    return total / weight_sum * step if weight_sum else math.inf


def _best_phase_loss(
    times: Sequence[float], weights: Sequence[float], bpm: float
) -> tuple[float, float]:
    """Return (loss_seconds, phase_seconds) with phase fitted jointly."""
    step = 15.0 / bpm  # 16th-note grid spacing
    fracs = [(t / step) % 1.0 for t in times]
    # Robust phase seed: weighted histogram of grid fractions.
    bins = [0.0] * 64
    for frac, weight in zip(fracs, weights):
        bins[int(frac * 64) % 64] += weight
    # Smooth with neighbours (circular) so a peak split across bins wins.
    smoothed = [
        bins[i - 1] + 2.0 * bins[i] + bins[(i + 1) % 64] for i in range(64)
    ]
    seed = (max(range(64), key=lambda i: smoothed[i]) + 0.5) / 64.0
    best_loss = math.inf
    best_phase = seed
    for offset in range(-4, 5):
        phase = (seed + offset / 128.0) % 1.0
        loss = _loss_at(fracs, weights, phase, step)
        if loss < best_loss:
            best_loss = loss
            best_phase = phase
    return best_loss, best_phase * step


def _penalized(loss: float, bpm: float, coarse_bpm: float) -> float:
    ratio = bpm / coarse_bpm
    if abs(ratio - 0.5) <= _OCTAVE_TOLERANCE or abs(ratio - 2.0) <= _OCTAVE_TOLERANCE * 2:
        return loss * _OCTAVE_PENALTY
    return loss


def refine_tempo(
    onsets: Iterable[tuple[float, float]], coarse_bpm: float
) -> TempoRefinement:
    """Refine ``coarse_bpm`` by fitting raw onsets to a 16th grid.

    ``onsets`` are (time_seconds, confidence) pairs from the detector,
    before any quantization. On gate failure the coarse tempo is
    returned with ``applied=False`` and a low-confidence status.
    """
    prepared = _prepare(onsets)
    times = [t for t, _ in prepared]
    weights = [w for _, w in prepared]

    def keep_coarse(reason: str, best_loss: float = math.inf,
                    baseline: float = math.inf, phase: float = 0.0) -> TempoRefinement:
        depth = baseline / best_loss if best_loss > 0 and math.isfinite(baseline) else 0.0
        return TempoRefinement(
            bpm=coarse_bpm,
            coarse_bpm=coarse_bpm,
            phase_seconds=phase,
            best_loss_seconds=best_loss,
            baseline_loss_seconds=baseline,
            depth_ratio=depth,
            applied=False,
            status=f"low_confidence: kept coarse {coarse_bpm:.2f} BPM ({reason})",
        )

    if not math.isfinite(coarse_bpm) or coarse_bpm <= 0:
        return keep_coarse("invalid coarse tempo")
    if len(prepared) < MIN_ONSETS:
        return keep_coarse(f"only {len(prepared)} raw onsets")
    if times[-1] - times[0] < MIN_SPAN_SECONDS:
        return keep_coarse("onset span too short")

    low = coarse_bpm * (1.0 - SEARCH_FRACTION)
    high = coarse_bpm * (1.0 + SEARCH_FRACTION)
    step = coarse_bpm * 0.00025
    candidates: list[tuple[float, float, float]] = []  # (penalized, bpm, phase)
    bpm = low
    while bpm <= high + 1e-12:
        loss, phase = _best_phase_loss(times, weights, bpm)
        candidates.append((_penalized(loss, bpm, coarse_bpm), bpm, phase))
        bpm += step
    baseline = median(loss for loss, _, _ in candidates)
    best_loss, best_bpm, best_phase = min(candidates)
    scan_step = step
    on_boundary = best_bpm <= low + scan_step or best_bpm >= high - scan_step

    # Two refinement passes around the coarse-scan winner.
    for _ in range(2):
        step /= 10.0
        for k in range(-10, 11):
            bpm = best_bpm + k * step
            if bpm < low or bpm > high:
                continue
            loss, phase = _best_phase_loss(times, weights, bpm)
            loss = _penalized(loss, bpm, coarse_bpm)
            if loss < best_loss:
                best_loss, best_bpm, best_phase = loss, bpm, phase

    if on_boundary:
        return keep_coarse("peak on search boundary", best_loss, baseline, best_phase)
    if best_loss > MAX_BEST_LOSS_SECONDS:
        return keep_coarse(
            f"grid fit too loose ({best_loss * 1000:.1f} ms)", best_loss, baseline, best_phase
        )
    depth = baseline / best_loss if best_loss > 0 else math.inf
    if depth < MIN_DEPTH_RATIO:
        return keep_coarse(
            f"peak too shallow (depth {depth:.2f})", best_loss, baseline, best_phase
        )
    return TempoRefinement(
        bpm=best_bpm,
        coarse_bpm=coarse_bpm,
        phase_seconds=best_phase,
        best_loss_seconds=best_loss,
        baseline_loss_seconds=baseline,
        depth_ratio=depth,
        applied=True,
        status=(
            f"refined: {coarse_bpm:.2f} -> {best_bpm:.2f} BPM "
            f"(grid loss {best_loss * 1000:.1f} ms, depth {depth:.1f})"
        ),
    )


def refine_tempo_map(
    tempo_map: Sequence[TempoChange],
    onsets: Iterable[tuple[float, float]],
) -> tuple[list[TempoChange], str]:
    """Apply grid refinement to a single-tempo map; keep coarse otherwise."""
    changes = list(tempo_map)
    if len(changes) != 1:
        return changes, "low_confidence: kept coarse (tempo map not single-tempo)"
    result = refine_tempo(onsets, changes[0].bpm)
    if not result.applied:
        return changes, result.status
    refined = changes[0].model_copy(update={"bpm": result.bpm})
    return [refined], result.status
