"""Cymbal shadow mode: run the Cedar-teacher mel classifier alongside
transcription, log its judgments to JSONL, never alter events/exports.

Model: gate (cymbal vs non-cymbal) + 4-class (closed/open/crash/ride)
logistic regression on 3-window mel features, trained on 17 songs with
CedarGroove teacher labels (Georgy/Starlight full songs + 15 MDB songs),
per-class gate thresholds from leave-one-song-out CV. Weights live in
backend/models/cymbal_shadow_v1.npz (local only, gitignored: derived
from a commercial teacher's output, personal use). Inference is pure
numpy + librosa; no sklearn at runtime.

Enable with DRUMAI_CYMBAL_SHADOW=1 (default off). Log path override:
DRUMAI_CYMBAL_SHADOW_LOG; default <output_dir>/cymbal-shadow.jsonl.
Any failure is recorded in the log/status and swallowed: production
output must be identical with shadow on or off.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

MODEL_VERSION = "cymbal-shadow-v1"
DATASET_VERSION = "cedar17-20261229"
NAMES = ["closed", "open", "crash", "ride"]
SR = 22050
HOP = 256
WIN3 = [(-0.020, 0.050), (0.050, 0.150), (0.150, 0.300)]
ENV_ENABLE = "DRUMAI_CYMBAL_SHADOW"
ENV_LOG = "DRUMAI_CYMBAL_SHADOW_LOG"
ENV_MODEL = "DRUMAI_CYMBAL_SHADOW_MODEL"


def shadow_enabled() -> bool:
    return os.environ.get(ENV_ENABLE, "").strip().lower() in ("1", "true", "yes", "on")


def _model_path() -> Path:
    override = os.environ.get(ENV_MODEL)
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "models" / "cymbal_shadow_v1.npz"


def _features(audio_path: Path, times: list[float]):
    import librosa
    import numpy as np
    import soundfile as sf

    y, sr = sf.read(str(audio_path))
    if y.ndim > 1:
        y = y.mean(1)
    if sr != SR:
        y = librosa.resample(y.astype(np.float32), orig_sr=sr, target_sr=SR)
    y = y.astype(np.float32)
    mel = np.log(
        librosa.feature.melspectrogram(
            y=y, sr=SR, n_fft=1024, hop_length=HOP, n_mels=32, fmin=100, fmax=11025
        )
        + 1e-6
    ).T.astype(np.float32)
    cent = np.log(
        librosa.feature.spectral_centroid(y=y, sr=SR, n_fft=1024, hop_length=HOP)[0] + 1
    )
    rms = np.log(librosa.feature.rms(y=y, frame_length=1024, hop_length=HOP)[0] + 1e-6)
    rows = []
    for t in times:
        row = []
        for a, b in WIN3:
            i0 = max(0, int((t + a) * SR / HOP))
            i1 = min(len(mel), max(i0 + 1, int((t + b) * SR / HOP)))
            seg = mel[i0:i1]
            row += list(seg.mean(0)) + list(seg.max(0)) + [cent[i0:i1].mean(), rms[i0:i1].mean()]
        rows.append(row)
    return np.array(rows, dtype=np.float32).reshape(len(times), 198)


def _softmax(z):
    import numpy as np

    z = z - z.max(axis=1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(axis=1, keepdims=True)


def _predict(weights, prefix: str, x):
    import numpy as np

    xs = (x - weights[prefix + "_mean"]) / weights[prefix + "_scale"]
    logits = xs @ weights[prefix + "_coef"].T + weights[prefix + "_intercept"]
    if logits.shape[1] == 1:  # binary logreg: single logit for class 1
        p1 = 1.0 / (1.0 + np.exp(-logits[:, 0]))
        return np.column_stack([1.0 - p1, p1])
    return _softmax(logits)


def dedup_times(times, gap: float = 0.03) -> list[float]:
    out: list[float] = []
    for t in sorted(times):
        if t >= 0 and (not out or t - out[-1] >= gap):
            out.append(float(t))
    return out


def run_shadow(stem_path: Path, onset_times, performance, output_dir: Path) -> dict:
    """Run shadow classifier; append one JSONL record; never raise.

    Returns a status dict. ``performance`` is read only (production
    cymbal counts for agreement stats); nothing is mutated.
    """
    record: dict = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "model_version": MODEL_VERSION,
        "dataset_version": DATASET_VERSION,
        "status": "ok",
    }
    try:
        model_path = _model_path()
        record["model_sha256"] = hashlib.sha256(model_path.read_bytes()).hexdigest()
        import numpy as np

        weights = np.load(model_path)
        candidates = dedup_times([float(t) for t in onset_times])
        record["candidates"] = len(candidates)
        events = []
        if candidates:
            x = _features(Path(stem_path), candidates)
            gate_p = _predict(weights, "gate", x)[:, 1]
            cym_p = _predict(weights, "cym", x)
            labels = cym_p.argmax(axis=1)
            thresholds = weights["thresholds"]
            for t, gp, cp, k in zip(candidates, gate_p, cym_p, labels):
                if gp >= thresholds[k]:
                    events.append(
                        {
                            "t": round(float(t), 4),
                            "label": NAMES[int(k)],
                            "gate_p": round(float(gp), 4),
                            "class_p": round(float(cp[k]), 4),
                        }
                    )
        record["shadow_events"] = events
        record["shadow_counts"] = {
            n: sum(1 for e in events if e["label"] == n) for n in NAMES
        }
        prod = {}
        for e in getattr(performance, "events", []) or []:
            name = getattr(e.instrument, "value", str(e.instrument))
            prod[name] = prod.get(name, 0) + 1
        record["production_counts"] = prod
    except Exception as exc:  # noqa: BLE001 - shadow must never break production
        record["status"] = f"failed: {type(exc).__name__}: {exc}"
    try:
        log_path = Path(os.environ.get(ENV_LOG) or (Path(output_dir) / "cymbal-shadow.jsonl"))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        record["log_path"] = str(log_path)
    except Exception as exc:  # noqa: BLE001
        record["status"] += f"; log_failed: {type(exc).__name__}: {exc}"
    return record
