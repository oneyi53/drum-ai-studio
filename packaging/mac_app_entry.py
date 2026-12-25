"""Entry point for the packaged macOS app (PyInstaller-frozen backend).

Runs the FastAPI backend on 127.0.0.1 and opens the browser at the
same-origin frontend. On first run it also reconstructs the ADTOF
kick-lane weights (route B: download upstream base weights, verify
SHA256, apply the shipped fine-tune delta) into the app data dir, so
the Python fallback path works even if the Rust binary cannot run.
Failure there is non-fatal: the Rust kick-lane is the primary path.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import urllib.request
import webbrowser
from pathlib import Path

BASE_URL = (
    "https://raw.githubusercontent.com/xavriley/ADTOF-pytorch/main/"
    "data/adtof_frame_rnn_pytorch_weights.pth"
)
BASE_SHA256 = "1bc986e596ec47ba0b44916f87cd4a39f0b2bec23596df3fb5d0e87749217320"
DELTA_SHA256 = "f4325dbd2ca6c0a109c1452b988e504ce4e94f26e78cdbffb17535870c2ddbcf"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ensure_adtof_weights() -> None:
    """Reconstruct adtof_step400.pth once (route B first-run download)."""
    weights = os.getenv("DRUMAI_ADTOF_WEIGHTS", "")
    delta = os.getenv("DRUMAI_ADTOF_DELTA", "")
    if not weights or not delta or Path(weights).is_file():
        return
    try:
        import torch

        delta_path = Path(delta)
        if _sha256(delta_path) != DELTA_SHA256:
            print("ADTOF delta SHA256 mismatch; skipping weights setup.")
            return
        out = Path(weights)
        out.parent.mkdir(parents=True, exist_ok=True)
        base_path = out.parent / "adtof_base_weights.pth"
        if not base_path.is_file() or _sha256(base_path) != BASE_SHA256:
            print(f"Downloading ADTOF base weights from {BASE_URL}")
            urllib.request.urlretrieve(BASE_URL, base_path)
        if _sha256(base_path) != BASE_SHA256:
            print("ADTOF base weights SHA256 mismatch; skipping weights setup.")
            return
        merged = dict(torch.load(base_path, map_location="cpu")["model_weights"])
        merged.update(torch.load(delta_path, map_location="cpu"))
        torch.save(merged, out)
        print(f"Wrote {out} ({len(merged)} tensors).")
        print("ADTOF base weights: Zehren et al., CC BY-NC-SA 4.0.")
    except Exception as exc:  # noqa: BLE001 - non-fatal, Rust path is primary
        print(f"ADTOF weights setup skipped: {exc}")


def log_versions() -> None:
    """Print app/engine versions (packaging/version.json is the source).

    The launcher injects DRUMAI_APP_VERSION / DRUMAI_ENGINE_VERSION;
    when running from the engine pack, engine-version.json sits next
    to this file and is used as a cross-check/fallback.
    """
    app_v = os.getenv("DRUMAI_APP_VERSION", "unknown")
    engine_v = os.getenv("DRUMAI_ENGINE_VERSION", "")
    if not engine_v:
        vf = Path(__file__).with_name("engine-version.json")
        if vf.is_file():
            try:
                engine_v = json.loads(vf.read_text()).get("engine_version", "")
            except Exception:  # noqa: BLE001
                engine_v = ""
    mode = f"engine v{engine_v}" if engine_v else "no-engine mode"
    print(f"DrumAI Studio app v{app_v}, {mode}", flush=True)


def main() -> None:
    port = int(os.getenv("DRUMAI_PORT", "8000"))
    log_versions()
    ensure_adtof_weights()
    if os.getenv("DRUMAI_NO_BROWSER") != "1":
        threading.Timer(1.5, webbrowser.open, args=(f"http://127.0.0.1:{port}/",)).start()
    import uvicorn
    from app.main import app

    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
