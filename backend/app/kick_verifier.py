"""Render-verifier for ADTOF kick predictions (Phase 0b).

Each predicted kick is scored against per-track spectral templates
built on the separated drums stem: margin = correlation with the kick
template minus the strongest correlation with a competing
snare/hihat/cymbal template. Ranking score = margin rank + prob rank;
the top K survive, K = round(sum(prob**2.2) * 1.1). Suppressed kicks
are reported, never silently dropped (the caller keeps them as
suppressed events the user can restore).

Evidence (2026-12-15): on MDB+RBMA13 the rule cuts kick FP by 36.6%
at 1.6% TP loss; nested holdout 37.6% at 1.9%. Parameters are frozen;
do not tune without re-running that evidence chain.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

SR = 44100
N_FFT, HOP = 2048, 256
PRE_FRAMES, POST_FRAMES = 3, 21  # patch window: -17 ms .. +122 ms
BG_FRAMES = 18  # background frames before the patch
NBANDS = 32
FMIN_HZ, FMAX_HZ = 25.0, 9000.0

DONOR_PROB_MIN = 0.95
DONOR_FALLBACK_COUNT = 10
MIN_TEMPLATE_PATCHES = 3
MAX_TEMPLATE_PATCHES = 40
COMPETING_EXCLUDE_SECONDS = 0.05
K_GAMMA = 2.2
K_MULTIPLIER = 1.1


@dataclass
class ScoredKick:
    time_seconds: float
    prob: float
    score: float  # ranking score (margin rank + prob rank), 0..2


@dataclass
class VerifierResult:
    kept: list[ScoredKick] = field(default_factory=list)
    suppressed: list[ScoredKick] = field(default_factory=list)
    status: str = "applied"


def _log_bands(spec_mag):
    import numpy as np

    freqs = np.fft.rfftfreq(N_FFT, 1.0 / SR)
    edges = np.exp(np.linspace(np.log(FMIN_HZ), np.log(FMAX_HZ), NBANDS + 1))
    out = np.zeros((NBANDS, spec_mag.shape[1]))
    for band in range(NBANDS):
        mask = (freqs >= edges[band]) & (freqs < edges[band + 1])
        if mask.any():
            out[band] = spec_mag[mask].mean(axis=0)
    return out


def stem_spectrogram(stem_path: Path | str):
    """32-log-band magnitude spectrogram of the drums stem."""
    import librosa
    import numpy as np

    audio, _ = librosa.load(str(stem_path), sr=SR, mono=True)
    audio = np.asarray(audio, dtype=np.float32)
    if len(audio) < N_FFT:
        return np.zeros((NBANDS, 0))
    window = np.hanning(N_FFT)
    n_frames = 1 + (len(audio) - N_FFT) // HOP
    frames = np.lib.stride_tricks.as_strided(
        audio,
        shape=(n_frames, N_FFT),
        strides=(audio.strides[0] * HOP, audio.strides[0]),
    )
    magnitude = np.abs(np.fft.rfft(frames * window, axis=1)).T
    return _log_bands(magnitude)


def _patch(spec, time_seconds: float):
    import numpy as np

    center = int(round(time_seconds * SR / HOP))
    lo, hi = center - PRE_FRAMES, center + POST_FRAMES
    if lo - BG_FRAMES < 0 or hi > spec.shape[1]:
        return None
    background = np.median(spec[:, lo - BG_FRAMES : lo], axis=1, keepdims=True)
    return np.clip(spec[:, lo:hi] - background, 0, None)


def _template(spec, times, exclude_times=None):
    import numpy as np

    patches = []
    for t in times:
        if exclude_times is not None and any(
            abs(t - e) <= COMPETING_EXCLUDE_SECONDS for e in exclude_times
        ):
            continue
        patch = _patch(spec, t)
        if patch is not None and patch.max() > 0:
            patches.append(patch / patch.max())
        if len(patches) >= MAX_TEMPLATE_PATCHES:
            break
    if len(patches) < MIN_TEMPLATE_PATCHES:
        return None
    return np.median(np.stack(patches), axis=0)


def _corr(patch, template) -> float:
    import numpy as np

    p, t = patch.ravel(), template.ravel()
    return float(p @ t / ((np.linalg.norm(p) + 1e-9) * (np.linalg.norm(t) + 1e-9)))


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    for rank, i in enumerate(order):
        ranks[i] = rank / max(1, len(values) - 1)
    return ranks


def keep_count(probs: list[float]) -> int:
    """Frozen K rule: round(sum(prob**2.2) * 1.1)."""
    return int(round(sum(p**K_GAMMA for p in probs) * K_MULTIPLIER))


def verify_from_spec(
    spec,
    kicks: list[tuple[float, float]],
    other_onsets: dict[str, list[float]],
    protected: list[tuple[float, float]] | None = None,
) -> VerifierResult:
    """Score and split kick predictions using a stem spectrogram.

    ``protected`` kicks (manually corrected) are always kept and do not
    consume the K budget. Template insufficiency returns every kick as
    kept with a ``skipped: ...`` status; the caller decides the fallback.
    """
    protected = protected or []
    if not kicks and not protected:
        return VerifierResult(status="skipped: no kick predictions")
    times = [t for t, _ in kicks]
    probs = [p for _, p in kicks]
    donors = [times[i] for i, p in enumerate(probs) if p >= DONOR_PROB_MIN]
    if len(donors) < DONOR_FALLBACK_COUNT:
        donors = [times[i] for i in sorted(range(len(times)), key=lambda i: -probs[i])][
            :DONOR_FALLBACK_COUNT
        ]
    kick_template = _template(spec, donors) if donors else None
    if kick_template is None:
        return VerifierResult(
            kept=[ScoredKick(t, p, 0.0) for t, p in kicks + protected],
            status="skipped: insufficient kick donor patches for a template",
        )
    competing = []
    for name in ("snare", "hihat", "cymbal"):
        template = _template(spec, other_onsets.get(name, []), exclude_times=times)
        if template is not None:
            competing.append(template)
    margins: list[float] = []
    for t in times:
        patch = _patch(spec, t)
        if patch is None:
            margins.append(-1.0)
            continue
        margin = _corr(patch, kick_template)
        if competing:
            margin -= max(_corr(patch, template) for template in competing)
        margins.append(margin)
    margin_ranks = _ranks(margins)
    prob_ranks = _ranks(probs)
    scored = [
        ScoredKick(t, p, margin_ranks[i] + prob_ranks[i])
        for i, (t, p) in enumerate(kicks)
    ]
    k = max(0, min(len(scored), keep_count(probs)))
    ranked = sorted(scored, key=lambda s: -s.score)
    kept = ranked[:k] + [ScoredKick(t, p, 2.0) for t, p in protected]
    suppressed = ranked[k:]
    kept.sort(key=lambda s: s.time_seconds)
    suppressed.sort(key=lambda s: s.time_seconds)
    return VerifierResult(
        kept=kept,
        suppressed=suppressed,
        status=f"applied: kept {len(kept)} suppressed {len(suppressed)}",
    )


def verify_kicks(
    stem_path: Path | str,
    kicks: list[tuple[float, float]],
    other_onsets: dict[str, list[float]],
    protected: list[tuple[float, float]] | None = None,
) -> VerifierResult:
    """Load the drums stem and verify kick predictions against it."""
    spec = stem_spectrogram(stem_path)
    if spec.shape[1] == 0:
        return VerifierResult(
            kept=[ScoredKick(t, p, 0.0) for t, p in kicks + (protected or [])],
            status="skipped: drums stem too short for template patches",
        )
    return verify_from_spec(spec, kicks, other_onsets, protected)
