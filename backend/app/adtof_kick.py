"""ADTOF step400 kick inference for the kick lane (Phase 0b).

Clean-room implementation of the Frame_RNN architecture the frozen
step400 weights were trained with (2 CNN blocks, 3 bidirectional GRU
layers, 5-class sigmoid head). Architecture shapes and preprocessing
parameters are the compatibility facts the weights require; the code
here is original to this repository.

The model runs on the RAW mix. The render verifier (app.kick_verifier)
runs on the separated drums stem; the two inputs must not be swapped
(all validation evidence uses ADTOF-on-mix).

Weights are not bundled (route B, first-run download). Resolution
order: ``DRUMAI_ADTOF_WEIGHTS`` env var, then
``backend/models/adtof_step400.pth``. A missing file raises
:class:`AdtofUnavailableError`; the caller falls back to the
DrumScript kick lane.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

SAMPLE_RATE = 44100
FPS = 100
FRAME_SIZE = 2048
HOP_LENGTH = 441  # SAMPLE_RATE / FPS
BANDS_PER_OCTAVE = 12
FMIN_HZ = 20.0
FMAX_HZ = 20000.0

# Class order of the 5-class head: kick, snare, tom, hihat, cymbal.
CLASS_NAMES = ("kick", "snare", "tom", "hihat", "cymbal")
KICK_CLASS_INDEX = 0
# Frozen per-class peak-picking thresholds (validated operating point;
# do not tune without re-running the verifier evidence chain).
CLASS_THRESHOLDS = (0.22, 0.24, 0.32, 0.22, 0.30)

WEIGHTS_ENV_VAR = "DRUMAI_ADTOF_WEIGHTS"
DEFAULT_WEIGHTS_PATH = Path(__file__).resolve().parent.parent / "models" / "adtof_step400.pth"


class AdtofUnavailableError(RuntimeError):
    """Raised when ADTOF weights or its runtime are unavailable."""


@dataclass
class AdtofResult:
    """Kick predictions with probabilities plus all-class onset times."""

    kicks: list[tuple[float, float]] = field(default_factory=list)
    onsets: dict[str, list[float]] = field(default_factory=dict)


def resolve_weights_path(explicit: Path | str | None = None) -> Path:
    """Return the step400 weights path or raise with download guidance."""
    candidate = explicit or os.environ.get(WEIGHTS_ENV_VAR) or DEFAULT_WEIGHTS_PATH
    path = Path(candidate)
    if not path.is_file():
        raise AdtofUnavailableError(
            f"ADTOF step400 weights not found at {path}; the weights are "
            "fetched by the first-run download step (set "
            f"{WEIGHTS_ENV_VAR} to override the location)"
        )
    return path


def _log_filterbank():
    """Triangular log-frequency filterbank (84 bands at the frozen params)."""
    import numpy as np

    factor = 2.0 ** (1.0 / BANDS_PER_OCTAVE)
    targets = []
    freq = FMIN_HZ
    while freq <= FMAX_HZ * (1.0 + 1e-12):
        targets.append(freq)
        freq *= factor
    fft_freqs = np.fft.fftfreq(FRAME_SIZE, 1.0 / SAMPLE_RATE)[: FRAME_SIZE // 2]
    bins: list[int] = []
    for target in targets:
        nearest = int(np.argmin(np.abs(fft_freqs - target)))
        if not bins or nearest > bins[-1]:
            bins.append(nearest)
    n_fft_bins = len(fft_freqs)
    bank = np.zeros((len(bins) - 2, n_fft_bins), dtype=np.float32)
    for i in range(len(bins) - 2):
        left, center, right = bins[i], bins[i + 1], bins[i + 2]
        if right - left < 2:
            if 0 <= left < n_fft_bins:
                bank[i, left] = 1.0
            continue
        for b in range(left, center):
            bank[i, b] = (b - left) / float(center - left)
        if 0 <= center < n_fft_bins:
            bank[i, center] = 1.0
        for b in range(center + 1, min(right, n_fft_bins)):
            bank[i, b] = (right - b) / float(right - center)
    sums = bank.sum(axis=1, keepdims=True)
    sums[sums == 0] = 1.0
    return (bank / sums).astype(np.float32)


def _spectrogram(audio_path: Path):
    """Log-filterbank magnitude spectrogram, shape [frames, bands, 1]."""
    import librosa
    import numpy as np

    audio, _ = librosa.load(str(audio_path), sr=SAMPLE_RATE, mono=True)
    audio = np.asarray(audio, dtype=np.float32)
    stft = librosa.stft(
        audio,
        n_fft=FRAME_SIZE,
        hop_length=HOP_LENGTH,
        window=np.hanning(FRAME_SIZE).astype(np.float32),
        center=True,
        pad_mode="constant",
    )
    magnitude = np.abs(stft)[: FRAME_SIZE // 2, :].astype(np.float32)
    filtered = _log_filterbank() @ magnitude
    filtered = np.log10(1.0 + filtered).astype(np.float32)
    return filtered.T[:, :, np.newaxis]


def _build_model(n_bands: int):
    import torch
    from torch import nn

    class _WidthPool(nn.Module):
        """MaxPool over frequency with TF-'same' ceil output width."""

        def __init__(self) -> None:
            super().__init__()
            self.pool = nn.MaxPool2d(kernel_size=(1, 3), stride=(1, 3))

        def forward(self, x):
            width = x.shape[-1]
            out_w = (width + 2) // 3
            pad = max(0, (out_w - 1) * 3 + 3 - width)
            if pad:
                x = torch.nn.functional.pad(x, (pad // 2, pad - pad // 2, 0, 0))
            return self.pool(x)

    def block(in_ch: int, out_ch: int) -> nn.Sequential:
        return nn.Sequential(
            nn.Conv2d(in_ch, out_ch, kernel_size=3, padding=1),
            nn.ReLU(),
            nn.BatchNorm2d(out_ch, eps=1e-3),
            nn.Conv2d(out_ch, out_ch, kernel_size=3, padding=1),
            nn.ReLU(),
            nn.BatchNorm2d(out_ch, eps=1e-3),
            _WidthPool(),
            nn.Dropout2d(0.3),
        )

    class _FrameRNN(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.cnn_blocks = nn.ModuleList([block(1, 32), block(32, 64)])
            freq = n_bands
            for _ in range(2):
                freq = (freq + 2) // 3
            features = 64 * freq
            self.gru_layers = nn.ModuleList(
                [
                    nn.GRU(features, 60, batch_first=True, bidirectional=True),
                    nn.GRU(120, 60, batch_first=True, bidirectional=True),
                    nn.GRU(120, 60, batch_first=True, bidirectional=True),
                ]
            )
            self.output_layer = nn.Linear(120, len(CLASS_NAMES))

        def forward(self, x):
            # x: [batch, time, bands, 1] -> CNN over (time, bands)
            x = x.permute(0, 3, 1, 2)
            for cnn in self.cnn_blocks:
                x = cnn(x)
            x = x.permute(0, 2, 3, 1)
            x = x.reshape(x.shape[0], x.shape[1], -1)
            for gru in self.gru_layers:
                x, _ = gru(x)
            return self.output_layer(x)

    return _FrameRNN()


def _pick_peaks(activation, threshold: float) -> list[int]:
    """Local-maxima peak picking with moving-average subtraction.

    Frozen operating point: pre/post average windows 0.10 s / 0.01 s,
    local-max window 0.02 s / 0.01 s, combine window 0.02 s at 100 fps.
    """
    import numpy as np

    act = np.asarray(activation, dtype=np.float32).reshape(-1)
    if act.size == 0:
        return []
    pre_avg, post_avg = 10, 1
    kernel = np.ones(pre_avg + 1 + post_avg, dtype=np.float32)
    kernel /= kernel.size
    avg = np.convolve(np.pad(act, (pre_avg, post_avg), mode="edge"), kernel, mode="valid")
    proc = np.maximum(0.0, act - avg.astype(np.float32))
    pre_max, post_max = 2, 1
    padded = np.pad(proc, (pre_max, post_max), mode="edge")
    window_max = np.stack(
        [padded[k : k + len(proc)] for k in range(pre_max + 1 + post_max)], axis=0
    ).max(axis=0)
    peak_idx = np.where((proc >= window_max) & (proc >= threshold))[0]
    if peak_idx.size == 0:
        return []
    combine = 2
    kept: list[int] = []
    group = [int(peak_idx[0])]
    for idx in peak_idx[1:]:
        idx = int(idx)
        if idx - group[-1] <= combine:
            group.append(idx)
        else:
            kept.append(max(group, key=lambda i: proc[i]))
            group = [idx]
    kept.append(max(group, key=lambda i: proc[i]))
    return kept


def predict_kick(
    audio_path: Path | str,
    weights_path: Path | str | None = None,
) -> AdtofResult:
    """Run step400 on the raw mix; return kick (time, prob) + all onsets."""
    try:
        import torch
    except ImportError as exc:
        raise AdtofUnavailableError(
            "ADTOF kick lane requires torch (engine extra), which is not installed"
        ) from exc
    weights = resolve_weights_path(weights_path)
    spec = _spectrogram(Path(audio_path))
    model = _build_model(int(spec.shape[1]))
    checkpoint = torch.load(str(weights), map_location="cpu")
    state = checkpoint.get("model_weights", checkpoint) if isinstance(checkpoint, dict) else checkpoint
    model.load_state_dict(state, strict=True)
    model.eval()
    with torch.no_grad():
        logits = model(torch.from_numpy(spec).float().unsqueeze(0))
        probs = torch.sigmoid(logits).cpu().numpy()[0]
    result = AdtofResult()
    for class_index, name in enumerate(CLASS_NAMES):
        frames = _pick_peaks(probs[:, class_index], CLASS_THRESHOLDS[class_index])
        times = [frame / FPS for frame in frames]
        result.onsets[name] = times
        if class_index == KICK_CLASS_INDEX:
            result.kicks = [
                (t, float(probs[min(max(int(round(t * FPS)), 0), len(probs) - 1), class_index]))
                for t in times
            ]
    return result
