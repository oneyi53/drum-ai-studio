#!/usr/bin/env python3
"""First-run fetch for the ADTOF kick-lane weights (route B).

Downloads the upstream ADTOF base weights, verifies their SHA256, applies
this project's fine-tune delta (adtof_step400_delta.pth, shipped in
backend/models/), and writes backend/models/adtof_step400.pth.

Licensing: ADTOF (Zehren et al.) is distributed under CC BY-NC-SA 4.0.
The base weights are downloaded from upstream at first run and are not
redistributed by this repository. The delta is an adaptation of those
weights and is shared under the same CC BY-NC-SA 4.0 terms; see
THIRD_PARTY_NOTICES.md.
"""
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

MODELS = pathlib.Path(__file__).resolve().parent.parent / "models"


def sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    try:
        import torch
    except ImportError:
        print("PyTorch is required: pip install torch", file=sys.stderr)
        return 1
    MODELS.mkdir(parents=True, exist_ok=True)
    base_path = MODELS / "adtof_base_weights.pth"
    if not base_path.exists() or sha256(base_path) != BASE_SHA256:
        print(f"Downloading ADTOF base weights from {BASE_URL}")
        urllib.request.urlretrieve(BASE_URL, base_path)
    if sha256(base_path) != BASE_SHA256:
        print("Base weights SHA256 mismatch; aborting.", file=sys.stderr)
        return 1
    delta_path = MODELS / "adtof_step400_delta.pth"
    if sha256(delta_path) != DELTA_SHA256:
        print("Delta SHA256 mismatch; aborting.", file=sys.stderr)
        return 1
    base = torch.load(base_path, map_location="cpu")["model_weights"]
    delta = torch.load(delta_path, map_location="cpu")
    merged = dict(base)
    merged.update(delta)
    out = MODELS / "adtof_step400.pth"
    torch.save(merged, out)
    print(f"Wrote {out} ({len(merged)} tensors).")
    print("ADTOF base weights: Zehren et al., CC BY-NC-SA 4.0 (see THIRD_PARTY_NOTICES.md).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
