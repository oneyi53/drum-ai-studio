"""Optional DrumScript inference adapter for the API worker.

The heavy DrumScript/PyTorch dependency is loaded lazily so the API can start
and serve uploads/status endpoints even when the engine extra is not installed.
"""
from __future__ import annotations

import importlib
import json
import math
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .beat_this_tempo import correct_tempo_map, resolve_checkpoint
from .drum_events import DrumEvent, DrumInstrument, DrumPerformance
from .midi_adapter import midi_to_performance, performance_to_midi
from .tempo_refine import refine_tempo_map


class EngineUnavailableError(RuntimeError):
    """Raised when the optional transcription runtime is not installed."""


class EngineOutputError(RuntimeError):
    """Raised when DrumScript does not produce a usable MIDI artifact."""


# Upstream DrumScript rule (drumscript/drum_classifier/classify.py, live
# `classify_events` path): an onset is a kick iff
#   lfer >= KICK_LFER_MIN and KICK_FREQ_MIN <= peak_freq <= KICK_FREQ_MAX.
# The classifier lives upstream only; this repo does not vendor it (see
# docs/P0_AUDIT.md). IDMT-SMT-Drums diagnostics show the upstream gate is
# the bottleneck: onset-candidate recall for kick is ~98% while final kick
# recall is 5.3% (RealDrum) / 17.2% (WaveDrum) / 57.1% (TechnoDrum), so
# missed kicks are lost at classification, not at onset detection.
# Feature split of reference-aligned candidates (40 tracks, 947 candidates):
# missed kicks have LFER median 0.18-0.21 (p75 0.21-0.28) while the gate
# sits at 0.32; their peak frequency (median 43-86 Hz) already passes the
# 40-140 Hz range, so the LFER gate alone is the defect.
UPSTREAM_KICK_LFER_MIN = 0.32
UPSTREAM_KICK_FREQ_MIN_HZ = 40.0
UPSTREAM_KICK_FREQ_MAX_HZ = 140.0

# Measured default (2026-11-13, IDMT-SMT-Drums V2, 50 ms tolerance):
# lfer_min 0.10 lifts pooled kick recall 0.25 -> 0.84 at pooled precision
# 0.89 -> 0.84 (F1 0.39 -> 0.84) over 55 tuning tracks (969 refs), and
# holds up on 15 held-out WaveDrum tracks (recall 0.24 -> 0.55, precision
# 0.83 -> 0.77, F1 0.37 -> 0.64). lfer_min 0.15 is the conservative
# alternative (pooled F1 0.79). Pass an explicit
# KickClassificationConfig(lfer_min=0.32) to restore the stock upstream
# rule. See docs/ENGINE_VALIDATION.md.
DEFAULT_KICK_LFER_MIN = 0.10

# Kick EQ preprocessing (2026-11-14, IDMT-SMT-Drums V2, 50 ms tolerance):
# 2nd-order Butterworth high-pass at 30 Hz followed by an RBJ low-shelf
# +6 dB below 120 Hz. Pooled 55-track kick F1 0.792 -> 0.840
# (recall 0.763 -> 0.919, precision 0.823 -> 0.773) at lfer_min=0.10;
# held-out WaveDrum 16-30 F1 0.643 -> 0.783. The 3 kHz beater boost was
# measured and rejected (it dilutes the LFER share, recall collapses).
# Filters are parameter-identical to the experiment harness
# (~/workspace/.ds-scratch/eq-exp/kick_eq_experiment.py): Butterworth HP
# via scipy.signal.butter, RBJ cookbook low-shelf with Q=1.0, causal
# sosfilt, high-pass first, then the shelf.
# Production insertion point (Phase 1, 2026-11-16): the EQ is applied to
# the SEPARATED drums stem, after Demucs runs on the raw mix — never to
# the mix before separation. EQ on the mix before Demucs was a
# self-inflicted wound: it destroyed the kick signal Demucs routes, so
# kicks leaked into the bass stem (electronic: 4 kicks in the old app
# path). The 55-track numbers above are the direct-path measurement (EQ
# on the mix, no separation); the app path is measured by the Phase 1
# harness (~/workspace/.ds-scratch/downstream-plan/): electronic app-path
# F1 0.184 -> 0.361, rock 0.320 -> 0.329 (direction only, vs circular
# first-pass references). See docs/PROJECT_LOG.md (2026-11-14) and
# ~/workspace/.ds-scratch/downstream-plan/PHASE1_IMPLEMENTATION.md.
EQ_HIGHPASS_HZ = 30.0
EQ_LOWSHELF_FREQ_HZ = 120.0
EQ_LOWSHELF_GAIN_DB = 6.0

# Phase 1 downstream rules (2026-11-16, measured in
# ~/workspace/.ds-scratch/downstream-plan/; full numbers in
# PHASE1_IMPLEMENTATION.md). Only the crash rule below ships as a rule;
# the other two Phase 1 candidates were measured and ROLLED BACK, and the
# code deliberately contains no trace of them — do not re-add without
# re-measuring:
#   * Kick dual-channel (bass-stem LF flux): FALSIFIED. The absolute
#     flux threshold 1.3 (guard calibration) would add 156-385 bogus
#     kicks per track, and the relative-flux variant is anti-informative
#     on rock (AUC 0.426) and weak on electronic (0.606). The addition
#     direction is dead: 0 of 325 "unknown" electronic onsets sit near a
#     reference kick, and the classifier already recalls 90% of
#     reference kicks there — the problem is precision, not recall.
#     The downgrade direction (zero bass flux) is a no-op (0-2 kicks per
#     track). The bass stem is therefore NOT used for kick judgment; it
#     is still separated by Demucs and left in the temp dir for future
#     rules. The kick flooding the reorder exposes (rock 331, jazz 536,
#     electronic 248) needs a learned model or a new feature (Phase 2/3).
#   * One main label per onset (margin-strength argmax + whitelist):
#     FALSIFIED. It does not move snare counts at all (rock 331 -> 331,
#     electronic 253 -> 253 — snare+hat is whitelisted and dominant) and
#     it breaks the IDMT gate: kick F1 0.840 -> 0.746 (recall 0.919 ->
#     0.664). Even the minimal kick+snare-only variant drops the gate to
#     0.830. Rule margins are not calibrated confidences: on IDMT, snare
#     false positives have HIGHER hfer margins than true positives
#     (median 0.575 vs 0.530). Multi-label onsets are kept as-is.
#   * Tom gate: NO CHANGE. The HFER distribution does not separate
#     tom-shaped onsets (median 0.47-0.58 vs 0.569 pooled); tom is marked
#     "to be solved by a learned model".
#   * Crash decay suppression (SHIPPED): see CRASH_DECAY_WINDOW_SECONDS.
CRASH_DECAY_WINDOW_SECONDS = 1.5


@dataclass(frozen=True)
class KickClassificationConfig:
    """Kick gate overrides applied to the upstream DrumScript classifier.

    Values are validated ranges, not free-form knobs: lowering ``lfer_min``
    recovers kicks whose low-frequency energy share is diluted by bass or
    mix energy, at the cost of bass-guitar / low-tom false positives.
    The default (``lfer_min=0.10``) is the measured optimum on IDMT-SMT-Drums
    (see module comment); pass ``lfer_min=0.32`` explicitly for the stock
    upstream rule.

    ``eq_preprocessing`` enables the measured kick EQ curve (30 Hz
    high-pass + 120 Hz low-shelf +6 dB) as a FALLBACK kick source only
    (dual-path fix A v1.1, 2026-12-27): the primary transcription always
    eats the raw drums stem, because Georgy Porgy A/B measurement showed
    the EQ costs ~40 snares (301 vs 341), open hats 139 -> 27 and
    crashes 24 -> 2, while final kicks already come from the ADTOF kick
    lane. Only a technical kick-lane failure (exception / timeout /
    missing / corrupt / empty output) re-runs transcription on the EQ'd
    stem and whole-set replaces the kick events; non-kick events are
    untouched. Pass ``False`` to disable the EQ fallback entirely.
    Stock upstream behaviour is ``lfer_min=0.32`` with
    ``eq_preprocessing=False``.
    """

    lfer_min: float = DEFAULT_KICK_LFER_MIN
    peak_freq_min_hz: float = UPSTREAM_KICK_FREQ_MIN_HZ
    peak_freq_max_hz: float = UPSTREAM_KICK_FREQ_MAX_HZ
    eq_preprocessing: bool = True

    def __post_init__(self) -> None:
        if not 0.0 <= self.lfer_min <= 1.0:
            raise ValueError(f"lfer_min must be within [0, 1], got {self.lfer_min}")
        if not 0.0 < self.peak_freq_min_hz < self.peak_freq_max_hz:
            raise ValueError(
                "peak frequency range must satisfy 0 < min < max, got "
                f"({self.peak_freq_min_hz}, {self.peak_freq_max_hz})"
            )
        if not isinstance(self.eq_preprocessing, bool):
            raise TypeError(
                f"eq_preprocessing must be a bool, got {self.eq_preprocessing!r}"
            )

    @property
    def is_upstream_default(self) -> bool:
        return (
            self.lfer_min == UPSTREAM_KICK_LFER_MIN
            and self.peak_freq_min_hz == UPSTREAM_KICK_FREQ_MIN_HZ
            and self.peak_freq_max_hz == UPSTREAM_KICK_FREQ_MAX_HZ
        )


# Module attributes the upstream classifier reads as globals at call time.
# `classify_events` does `from ...constants import KICK_LFER_MIN, ...`, so
# patching the constants module alone would NOT change its behaviour; the
# bindings live on `drumscript.drum_classifier.classify` itself.
_KICK_THRESHOLD_ATTRS = (
    ("KICK_LFER_MIN", "lfer_min"),
    ("KICK_FREQ_MIN", "peak_freq_min_hz"),
    ("KICK_FREQ_MAX", "peak_freq_max_hz"),
)


@contextmanager
def _override_kick_thresholds(
    config: KickClassificationConfig,
) -> Iterator[None]:
    """Temporarily set upstream kick thresholds; always restore them.

    A no-op when the config equals the stock upstream rule, so explicitly
    requesting upstream behaviour never depends on upstream module internals.
    Any other config fails closed if the installed DrumScript revision does
    not expose the expected attributes, instead of silently running with the
    stock gate.
    """
    if config.is_upstream_default:
        yield
        return
    try:
        classify_module = importlib.import_module("drumscript.drum_classifier.classify")
    except ImportError as exc:
        raise EngineUnavailableError(
            "cannot apply kick threshold override: drumscript.drum_classifier.classify "
            "is not importable"
        ) from exc
    missing = [attr for attr, _ in _KICK_THRESHOLD_ATTRS if not hasattr(classify_module, attr)]
    if missing:
        raise EngineUnavailableError(
            "cannot apply kick threshold override: installed DrumScript does not "
            f"expose {', '.join(missing)}; refusing to run with unapplied config"
        )
    originals = {attr: getattr(classify_module, attr) for attr, _ in _KICK_THRESHOLD_ATTRS}
    try:
        for attr, field in _KICK_THRESHOLD_ATTRS:
            setattr(classify_module, attr, getattr(config, field))
        yield
    finally:
        for attr, value in originals.items():
            setattr(classify_module, attr, value)


def _rbj_lowshelf_coefficients(
    freq_hz: float, sample_rate_hz: float, gain_db: float
) -> tuple[object, object]:
    """RBJ cookbook low-shelf biquad (b, a), Q=1.0.

    Parameter-identical to the experiment harness: ``alpha =
    sin(w0) / (2 * Q)`` with Q=1.0. Coefficients are computed with
    plain ``math`` so they match the harness's formula exactly.
    """
    import math

    amplitude = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * freq_hz / sample_rate_hz
    alpha = math.sin(w0) / 2.0
    cos = math.cos(w0)
    sqrt_a = math.sqrt(amplitude)
    b0 = amplitude * ((amplitude + 1) - (amplitude - 1) * cos + 2 * sqrt_a * alpha)
    b1 = 2 * amplitude * ((amplitude - 1) - (amplitude + 1) * cos)
    b2 = amplitude * ((amplitude + 1) - (amplitude - 1) * cos - 2 * sqrt_a * alpha)
    a0 = (amplitude + 1) + (amplitude - 1) * cos + 2 * sqrt_a * alpha
    a1 = -2 * ((amplitude - 1) + (amplitude + 1) * cos)
    a2 = (amplitude + 1) + (amplitude - 1) * cos - 2 * sqrt_a * alpha
    return (
        [b0 / a0, b1 / a0, b2 / a0],
        [1.0, a1 / a0, a2 / a0],
    )


def _apply_kick_eq(audio: object, sample_rate_hz: float) -> object:
    """Apply the adopted kick EQ curve to a mono waveform.

    2nd-order Butterworth high-pass at 30 Hz, then an RBJ low-shelf
    +6 dB below 120 Hz, both causal ``sosfilt`` — the same form and
    parameters as the experiment harness. Input is converted to float64,
    output is float32, matching the harness. Raises
    :class:`EngineUnavailableError` if scipy is not installed or the
    signal is not mono, instead of silently returning unfiltered audio.
    """
    try:
        numpy = importlib.import_module("numpy")
        scipy_signal = importlib.import_module("scipy.signal")
    except ImportError as exc:
        raise EngineUnavailableError(
            "kick EQ preprocessing requires scipy, which is not installed "
            "in this worker; install the engine runtime"
        ) from exc
    data = numpy.asarray(audio, dtype=numpy.float64)
    if data.ndim != 1:
        raise EngineUnavailableError(
            f"kick EQ preprocessing expects mono audio, got shape {data.shape}"
        )
    if data.size == 0:
        return numpy.asarray(audio, dtype=numpy.float32)
    sos_hp = scipy_signal.butter(
        2, EQ_HIGHPASS_HZ, btype="highpass", fs=sample_rate_hz, output="sos"
    )
    filtered = scipy_signal.sosfilt(sos_hp, data)
    b, a = _rbj_lowshelf_coefficients(
        EQ_LOWSHELF_FREQ_HZ, sample_rate_hz, EQ_LOWSHELF_GAIN_DB
    )
    filtered = scipy_signal.sosfilt(scipy_signal.tf2sos(b, a), filtered)
    return numpy.asarray(filtered, dtype=numpy.float32)


def _extract_drum_stem(audio_path: Path, work_dir: Path) -> Path:
    """Run Demucs on the RAW mix and return the separated drums stem.

    Separation runs inside ``work_dir`` (``work_dir/htdemucs/<stem>/``),
    so nothing is written to the worker's current directory — the old
    ``transcribe(full_song=True)`` path called ``extract_drum_stem`` with
    no output directory, which dumped ``htdemucs/`` into the CWD.
    The un-EQ'd bass stem is left alongside the drums stem
    (``<same dir>/bass.wav``) for future rules; Phase 1 measured the
    bass-flux kick channel and rolled it back, so nothing reads it yet.
    Fail-closed: a missing upstream splitter interface or a missing
    drums stem raises :class:`EngineUnavailableError` / ``EngineOutputError``
    instead of silently transcribing the mix.
    """
    try:
        splitter_module = importlib.import_module("drumscript.audio_processor.stem_splitter")
        extract_drum_stem = splitter_module.extract_drum_stem
    except (ImportError, AttributeError) as exc:
        raise EngineUnavailableError(
            "stem separation requires drumscript.audio_processor.stem_splitter, "
            "which is not available in this worker; install the engine runtime"
        ) from exc
    try:
        drums_stem = Path(extract_drum_stem(str(audio_path), output_dir=str(work_dir)))
    except (TypeError, ValueError, OSError) as exc:
        raise EngineOutputError(
            f"Demucs stem separation failed for {audio_path.name}: {exc}"
        ) from exc
    if not drums_stem.is_file() or drums_stem.stat().st_size == 0:
        raise EngineOutputError(f"Demucs produced no usable drums stem for {audio_path.name}")
    return drums_stem


def apply_crash_decay_suppression(
    performance: DrumPerformance,
    *,
    window_seconds: float = CRASH_DECAY_WINDOW_SECONDS,
) -> DrumPerformance:
    """Drop crash hits that re-trigger inside a kept crash's decay window.

    Measured (Phase 1, 2026-11-16, 6 real tracks): the crash rule fires
    on sustained high-frequency energy, so one real crash produces a
    chain of candidates — electronic 247 crash labels for 8 reference
    crashes, rock 48 for 4. A plain 1.5 s lockout (keep the first crash,
    drop later crash labels within the window) cuts electronic 247 -> 41
    and rock 48 -> 9, and lifts app-path F1 on both tracks (electronic
    0.361 -> 0.379, rock 0.329 -> 0.334, direction only vs circular
    first-pass references). Non-crash events are untouched, and a crash
    that is an onset's only label removes that onset entirely (it was a
    false trigger, not a hit).

    The plan's "new HF attack" test for candidates inside the window was
    measured and NOT used: neither absolute HF flux nor the relative HF
    attack ratio separates first-in-chain from later candidates
    (electronic medians 1.75 vs 1.51; jazz/latin inverted), so the window
    itself is the mechanism. A crash exactly ``window_seconds`` after a
    kept crash is dropped (the window is inclusive).
    """
    if window_seconds <= 0:
        raise ValueError(f"window_seconds must be positive, got {window_seconds}")
    kept: list = []
    last_crash_time: float | None = None
    for event in sorted(performance.events, key=lambda e: e.time_seconds):
        if event.instrument is DrumInstrument.CRASH:
            if (
                last_crash_time is not None
                and event.time_seconds - last_crash_time <= window_seconds
            ):
                continue
            last_crash_time = event.time_seconds
        kept.append(event)
    return performance.model_copy(update={"events": kept})


def apply_adtof_kick_lane(
    performance: DrumPerformance,
    mix_path: Path,
    drums_stem: Path,
    *,
    predict_fn=None,
    verify_fn=None,
) -> DrumPerformance:
    """Replace the kick lane with ADTOF step400 + render verifier (Phase 0b).

    ADTOF runs on the raw mix; the verifier runs on the separated drums
    stem. Kept kicks become model events; suppressed kicks move to
    ``suppressed_events`` (restorable, excluded from score/exports).
    Manually corrected kicks are never suppressed. Any failure (weights
    missing, verifier skip) falls back to the DrumScript kick lane
    unchanged and records the reason in ``verifier_status``.

    The Rust kick-lane binary (``drum-transcribe kick-lane``, proven
    event-identical to the Python lane on the frozen MDB inputs) is tried
    first when installed; any Rust-side failure falls back to the Python
    lane with the reason recorded in ``verifier_status``.
    """
    manual_kicks = [
        e
        for e in performance.events
        if e.instrument is DrumInstrument.KICK and e.manually_corrected
    ]
    rust_note: str | None = None
    try:
        kept, suppressed, rust_status = _run_rust_kick_lane(mix_path, drums_stem)
    except _RustKickUnavailable as exc:
        rust_note = f"rust kick-lane unavailable ({exc}); python path used"
    else:
        if not kept and not suppressed:
            rust_note = (
                "rust kick-lane unavailable (empty kick lane output); "
                "python path used"
            )
        elif rust_status.startswith("skipped"):
            rust_note = (
                f"rust kick-lane unavailable (rust verifier {rust_status}); "
                "python path used"
            )
        else:
            return _merge_kick_lane(
                performance, manual_kicks, kept, suppressed, f"rust: {rust_status}"
            )
    if predict_fn is None or verify_fn is None:
        from .adtof_kick import predict_kick
        from .kick_verifier import verify_kicks

        predict_fn = predict_fn or predict_kick
        verify_fn = verify_fn or verify_kicks
    def _with_rust_note(status: str) -> str:
        return f"{status}; {rust_note}" if rust_note else status

    try:
        adtof = predict_fn(mix_path)
        protected = [(e.time_seconds, e.confidence or 1.0) for e in manual_kicks]
        result = verify_fn(drums_stem, adtof.kicks, adtof.onsets, protected)
    except Exception as exc:  # noqa: BLE001 - any technical failure falls back
        # A v1.1: exception/timeout/missing/corrupt/empty are technical
        # failures; the caller decides on the EQ fallback from the status.
        detail = (
            str(exc)
            if isinstance(exc, (OSError, RuntimeError))
            else f"{type(exc).__name__}: {exc}"
        )
        return performance.model_copy(
            update={"verifier_status": _with_rust_note(f"fallback: {detail}")}
        )
    if result.status.startswith("skipped"):
        return performance.model_copy(
            update={"verifier_status": _with_rust_note(f"fallback: {result.status}")}
        )
    if not result.kept and not result.suppressed:
        return performance.model_copy(
            update={
                "verifier_status": _with_rust_note(
                    "fallback: empty kick lane output"
                )
            }
        )
    return _merge_kick_lane(
        performance,
        manual_kicks,
        result.kept,
        result.suppressed,
        _with_rust_note(result.status),
    )


def _merge_kick_lane(
    performance: DrumPerformance,
    manual_kicks: list,
    kept: list,
    suppressed: list,
    status: str,
) -> DrumPerformance:
    """Build the merged performance from scored kept/suppressed kicks.

    Shared by the Rust and Python lanes so both produce identical event
    records: kept kicks become model events, manually corrected kicks
    keep their original records (and win over a model kick at the same
    time), suppressed kicks move to ``suppressed_events``.
    """
    non_kick = [
        e for e in performance.events if e.instrument is not DrumInstrument.KICK
    ]
    kept_events = [
        DrumEvent(
            time_seconds=s.time_seconds,
            instrument=DrumInstrument.KICK,
            confidence=min(1.0, max(0.0, s.prob)),
            verifier_score=s.score,
        )
        for s in kept
    ]
    # Manually corrected kicks keep their original event records.
    manual_times = {round(e.time_seconds, 6) for e in manual_kicks}
    kept_events = [
        e for e in kept_events if round(e.time_seconds, 6) not in manual_times
    ] + manual_kicks
    suppressed_events = [
        DrumEvent(
            time_seconds=s.time_seconds,
            instrument=DrumInstrument.KICK,
            confidence=min(1.0, max(0.0, s.prob)),
            verifier_score=s.score,
        )
        for s in suppressed
    ]
    events = sorted(non_kick + kept_events, key=lambda e: e.time_seconds)
    return performance.model_copy(
        update={
            "events": events,
            "suppressed_events": suppressed_events,
            "verifier_status": status,
        }
    )


class _RustKickUnavailable(RuntimeError):
    """The Rust kick-lane binary cannot serve this run; use the Python lane."""


RUST_KICK_BIN_ENV_VAR = "DRUMAI_RUST_KICK_BIN"
RUST_KICK_MODEL_ENV_VAR = "DRUMAI_ADTOF_ONNX"
RUST_KICK_TIMEOUT_SECONDS = 600


def _resolve_rust_kick_paths() -> tuple[Path, Path]:
    """Resolve (binary, onnx model) for the Rust kick lane or raise."""
    import os

    backend_dir = Path(__file__).resolve().parent.parent
    bin_candidate = os.environ.get(RUST_KICK_BIN_ENV_VAR) or (
        backend_dir / "bin" / "drum-transcribe"
    )
    binary = Path(bin_candidate)
    if not binary.is_file():
        raise _RustKickUnavailable(f"binary not found at {binary}")
    model_candidate = os.environ.get(RUST_KICK_MODEL_ENV_VAR) or (
        backend_dir / "models" / "adtof_step400.onnx"
    )
    model = Path(model_candidate)
    if not model.is_file():
        raise _RustKickUnavailable(f"model not found at {model}")
    return binary, model


def _run_rust_kick_lane(
    mix_path: Path, drums_stem: Path
) -> tuple[list, list, str]:
    """Run ``drum-transcribe kick-lane``; return (kept, suppressed, status).

    Kept/suppressed are ``kick_verifier.ScoredKick`` lists. Manual kicks
    are not passed to Rust (it runs its own inference); the caller merges
    them back exactly as the Python lane does. Any failure — missing
    binary/model, nonzero exit, timeout, invalid JSON — raises
    :class:`_RustKickUnavailable` with the reason.
    """
    from .kick_verifier import ScoredKick

    binary, model = _resolve_rust_kick_paths()
    with tempfile.TemporaryDirectory(prefix="drumai-rust-kick-") as temp:
        out_path = Path(temp) / "kick-lane.json"
        try:
            proc = subprocess.run(
                [
                    str(binary),
                    "kick-lane",
                    "--mix", str(mix_path),
                    "--stem", str(drums_stem),
                    "--model", str(model),
                    "--out", str(out_path),
                ],
                capture_output=True,
                text=True,
                timeout=RUST_KICK_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise _RustKickUnavailable(
                f"timed out after {RUST_KICK_TIMEOUT_SECONDS}s"
            ) from None
        except OSError as exc:
            raise _RustKickUnavailable(f"cannot execute binary: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            tail = detail[-1] if detail else "no output"
            raise _RustKickUnavailable(f"exit {proc.returncode}: {tail}")
        try:
            doc = json.loads(out_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise _RustKickUnavailable(f"invalid output JSON: {exc}") from exc

    def _parse_scored(value: object, field: str) -> list:
        if not isinstance(value, list):
            raise _RustKickUnavailable(f"invalid output JSON: {field} is not a list")
        scored = []
        for item in value:
            try:
                t = float(item["t"])
                prob = float(item["prob"])
                score = float(item["score"])
            except (KeyError, TypeError, ValueError) as exc:
                raise _RustKickUnavailable(
                    f"invalid output JSON: bad {field} entry {item!r}"
                ) from exc
            if t < 0 or not (math.isfinite(t) and math.isfinite(prob) and math.isfinite(score)):
                raise _RustKickUnavailable(
                    f"invalid output JSON: non-finite {field} entry {item!r}"
                )
            scored.append(ScoredKick(time_seconds=t, prob=prob, score=score))
        return scored

    if not isinstance(doc, dict) or not isinstance(doc.get("status"), str):
        raise _RustKickUnavailable("invalid output JSON: missing status string")
    kept = _parse_scored(doc.get("kept"), "kept")
    suppressed = _parse_scored(doc.get("suppressed"), "suppressed")
    return kept, suppressed, doc["status"]


def _prepare_eq_audio(audio_path: Path, work_dir: Path) -> Path:
    """Load audio at the DrumScript sample rate, apply the kick EQ curve,
    and write an EQ'd WAV for :func:`transcribe`.

    The input is the separated drums stem (Phase 1 reorder), not the mix:
    the EQ is applied after Demucs, never before it. Output is
    ``drums-eq.wav`` in ``work_dir``.

    Fail-closed: a missing or changed upstream loader/constants interface
    raises :class:`EngineUnavailableError` instead of silently
    transcribing the un-EQ'd file. An empty input is returned unchanged
    (there is nothing to filter; downstream handling is unchanged).
    """
    try:
        loader_module = importlib.import_module("drumscript.audio_processor.audio_loader")
        constants_module = importlib.import_module("drumscript.notation_generator.constants")
        scipy_wavfile = importlib.import_module("scipy.io.wavfile")
    except ImportError as exc:
        raise EngineUnavailableError(
            "kick EQ preprocessing requires drumscript and scipy, which are "
            "not installed in this worker; install the engine runtime"
        ) from exc
    try:
        sample_rate = int(constants_module.SAMPLE_RATE)
        load_audio = loader_module.load_audio
    except (AttributeError, TypeError, ValueError) as exc:
        raise EngineUnavailableError(
            "kick EQ preprocessing cannot use the installed DrumScript: "
            "audio loader interface changed"
        ) from exc
    if sample_rate <= 0:
        raise EngineUnavailableError(
            f"kick EQ preprocessing got an invalid DrumScript sample rate: {sample_rate}"
        )
    try:
        audio, loaded_sr = load_audio(str(audio_path), sr=sample_rate)
    except (ImportError, AttributeError, TypeError) as exc:
        raise EngineUnavailableError(
            "kick EQ preprocessing cannot load audio with the installed "
            "DrumScript: audio loader interface changed"
        ) from exc
    size = getattr(audio, "size", None)
    if size is None:
        raise EngineUnavailableError(
            "kick EQ preprocessing cannot use the installed DrumScript: "
            "audio loader returned an unexpected type"
        )
    if size == 0:
        return audio_path
    eq_audio = _apply_kick_eq(audio, float(loaded_sr))
    eq_path = work_dir / "drums-eq.wav"
    scipy_wavfile.write(str(eq_path), int(loaded_sr), eq_audio)
    return eq_path


def audio_duration_seconds(audio_path: Path) -> float:
    """Read the source duration with ffprobe; fail closed if unavailable."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise EngineUnavailableError(
            "ffprobe is required for analysis; install FFmpeg in the API worker image"
        )
    result = subprocess.run(
        [
            ffprobe,
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "json",
            str(audio_path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    try:
        duration = float(json.loads(result.stdout)["format"]["duration"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise EngineOutputError("ffprobe did not return a valid audio duration") from exc
    if duration <= 0:
        raise EngineOutputError("source audio duration must be positive")
    return duration


def _kick_lane_technical_failure(verifier_status: str) -> bool:
    """True only for technical kick-lane failure (A v1.1 trigger rule).

    Technical = exception / timeout / missing / corrupt / empty output,
    recorded by :func:`apply_adtof_kick_lane` as ``fallback: <reason>``.
    A verifier ``skipped`` (insufficient donors) is a data condition, not
    a technical failure, and never triggers the EQ fallback; neither do
    low confidence or low kick counts on an applied lane.
    """
    if not verifier_status.startswith("fallback:"):
        return False
    reason = verifier_status[len("fallback:"):].strip()
    return not reason.startswith("skipped")


def _replace_kicks_whole_set(
    performance: DrumPerformance,
    eq_performance: DrumPerformance,
    *,
    reason: str,
) -> DrumPerformance:
    """Whole-set kick replacement from the EQ path (A v1.1).

    Single authoritative kick source: every model kick is dropped and the
    EQ path's kicks take their place — no per-event fusion. Non-kick
    events are the identical records from ``performance`` (invariant);
    manually corrected kicks are preserved and win over an EQ kick at
    the same instant. Status is marked ``eq_fallback``.
    """
    non_kick = [
        e for e in performance.events if e.instrument is not DrumInstrument.KICK
    ]
    manual_kicks = [
        e
        for e in performance.events
        if e.instrument is DrumInstrument.KICK and e.manually_corrected
    ]
    manual_times = {round(e.time_seconds, 6) for e in manual_kicks}
    eq_kicks = [
        e
        for e in eq_performance.events
        if e.instrument is DrumInstrument.KICK
        and round(e.time_seconds, 6) not in manual_times
    ]
    events = sorted(non_kick + manual_kicks + eq_kicks, key=lambda e: e.time_seconds)
    merged = performance.model_copy(
        update={
            "events": events,
            "suppressed_events": [],
            "verifier_status": (
                f"eq_fallback: {reason}; kick lane replaced whole-set "
                f"from EQ path ({len(eq_kicks)} kicks)"
            ),
        }
    )
    # Invariant: non-kick events identical before/after replacement.
    assert [
        e for e in merged.events if e.instrument is not DrumInstrument.KICK
    ] == non_kick
    return merged


class DrumScriptEngine:
    """Run a full-song DrumScript transcription and normalize its MIDI output.

    ``kick_config`` overrides the upstream kick classification gate for this
    engine instance only (module attributes are restored after each call).
    The default applies the measured ``lfer_min=0.10`` gate; pass an
    explicit upstream config for stock DrumScript behaviour.

    Pipeline (Phase 1, 2026-11-16; dual-path A v1.1, 2026-12-27): Demucs
    runs on the raw mix and ``transcribe`` runs on the RAW drums stem
    with ``full_song=False`` (no second separation, no ``htdemucs/``
    dump in the worker directory). The kick EQ no longer feeds the
    primary transcription — Georgy Porgy A/B showed it costs ~40 snares
    and most open hats/crashes while final kicks come from the ADTOF
    lane anyway. Only a technical kick-lane failure re-runs
    ``transcribe`` on the EQ'd stem and whole-set replaces kicks
    (``eq_fallback`` status; non-kick events identical). Crash decay
    suppression is applied to the canonical performance before the
    output MIDI is written from it.
    No bass-stem kick channel and no one-label rule are applied — both
    were measured and rolled back (see the Phase 1 comment above
    ``CRASH_DECAY_WINDOW_SECONDS``).

    ``beat_this_checkpoint`` enables the Beat This! tempo correction: the
    stock tempogram tempo is replaced with the fused Beat This! tempo
    (see ``app.beat_this_tempo``). Pass an explicit checkpoint path, or
    set ``BEAT_THIS_CHECKPOINT``; when neither is available the stock
    tempo is kept unchanged.
    """

    def __init__(
        self,
        kick_config: KickClassificationConfig | None = None,
        beat_this_checkpoint: Path | str | None = None,
    ) -> None:
        self.kick_config = kick_config or KickClassificationConfig()
        self.beat_this_checkpoint = resolve_checkpoint(beat_this_checkpoint)

    def analyze(self, audio_path: Path, output_dir: Path) -> tuple[DrumPerformance, Path]:
        audio_path = audio_path.resolve()
        if not audio_path.is_file():
            raise FileNotFoundError(audio_path)
        try:
            engine = importlib.import_module("drumscript")
        except ImportError as exc:
            raise EngineUnavailableError(
                "DrumScript is not installed in this API worker; install the engine runtime"
            ) from exc

        output_dir.mkdir(parents=True, exist_ok=True)
        duration = audio_duration_seconds(audio_path)
        with tempfile.TemporaryDirectory(prefix="drumai-transcribe-") as temp:
            work_dir = Path(temp)
            isolated_audio = work_dir / f"source{audio_path.suffix.lower()}"
            shutil.copy2(audio_path, isolated_audio)
            # Phase 1 reorder: Demucs runs on the RAW mix (the EQ no
            # longer goes into separation), then the EQ is applied only
            # to the separated drums stem, and transcribe runs on that
            # stem with full_song=False. The old full_song=True call let
            # transcribe run Demucs itself with no output directory,
            # which dumped htdemucs/ into the worker's CWD.
            drums_stem = _extract_drum_stem(isolated_audio, work_dir)

            raw_onsets: list[tuple[float, float]] = []

            def transcribe_performance(
                audio: Path, out_name: str, *, capture_onsets: bool = False
            ) -> DrumPerformance:
                with _override_kick_thresholds(self.kick_config):
                    # verbose=True exposes the raw pre-quantization
                    # onsets; tempo grid refinement must fit those,
                    # never the snapped MIDI event times.
                    result = engine.transcribe(
                        str(audio),
                        full_song=False,
                        midi_only=True,
                        verbose=True,
                        output_dir=str(work_dir / out_name),
                    )
                if capture_onsets and isinstance(result, dict):
                    for onset in result.get("onsets") or []:
                        try:
                            raw_onsets.append((float(onset), 1.0))
                        except (TypeError, ValueError):
                            continue
                if not isinstance(result, dict) or not result.get("midi_path"):
                    keys = sorted(result) if isinstance(result, dict) else []
                    raise EngineOutputError(
                        f"DrumScript returned no MIDI path (result keys: {keys})"
                    )
                reported_path = Path(result["midi_path"])
                candidates = [reported_path]
                if not reported_path.is_absolute():
                    candidates.extend(
                        [
                            work_dir / reported_path,
                            work_dir / out_name / reported_path,
                            isolated_audio.parent / reported_path,
                        ]
                    )
                midi_source = next(
                    (path for path in candidates if path.is_file()), None
                )
                if midi_source is None or midi_source.stat().st_size == 0:
                    raise EngineOutputError(
                        "DrumScript MIDI output is missing or empty"
                    )
                performance = midi_to_performance(midi_source)
                if not performance.events:
                    raise EngineOutputError(
                        "DrumScript MIDI contains no GM percussion events "
                        "on channel 10"
                    )
                return performance

            # A v1.1: primary transcription eats the raw stem (EQ off).
            normalized = transcribe_performance(
                drums_stem, "transcribe_out", capture_onsets=True
            )
            # Phase 1 rule: crash decay suppression on the canonical
            # performance (see apply_crash_decay_suppression). The output
            # MIDI is written from this performance, not from the
            # upstream file, so suppressed crashes do not leak back in.
            normalized = apply_crash_decay_suppression(normalized)
            # Phase 0b: kick lane from ADTOF step400 on the raw mix +
            # render verifier on the separated stem.
            normalized = apply_adtof_kick_lane(normalized, isolated_audio, drums_stem)
            # A v1.1 EQ fallback: ONLY a technical kick-lane failure
            # (exception/timeout/missing/corrupt/empty) re-runs
            # transcription on the EQ'd stem and whole-set replaces the
            # kick events; non-kick events stay identical. Low
            # confidence, low counts and verifier-skipped never trigger.
            # An EQ-path failure keeps the raw performance and records
            # eq_fallback_failed instead of losing the analysis.
            if self.kick_config.eq_preprocessing and _kick_lane_technical_failure(
                normalized.verifier_status
            ):
                reason = normalized.verifier_status
                try:
                    eq_audio = _prepare_eq_audio(drums_stem, work_dir)
                    eq_performance = transcribe_performance(
                        eq_audio, "transcribe_eq_out"
                    )
                except Exception as exc:  # noqa: BLE001 - keep raw result
                    normalized = normalized.model_copy(
                        update={
                            "verifier_status": (
                                f"{reason}; eq_fallback_failed: "
                                f"{type(exc).__name__}: {exc}"
                            )
                        }
                    )
                else:
                    normalized = _replace_kicks_whole_set(
                        normalized, eq_performance, reason=reason
                    )
            # Tempo correction runs on the original audio (pre-EQ) inside
            # the temp dir. Without a Beat This! checkpoint this is a
            # no-op: the stock tempo map is returned unchanged.
            tempo_map, _tempo_source = correct_tempo_map(
                normalized.tempo_map, isolated_audio, self.beat_this_checkpoint
            )
            # Grid refinement around the coarse tempo (+/-3%): the
            # tempogram bins cannot represent e.g. 98 BPM (nearest bin
            # 99.38), biasing tempo and drifting the quantization grid.
            # Gate failure keeps the coarse tempo, flagged in
            # tempo_status. See app.tempo_refine.
            tempo_map, tempo_status = refine_tempo_map(tempo_map, raw_onsets)
            normalized = normalized.model_copy(
                update={"tempo_map": tempo_map, "tempo_status": tempo_status}
            )
            event_end = max(event.time_seconds for event in normalized.events)
            tempo_end = max(change.time_seconds for change in normalized.tempo_map)
            performance = normalized.model_copy(
                update={
                    "duration_seconds": max(duration, event_end + 0.001, tempo_end + 0.001),
                }
            )
            # The on-disk MIDI is written from the canonical performance
            # under the (possibly corrected) tempo map: a verbatim copy
            # of the upstream file would keep DrumScript's own set_tempo
            # (e.g. rock 69.8 vs the corrected 142.9), so a DAW's bar
            # grid would be off by 2x, and it would keep crashes the
            # decay suppression removed. With no tempo correction the
            # write is a round-trip under the stock tempo, so note times
            # are unchanged.
            midi_destination = output_dir / "performance.mid"
            performance_to_midi(performance, midi_destination)
            # Cymbal shadow mode (opt-in, DRUMAI_CYMBAL_SHADOW=1): runs
            # the Cedar-teacher classifier on the drums stem and logs
            # JSONL only. Never alters performance/exports; failures
            # are swallowed inside run_shadow.
            from .cymbal_shadow import run_shadow, shadow_enabled

            if shadow_enabled():
                run_shadow(
                    drums_stem,
                    [t for t, _ in raw_onsets],
                    performance,
                    output_dir,
                )

        return performance, midi_destination
