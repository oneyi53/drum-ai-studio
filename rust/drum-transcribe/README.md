# drum-transcribe

Rust CLI for drum transcription with the ADTOF step400 model: full
five-class onset detection, plus a kick-lane mode that verifies predicted
kicks against a separated drum stem and reports kept/suppressed kicks.

## Build

```sh
# assets/filterbank.f32.bin is embedded at compile time; in this repo it
# ships base64-encoded and is decoded by CI. For a local build:
base64 -d assets/filterbank.f32.bin.b64 > assets/filterbank.f32.bin
cargo build --release
```

ONNX Runtime is loaded dynamically: place `libonnxruntime.dylib`
(macOS) / `libonnxruntime.so` (Linux) next to the binary, or point
`ORT_DYLIB_PATH` at it. Requires ONNX Runtime 1.31 or newer.

## Model

The model file `adtof_step400.onnx` is not stored in this repository.
It is built from the upstream ADTOF base weights (downloaded at build
time) plus this project's fine-tune delta
(`assets/adtof_step400_delta.pth.b64`):

```sh
base64 -d assets/adtof_step400_delta.pth.b64 > /tmp/adtof_step400_delta.pth
python ../../backend/scripts/build_adtof_onnx.py \
    --delta /tmp/adtof_step400_delta.pth --out adtof_step400.onnx
```

## Usage

Transcribe a song (kick, snare, tom, hihat, cymbal onsets):

```sh
./drum-transcribe song.wav --model adtof_step400.onnx \
    --out-onsets onsets.json --out-midi out.mid
```

Kick lane (ADTOF on the mix, verifier on the separated drum stem):

```sh
./drum-transcribe kick-lane --mix song.wav --stem drums.wav \
    --model adtof_step400.onnx --out kick_lane.json
```

Output JSON: `status`, `K`, `kept` and `suppressed` kick lists (time,
probability, verifier score), and `other_onsets` for snare/hihat/
cymbal/tom. On failure the command exits nonzero and writes no JSON.

## Licensing

ADTOF (Zehren et al.) is distributed under CC BY-NC-SA 4.0. The base
weights are downloaded from upstream at build time and are not
redistributed here; the fine-tune delta and the exported ONNX model are
adaptations shared under the same CC BY-NC-SA 4.0 terms (non-commercial).
See `THIRD_PARTY_NOTICES.md`.
