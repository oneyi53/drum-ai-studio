# Third-party notices

DrumAI Studio uses the following open-source libraries for score export:

- **Verovio** — MusicXML import and professional music-notation engraving.
  License: LGPL-3.0-or-later. Source: https://github.com/rism-digital/verovio
- **CairoSVG** — conversion of Verovio SVG pages to vector PDF.
  License: LGPL-3.0-or-later. Source: https://github.com/Kozea/CairoSVG
- **pypdf** — assembly of rendered score pages into one PDF.
  License: BSD-3-Clause. Source: https://github.com/py-pdf/pypdf
- **ReportLab** — fallback PDF generation for minimal installations.
  License: BSD-style. Source: https://www.reportlab.com/

These projects are distributed under their respective licenses. DrumAI Studio
does not vendor or modify their upstream source code. Refer to each upstream
repository for complete license texts and notices.

## Model weights (first-run download, not bundled)

- **ADTOF** (Zehren et al., "ADTOF: A large dataset of non-isolated drums
  for automatic drum transcription") — kick-lane transcription model.
  License: CC BY-NC-SA 4.0. Source: https://github.com/MZehren/ADTOF
  (PyTorch conversion: https://github.com/xavriley/ADTOF-pytorch).
  The base weights are **not** redistributed in this repository; they are
  downloaded from upstream on first run by
  `backend/scripts/fetch_adtof_weights.py`. This repository ships only a
  fine-tune delta (`backend/models/adtof_step400_delta.pth`), an adaptation
  of the upstream weights shared under the same CC BY-NC-SA 4.0 terms for
  non-commercial use with attribution. The kick inference code in this
  repository is an independent implementation written for weight
  compatibility.
