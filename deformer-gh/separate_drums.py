#!/usr/bin/env python3
"""DeFormer drums-only separation (slot 0), chunked attention/MLP, bf16 autocast.

Based on local .ds-scratch/deformer/separate_s_chunked.py (mathematically
equivalent chunking; only drums slot decoded). Args: weights audio out_wav
Env: ATTN_CHUNK (default 16), THREADS (default cpu_count), BF16 (default 1)
Writes <out>.stats.json and periodic <out>.partial.npz progress checkpoints.
"""
import hashlib, json, os, resource, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(os.environ.get("DEFORMER_CODE", "DeFormer"))))
import numpy as np
import soundfile as sf
import torch
import torch.nn.functional as F
from deformer import load_model
from deformer.model.blocks import PerSlotReadout
from deformer.model.layers import ResidualAttention, ResidualMLP

weights, audio, out = sys.argv[1], sys.argv[2], Path(sys.argv[3])
chunk = int(os.environ.get("ATTN_CHUNK", "16"))
torch.set_num_threads(int(os.environ.get("THREADS", os.cpu_count() or 4)))
use_bf16 = os.environ.get("BF16", "1") == "1"

_orig_attn = ResidualAttention.forward
ResidualAttention.forward = lambda self, x: torch.cat(
    [_orig_attn(self, x[i:i + chunk]) for i in range(0, x.shape[0], chunk)], 0)
_orig_mlp = ResidualMLP.forward
def _mlp_chunk(self, x):
    shape = x.shape
    y = x.reshape(-1, shape[-1])
    return torch.cat([_orig_mlp(self, y[i:i + 65536])
                      for i in range(0, y.shape[0], 65536)], 0).view(shape)
ResidualMLP.forward = _mlp_chunk

def rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024

t0 = time.time()
model = load_model(weights, device="cpu")
model.eval()
print(f"loaded params={sum(p.numel() for p in model.parameters())} "
      f"threads={torch.get_num_threads()} chunk={chunk} bf16={use_bf16} rssMB={rss_mb()}", flush=True)

wav, sr = sf.read(audio, dtype="float32", always_2d=True)
if wav.shape[1] == 1:
    wav = np.repeat(wav, 2, axis=1)
x = torch.from_numpy(wav[:, :2].T.copy())
seg = model.cfg.segment_samples
hop = seg // 2
starts = list(range(0, max(x.shape[1] - seg, 0) + 1, hop))
if not starts or starts[-1] + seg < x.shape[1]:
    starts.append(max(x.shape[1] - seg, 0))
weight = torch.hann_window(seg, periodic=True).clamp_min(1e-2)
acc = torch.zeros(2, x.shape[1])
norm = torch.zeros(x.shape[1])
print(f"audio {x.shape[1] / sr:.1f}s sr={sr} windows={len(starts)}", flush=True)

with torch.inference_mode():
    for i, s in enumerate(starts):
        mix = x[:, s:s + seg].unsqueeze(0)
        if mix.shape[-1] < seg:
            mix = F.pad(mix, (0, seg - mix.shape[-1]))
        pad = model.cfg.stft_padding()
        with torch.autocast("cpu", dtype=torch.bfloat16, enabled=use_bf16):
            spec = model._stft(F.pad(mix, (0, pad)))
            latent, levels = model._encode(spec)
            slots = model.bottleneck(latent)
            y = slots[:, 0].permute(0, 3, 1, 2)  # slot 0 = drums
            for fusion, upsample, (skip, sizes, sizes_in) in zip(
                    model.fusions, model.upsamplers, reversed(levels)):
                y = fusion(y, skip)
                y = (upsample.slots[0](y, sizes, sizes_in)
                     if isinstance(upsample, PerSlotReadout)
                     else upsample(y, sizes, sizes_in))
            drums_win = model._istft(y.float(), 1)[0, 0, :, :seg]
        n = min(seg, x.shape[1] - s)
        acc[:, s:s + n] += drums_win[:, :n] * weight[:n]
        norm[s:s + n] += weight[:n]
        elapsed = time.time() - t0
        eta = elapsed / (i + 1) * (len(starts) - i - 1)
        print(f"{i + 1}/{len(starts)} elapsed={elapsed:.0f}s eta={eta:.0f}s rssMB={rss_mb()}", flush=True)
        if (i + 1) % 20 == 0:
            np.savez_compressed(str(out) + ".partial.npz",
                                acc=acc.numpy(), norm=norm.numpy(), done=i + 1, sr=sr)

drums = (acc / norm.clamp_min(1e-8)).numpy().T
sf.write(str(out), drums, sr, subtype="FLOAT")
stats = {
    "weights": Path(weights).name,
    "audio": Path(audio).name,
    "duration_s": round(x.shape[1] / sr, 3),
    "sample_rate": sr,
    "windows": len(starts),
    "elapsed_s": round(time.time() - t0, 1),
    "peak": float(np.abs(drums).max()),
    "rms": float(np.sqrt((drums ** 2).mean())),
    "wav_sha256": hashlib.sha256(out.read_bytes()).hexdigest(),
}
Path(str(out) + ".stats.json").write_text(json.dumps(stats, indent=1))
print("done", json.dumps(stats), flush=True)
