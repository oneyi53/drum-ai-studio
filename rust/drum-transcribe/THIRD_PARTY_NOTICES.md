# Third-party notices

## ADTOF

The drum model used by drum-transcribe is based on ADTOF (Zehren et al.),
distributed under the Creative Commons Attribution-NonCommercial-ShareAlike
4.0 International license (CC BY-NC-SA 4.0):
https://creativecommons.org/licenses/by-nc-sa/4.0/

- The upstream base weights are downloaded from the ADTOF project at
  build/first-run time and are not redistributed in this repository.
- The fine-tune delta shipped here (`adtof_step400_delta.pth`, stored
  base64-encoded) is an adaptation of those weights and is shared under
  CC BY-NC-SA 4.0.
- The exported `adtof_step400.onnx` model in release packages is likewise
  an adaptation of the ADTOF weights, shared under CC BY-NC-SA 4.0
  (non-commercial use only), with attribution to Zehren et al.

## ONNX Runtime

Release packages bundle `libonnxruntime.dylib` from Microsoft ONNX
Runtime, licensed under the MIT License:
https://github.com/microsoft/onnxruntime/blob/main/LICENSE
