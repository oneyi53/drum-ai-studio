#!/usr/bin/env python3
"""Build adtof_step400.onnx for the Rust kick-lane binary (route B).

Downloads the upstream ADTOF base weights, verifies their SHA256, applies
this project's fine-tune delta, reconstructs the step400 weights, and
exports an ONNX graph (opset 18, input [batch, time, 84, 1], output
"probabilities" [batch, time, 5]) for drum-transcribe.

The model definition below is this project's clean-room implementation,
mirroring backend/app/adtof_kick.py; no upstream inference code is used.

Licensing: ADTOF (Zehren et al.) is distributed under CC BY-NC-SA 4.0.
The base weights are downloaded from upstream at build time and are not
redistributed by this repository. The delta is an adaptation of those
weights and is shared under the same CC BY-NC-SA 4.0 terms; the exported
ONNX model is likewise an adaptation under CC BY-NC-SA 4.0. See
THIRD_PARTY_NOTICES.md.

Usage:
    python build_adtof_onnx.py --delta <adtof_step400_delta.pth> \
        --out <adtof_step400.onnx> [--base-cache <path>]
"""
import argparse
import hashlib
import pathlib
import sys
import urllib.request

BASE_URL = (
    "https://raw.githubusercontent.com/xavriley/ADTOF-pytorch/main/"
    "data/adtof_frame_rnn_pytorch_weights.pth"
)
BASE_SHA256 = "1bc986e596ec47ba0b44916f87cd4a39f0b2bec23596df3fb5d0e87749217320"
DELTA_SHA256 = "f4325dbd2ca6c0a109c1452b988e504ce4e94f26e78cdbffb17535870c2ddbcf"
N_BANDS = 84
N_CLASSES = 5


def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_model():
    """Clean-room Frame_RNN: 2 CNN blocks, 3 bidirectional GRUs, 5-class head.

    Mirrors backend/app/adtof_kick.py::_build_model. forward() returns
    logits; the export wrapper applies the sigmoid.
    """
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
            freq = N_BANDS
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
            self.output_layer = nn.Linear(120, N_CLASSES)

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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delta", required=True, help="path to adtof_step400_delta.pth")
    parser.add_argument("--out", required=True, help="path to write adtof_step400.onnx")
    parser.add_argument(
        "--base-cache",
        default=None,
        help="where to cache the downloaded base weights "
        "(default: adtof_base_weights.pth next to --out)",
    )
    args = parser.parse_args()

    try:
        import torch
    except ImportError:
        print("PyTorch is required: pip install torch", file=sys.stderr)
        return 1

    delta_path = pathlib.Path(args.delta)
    out_path = pathlib.Path(args.out)
    base_path = (
        pathlib.Path(args.base_cache)
        if args.base_cache
        else out_path.parent / "adtof_base_weights.pth"
    )

    if sha256(delta_path) != DELTA_SHA256:
        print("Delta SHA256 mismatch; aborting.", file=sys.stderr)
        return 1
    if not base_path.exists() or sha256(base_path) != BASE_SHA256:
        print(f"Downloading ADTOF base weights from {BASE_URL}")
        base_path.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(BASE_URL, base_path)
    if sha256(base_path) != BASE_SHA256:
        print("Base weights SHA256 mismatch; aborting.", file=sys.stderr)
        return 1

    base = torch.load(base_path, map_location="cpu")["model_weights"]
    delta = torch.load(delta_path, map_location="cpu")
    merged = dict(base)
    merged.update(delta)
    print(f"Reconstructed step400 weights: {len(merged)} tensors.")

    model = build_model()
    model.load_state_dict(merged, strict=True)
    model.eval()

    class _ProbWrapper(torch.nn.Module):
        """Dynamic-axis-safe forward: sigmoid probabilities out.

        Uses x.size() and reshape(-1) so batch/time are not baked in by
        tracing; the CNN/GRU/head modules are the model's own.
        """

        def __init__(self, inner):
            super().__init__()
            self.inner = inner

        def forward(self, x):
            m = self.inner
            x = x.permute(0, 3, 1, 2)
            for cnn in m.cnn_blocks:
                x = cnn(x)
            x = x.permute(0, 2, 3, 1)
            x = x.reshape(x.size(0), x.size(1), -1)
            for gru in m.gru_layers:
                x, _ = gru(x)
            return torch.sigmoid(m.output_layer(x))

    wrapper = _ProbWrapper(model)
    wrapper.eval()
    dummy = torch.zeros(1, 500, N_BANDS, 1)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(
        wrapper,
        (dummy,),
        str(out_path),
        input_names=["input"],
        output_names=["probabilities"],
        dynamic_axes={"input": {0: "batch", 1: "time"},
                      "probabilities": {0: "batch", 1: "time"}},
        opset_version=18,
        do_constant_folding=True,
        dynamo=False,
    )
    print(f"Wrote {out_path} ({out_path.stat().st_size} bytes).")
    print(f"ONNX SHA256: {sha256(out_path)}")
    print("ADTOF base weights: Zehren et al., CC BY-NC-SA 4.0 (see THIRD_PARTY_NOTICES.md).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
