//! drum-transcribe: Rust inference CLI for the frozen ADTOF step400 model.
//!
//! Gate 1 pilot (internal validation only). Clean-room implementation from the
//! Gate 0 report specification (feature extraction + PeakPicker parameters).
//! Model weights are NOT embedded; the ONNX file is loaded via --model.
//! ADTOF upstream is CC BY-NC-SA 4.0; see README.md.

use std::env;
use std::fs::File;
use std::io::{Read, Write};
use std::path::PathBuf;
use std::process::exit;
use std::time::Instant;

use rustfft::{num_complex::Complex, FftPlanner};

mod fixture_check;
mod verifier;
use symphonia::core::audio::SampleBuffer;
use symphonia::core::codecs::DecoderOptions;
use symphonia::core::errors::Error as SymError;
use symphonia::core::formats::FormatOptions;
use symphonia::core::io::MediaSourceStream;
use symphonia::core::meta::MetadataOptions;
use symphonia::core::probe::Hint;

const SAMPLE_RATE: u32 = 44100;
const HOP: usize = 441;
const N_FFT: usize = 2048;
const N_BINS: usize = 84;
const N_MAG: usize = 1024;
const CLASS_NAMES: [&str; 5] = ["kick", "snare", "tom", "hat", "cymbal"];
const LABELS: [u8; 5] = [35, 38, 47, 42, 49];
// Frozen PeakPicker thresholds (kick, snare, tom, hat, cymbal). Do not tune.
const THRESHOLDS: [f64; 5] = [0.22, 0.24, 0.32, 0.22, 0.30];
const PRE_AVG: usize = 10; // 0.1s at 100fps
const POST_AVG: usize = 1; // 0.01s
const PRE_MAX: usize = 2; // 0.02s
const POST_MAX: usize = 1; // 0.01s
const COMBINE: usize = 2; // 0.02s, merge peaks with gap <= 2 frames

const CHUNK_FRAMES: usize = 12000; // 120s
const OVERLAP_FRAMES: usize = 500; // 5s
const CHUNK_TRIGGER_FRAMES: usize = 15000; // >150s chunks

const FILTERBANK: &[u8] = include_bytes!("../assets/filterbank.f32.bin");

struct Args {
    input: Option<PathBuf>,
    pcm_f32: Option<PathBuf>,
    model: PathBuf,
    out_onsets: Option<PathBuf>,
    out_midi: Option<PathBuf>,
    dump_features: Option<PathBuf>,
    dump_probs: Option<PathBuf>,
    dump_pcm: Option<PathBuf>,
    no_chunk: bool,
    override_threshold: Option<(usize, f64)>, // negative-control test hook only
}

fn usage() -> ! {
    eprintln!(
        "usage: drum-transcribe <input-audio> --model <onnx> [--out-onsets <json>] [--out-midi <mid>]\n\
         \x20      [--dump-features <npy>] [--dump-probs <npy>] [--dump-pcm <f32>]\n\
         \x20      [--pcm-f32 <raw-44100-mono-f32>] [--no-chunk]\n\
         \x20      [--override-threshold <class_idx>:<value>]  (negative-control test hook)"
    );
    exit(2);
}

fn parse_args() -> Args {
    let mut a = Args {
        input: None,
        pcm_f32: None,
        model: PathBuf::new(),
        out_onsets: None,
        out_midi: None,
        dump_features: None,
        dump_probs: None,
        dump_pcm: None,
        no_chunk: false,
        override_threshold: None,
    };
    let argv: Vec<String> = env::args().skip(1).collect();
    let mut i = 0;
    let mut model_set = false;
    while i < argv.len() {
        let arg = &argv[i];
        let take = |i: &mut usize| -> String {
            *i += 1;
            if *i >= argv.len() {
                usage();
            }
            argv[*i].clone()
        };
        match arg.as_str() {
            "--model" => {
                a.model = PathBuf::from(take(&mut i));
                model_set = true;
            }
            "--out-onsets" => a.out_onsets = Some(PathBuf::from(take(&mut i))),
            "--out-midi" => a.out_midi = Some(PathBuf::from(take(&mut i))),
            "--dump-features" => a.dump_features = Some(PathBuf::from(take(&mut i))),
            "--dump-probs" => a.dump_probs = Some(PathBuf::from(take(&mut i))),
            "--dump-pcm" => a.dump_pcm = Some(PathBuf::from(take(&mut i))),
            "--pcm-f32" => a.pcm_f32 = Some(PathBuf::from(take(&mut i))),
            "--no-chunk" => a.no_chunk = true,
            "--override-threshold" => {
                let v = take(&mut i);
                let (idx, val) = v.split_once(':').unwrap_or_else(|| usage());
                a.override_threshold = Some((
                    idx.parse().unwrap_or_else(|_| usage()),
                    val.parse().unwrap_or_else(|_| usage()),
                ));
            }
            "-h" | "--help" => usage(),
            s if s.starts_with("--") => usage(),
            _ => {
                if a.input.is_some() {
                    usage();
                }
                a.input = Some(PathBuf::from(arg));
            }
        }
        i += 1;
    }
    if !model_set || (a.input.is_none() && a.pcm_f32.is_none()) {
        usage();
    }
    a
}

// ---------- audio input ----------

fn read_pcm_f32(path: &PathBuf) -> Vec<f32> {
    let mut bytes = Vec::new();
    File::open(path)
        .and_then(|mut f| f.read_to_end(&mut bytes))
        .unwrap_or_else(|e| {
            eprintln!("cannot read pcm file {}: {e}", path.display());
            exit(1);
        });
    bytes
        .chunks_exact(4)
        .map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]]))
        .collect()
}

fn decode_audio(path: &PathBuf) -> (Vec<f32>, u32) {
    let file = File::open(path).unwrap_or_else(|e| {
        eprintln!("cannot open {}: {e}", path.display());
        exit(1);
    });
    let mss = MediaSourceStream::new(Box::new(file), Default::default());
    let mut hint = Hint::new();
    if let Some(ext) = path.extension().and_then(|e| e.to_str()) {
        hint.with_extension(ext);
    }
    // enable_gapless: trim MP3 encoder delay/padding via the LAME tag, matching
    // libsndfile/librosa behaviour (without it MP3 onsets shift ~1105 samples).
    let format_opts = FormatOptions {
        enable_gapless: true,
        ..Default::default()
    };
    let probed = symphonia::default::get_probe()
        .format(&hint, mss, &format_opts, &MetadataOptions::default())
        .unwrap_or_else(|e| {
            eprintln!("probe failed for {}: {e}", path.display());
            exit(1);
        });
    let mut format = probed.format;
    let track = format.default_track().unwrap_or_else(|| {
        eprintln!("no default track in {}", path.display());
        exit(1);
    });
    let track_id = track.id;
    let sample_rate = track.codec_params.sample_rate.unwrap_or(0);
    let mut decoder = symphonia::default::get_codecs()
        .make(&track.codec_params, &DecoderOptions::default())
        .unwrap_or_else(|e| {
            eprintln!("decoder init failed: {e}");
            exit(1);
        });

    let mut mono: Vec<f32> = Vec::new();
    let mut channels = 0usize;
    loop {
        let packet = match format.next_packet() {
            Ok(p) => p,
            Err(SymError::IoError(ref e)) if e.kind() == std::io::ErrorKind::UnexpectedEof => break,
            Err(SymError::ResetRequired) => {
                decoder.reset();
                continue;
            }
            Err(e) => {
                eprintln!("packet read error: {e}");
                break;
            }
        };
        if packet.track_id() != track_id {
            continue;
        }
        match decoder.decode(&packet) {
            Ok(decoded) => {
                let spec = *decoded.spec();
                channels = spec.channels.count();
                let mut buf = SampleBuffer::<f32>::new(decoded.capacity() as u64, spec);
                buf.copy_interleaved_ref(decoded);
                let samples = buf.samples();
                if channels <= 1 {
                    mono.extend_from_slice(samples);
                } else {
                    // mono downmix = channel mean (librosa mono convention)
                    for frame in samples.chunks_exact(channels) {
                        let s: f32 = frame.iter().sum::<f32>() / channels as f32;
                        mono.push(s);
                    }
                }
            }
            Err(SymError::DecodeError(_)) => continue,
            Err(e) => {
                eprintln!("decode error: {e}");
                break;
            }
        }
    }
    let _ = channels;
    (mono, sample_rate)
}

fn resample_to_44100(input: &[f32], in_sr: u32) -> Vec<f32> {
    use rubato::{FftFixedInOut, Resampler};
    if in_sr == SAMPLE_RATE {
        return input.to_vec();
    }
    let chunk = 1024usize;
    let mut rs = FftFixedInOut::<f32>::new(in_sr as usize, SAMPLE_RATE as usize, chunk, 1)
        .unwrap_or_else(|e| {
            eprintln!("resampler init failed: {e}");
            exit(1);
        });
    let mut out: Vec<f32> = Vec::new();
    let mut pos = 0usize;
    while pos < input.len() {
        let need = rs.input_frames_next();
        let end = (pos + need).min(input.len());
        let c = &input[pos..end];
        let r = if c.len() == need {
            rs.process(&[c], None)
        } else {
            rs.process_partial(Some(&[c]), None)
        };
        match r {
            Ok(v) => out.extend_from_slice(&v[0]),
            Err(e) => {
                eprintln!("resample failed: {e}");
                exit(1);
            }
        }
        pos = end;
    }
    if let Ok(v) = rs.process_partial(None::<&[&[f32]]>, None) {
        out.extend_from_slice(&v[0]);
    }
    // Trim resampler group delay, then force exact expected length.
    let delay = rs.output_delay();
    if delay > 0 && delay < out.len() {
        out.drain(..delay);
    }
    let expected = ((input.len() as f64) * (SAMPLE_RATE as f64) / (in_sr as f64)).round() as usize;
    out.resize(expected, 0.0);
    out
}

// ---------- features ----------

fn load_filterbank() -> Vec<f64> {
    FILTERBANK
        .chunks_exact(4)
        .map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]]) as f64)
        .collect()
}

fn extract_features(pcm: &[f32], fb: &[f64]) -> Vec<f32> {
    let sparse: Vec<Vec<(usize, f64)>> = (0..N_BINS)
        .map(|b| {
            fb[b * N_MAG..(b + 1) * N_MAG]
                .iter()
                .enumerate()
                .filter(|(_, &w)| w != 0.0)
                .map(|(k, &w)| (k, w))
                .collect()
        })
        .collect();
    let n = pcm.len();
    let t_frames = 1 + n / HOP;
    // symmetric Hann, denominator N-1 = 2047
    let window: Vec<f64> = (0..N_FFT)
        .map(|i| 0.5 - 0.5 * (2.0 * std::f64::consts::PI * i as f64 / 2047.0).cos())
        .collect();
    let mut planner = FftPlanner::<f64>::new();
    let fft = planner.plan_fft_forward(N_FFT);
    let mut buffer: Vec<Complex<f64>> = vec![Complex::new(0.0, 0.0); N_FFT];
    let mut scratch: Vec<Complex<f64>> = vec![Complex::new(0.0, 0.0); fft.get_inplace_scratch_len()];
    let mut feats = vec![0f32; t_frames * N_BINS];
    let half = N_FFT / 2; // 1024 center pad
    for t in 0..t_frames {
        let start = t * HOP;
        for i in 0..N_FFT {
            let idx = start + i;
            // padded index: signal index = idx - half
            let v = if idx >= half && idx - half < n {
                pcm[idx - half] as f64
            } else {
                0.0
            };
            buffer[i] = Complex::new(v * window[i], 0.0);
        }
        fft.process_with_scratch(&mut buffer, &mut scratch);
        // magnitude, first 1024 bins; filterbank matmul; log10(1+x)
        let mut mag = [0f64; N_MAG];
        for (k, m) in mag.iter_mut().enumerate() {
            *m = buffer[k].norm();
        }
        for b in 0..N_BINS {
            // sparse triangular filterbank rows: iterate nonzero bins only
            // (adding exact zeros cannot change an f64 sum, so this is
            // bitwise-equivalent to the dense matmul).
            let mut acc = 0f64;
            for &(k, w) in &sparse[b] {
                acc += w * mag[k];
            }
            feats[t * N_BINS + b] = (1.0 + acc).log10() as f32;
        }
    }
    feats
}

// ---------- inference ----------

fn run_model(session: &mut ort::session::Session, feats: &[f32], t_frames: usize) -> Vec<f32> {
    let arr = ndarray::Array4::<f32>::from_shape_vec((1, t_frames, N_BINS, 1), feats.to_vec())
        .expect("feature shape");
    let tensor = ort::value::Tensor::from_array(arr).expect("tensor");
    let outputs = session
        .run(ort::inputs!["input" => tensor])
        .expect("inference run");
    let probs = outputs["probabilities"]
        .try_extract_array::<f32>()
        .expect("probabilities output");
    probs.iter().copied().collect()
}

fn infer(session: &mut ort::session::Session, feats: &[f32], t_frames: usize, no_chunk: bool) -> Vec<f32> {
    if no_chunk || t_frames <= CHUNK_TRIGGER_FRAMES {
        return run_model(session, feats, t_frames);
    }
    // 120s chunks, 5s overlap; discard half the overlap (250 frames) at each
    // interior edge so every kept frame has >=2.5s of context on both sides.
    let half_overlap = OVERLAP_FRAMES / 2;
    let step = CHUNK_FRAMES - OVERLAP_FRAMES;
    let mut out = vec![0f32; t_frames * 5];
    let mut start = 0usize;
    loop {
        let end = (start + CHUNK_FRAMES).min(t_frames);
        let chunk_probs = run_model(session, &feats[start * N_BINS..end * N_BINS], end - start);
        let keep_lo = if start == 0 { start } else { start + half_overlap };
        let keep_hi = if end == t_frames { end } else { end - half_overlap };
        for t in keep_lo..keep_hi {
            let src = (t - start) * 5;
            out[t * 5..t * 5 + 5].copy_from_slice(&chunk_probs[src..src + 5]);
        }
        if end == t_frames {
            break;
        }
        start += step;
    }
    out
}

// ---------- PeakPicker ----------

fn pick_class(act: &[f64], threshold: f64) -> Vec<usize> {
    let t_len = act.len();
    if t_len == 0 {
        return Vec::new();
    }
    // sliding average over [t-PRE_AVG, t+POST_AVG] inclusive, edge-replicated padding
    let w = PRE_AVG + POST_AVG + 1;
    let mut padded = Vec::with_capacity(t_len + PRE_AVG + POST_AVG);
    padded.extend(std::iter::repeat(act[0]).take(PRE_AVG));
    padded.extend_from_slice(act);
    padded.extend(std::iter::repeat(act[t_len - 1]).take(POST_AVG));
    let mut csum = vec![0f64; padded.len() + 1];
    for i in 0..padded.len() {
        csum[i + 1] = csum[i] + padded[i];
    }
    let mut proc = vec![0f64; t_len];
    for t in 0..t_len {
        let avg = (csum[t + w] - csum[t]) / w as f64;
        proc[t] = (act[t] - avg).max(0.0);
    }
    // local maxima of proc over [t-PRE_MAX, t+POST_MAX] inclusive, threshold on proc
    let mut peaks: Vec<usize> = Vec::new();
    for t in 0..t_len {
        let lo = t.saturating_sub(PRE_MAX);
        let hi = (t + POST_MAX).min(t_len - 1);
        let mut is_max = true;
        for j in lo..=hi {
            if proc[j] > proc[t] {
                is_max = false;
                break;
            }
        }
        if is_max && proc[t] >= threshold {
            peaks.push(t);
        }
    }
    // chain-merge peaks with gap <= COMBINE frames; keep first frame with max proc
    let mut out: Vec<usize> = Vec::new();
    let mut i = 0;
    while i < peaks.len() {
        let mut j = i;
        while j + 1 < peaks.len() && peaks[j + 1] - peaks[j] <= COMBINE {
            j += 1;
        }
        let mut best = peaks[i];
        for &p in &peaks[i + 1..=j] {
            if proc[p] > proc[best] {
                best = p;
            }
        }
        out.push(best);
        i = j + 1;
    }
    out
}

fn pick_all(probs: &[f32], t_frames: usize, override_threshold: Option<(usize, f64)>) -> Vec<Vec<usize>> {
    let mut thresholds = THRESHOLDS;
    if let Some((idx, val)) = override_threshold {
        if idx < 5 {
            thresholds[idx] = val;
        }
    }
    (0..5)
        .map(|c| {
            let act: Vec<f64> = (0..t_frames).map(|t| probs[t * 5 + c] as f64).collect();
            pick_class(&act, thresholds[c])
        })
        .collect()
}

// ---------- outputs ----------

fn write_npy(path: &PathBuf, data: &[f32], shape: &[usize]) {
    let shape_str = shape
        .iter()
        .map(|d| d.to_string())
        .collect::<Vec<_>>()
        .join(", ");
    let mut header = format!("{{'descr': '<f4', 'fortran_order': False, 'shape': ({shape_str},), }}");
    // pad header to multiple of 64 including magic+len bytes (10)
    let total = 10 + header.len() + 1;
    let pad = (64 - (total % 64)) % 64;
    header.push_str(&" ".repeat(pad));
    header.push('\n');
    let mut f = File::create(path).expect("create npy");
    f.write_all(b"\x93NUMPY\x01\x00").unwrap();
    f.write_all(&(header.len() as u16).to_le_bytes()).unwrap();
    f.write_all(header.as_bytes()).unwrap();
    let mut buf = Vec::with_capacity(data.len() * 4);
    for v in data {
        buf.extend_from_slice(&v.to_le_bytes());
    }
    f.write_all(&buf).unwrap();
}

fn write_onsets_json(path: &PathBuf, onsets: &[Vec<usize>]) {
    let mut map = serde_json::Map::new();
    for c in 0..5 {
        let frames = &onsets[c];
        let times: Vec<f64> = frames.iter().map(|&f| f as f64 / 100.0).collect();
        map.insert(
            CLASS_NAMES[c].to_string(),
            serde_json::json!({
                "label": LABELS[c],
                "times_s": times,
                "frames": frames,
            }),
        );
    }
    let text = serde_json::to_string_pretty(&serde_json::Value::Object(map)).unwrap();
    std::fs::write(path, text).expect("write onsets json");
}

fn vlq(mut v: u32, out: &mut Vec<u8>) {
    let mut bytes = vec![(v & 0x7f) as u8];
    v >>= 7;
    while v > 0 {
        bytes.push(((v & 0x7f) as u8) | 0x80);
        v >>= 7;
    }
    bytes.reverse();
    out.extend_from_slice(&bytes);
}

fn write_midi(path: &PathBuf, onsets: &[Vec<usize>]) {
    // SMF format 1, 480 ppq, 120 BPM (500000 us/quarter), drum channel 9,
    // velocity 100, note length 0.1s = 96 ticks. 1 frame = 10ms = 9.6 ticks.
    const PPQ: u32 = 480;
    const NOTE_LEN_TICKS: u32 = 96;
    // events: (tick, is_on, note)
    let mut events: Vec<(u32, bool, u8)> = Vec::new();
    for c in 0..5 {
        for &f in &onsets[c] {
            let tick = ((f as f64) * (PPQ as f64) / 50.0).round() as u32; // frame=1/100s, beat=0.5s
            events.push((tick, true, LABELS[c]));
            events.push((tick + NOTE_LEN_TICKS, false, LABELS[c]));
        }
    }
    events.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));
    let mut track: Vec<u8> = Vec::new();
    let mut last = 0u32;
    // tempo meta at tick 0
    vlq(0, &mut track);
    track.extend_from_slice(&[0xff, 0x51, 0x03, 0x07, 0xa1, 0x20]);
    for (tick, is_on, note) in events {
        vlq(tick - last, &mut track);
        last = tick;
        if is_on {
            track.extend_from_slice(&[0x99, note, 100]);
        } else {
            track.extend_from_slice(&[0x89, note, 0]);
        }
    }
    vlq(0, &mut track);
    track.extend_from_slice(&[0xff, 0x2f, 0x00]);

    let mut out: Vec<u8> = Vec::new();
    out.extend_from_slice(b"MThd");
    out.extend_from_slice(&6u32.to_be_bytes());
    out.extend_from_slice(&1u16.to_be_bytes()); // format 1
    out.extend_from_slice(&1u16.to_be_bytes()); // 1 track
    out.extend_from_slice(&(PPQ as u16).to_be_bytes());
    out.extend_from_slice(b"MTrk");
    out.extend_from_slice(&(track.len() as u32).to_be_bytes());
    out.extend_from_slice(&track);
    std::fs::write(path, out).expect("write midi");
}

// ---------- verifier CLI ----------

/// drum-transcribe verify --stem <wav> --events <json> [--out <json>]
/// events JSON: {"kicks":[{"t":..,"prob":..}], "others":{"snare":[..],
/// "hihat":[..],"cymbal":[..]}, "protected":[{"t":..,"prob":..}]}
/// output JSON: {"K":k,"status":..,"events":[{"t","prob","margin","score","kept"}]}
fn verify_cli(argv: &[String]) {
    let mut stem: Option<PathBuf> = None;
    let mut events_path: Option<PathBuf> = None;
    let mut out: Option<PathBuf> = None;
    let mut i = 0;
    while i < argv.len() {
        let take = |i: &mut usize| -> String {
            *i += 1;
            argv.get(*i).unwrap_or_else(|| usage()).clone()
        };
        match argv[i].as_str() {
            "--stem" => stem = Some(PathBuf::from(take(&mut i))),
            "--events" => events_path = Some(PathBuf::from(take(&mut i))),
            "--out" => out = Some(PathBuf::from(take(&mut i))),
            _ => usage(),
        }
        i += 1;
    }
    let (stem, events_path) = match (stem, events_path) {
        (Some(s), Some(e)) => (s, e),
        _ => usage(),
    };
    let text = std::fs::read_to_string(&events_path).unwrap_or_else(|e| {
        eprintln!("cannot read events {}: {e}", events_path.display());
        exit(1);
    });
    let doc: serde_json::Value = serde_json::from_str(&text).unwrap_or_else(|e| {
        eprintln!("cannot parse events json: {e}");
        exit(1);
    });
    let parse_pairs = |v: &serde_json::Value| -> Vec<(f64, f64)> {
        v.as_array()
            .map(|a| {
                a.iter()
                    .map(|e| {
                        (
                            e["t"].as_f64().unwrap_or(0.0),
                            e["prob"].as_f64().unwrap_or(0.0),
                        )
                    })
                    .collect()
            })
            .unwrap_or_default()
    };
    let kicks = parse_pairs(&doc["kicks"]);
    let protected = parse_pairs(&doc["protected"]);
    let others_doc = doc["others"].clone();
    let others = |name: &str| -> Vec<f64> {
        others_doc[name]
            .as_array()
            .map(|a| a.iter().map(|v| v.as_f64().unwrap_or(0.0)).collect())
            .unwrap_or_default()
    };
    let (pcm, sr, _tag) = verifier::decode_stem_mono(&stem);
    let pcm = resample_to_44100(&pcm, sr);
    let spec = verifier::spectrogram(&pcm);
    let result = if spec.n_frames == 0 {
        let mut events: Vec<verifier::ScoredKick> = kicks
            .iter()
            .chain(protected.iter())
            .map(|&(t, p)| verifier::ScoredKick {
                t,
                prob: p,
                margin: 0.0,
                score: 0.0,
                kept: true,
            })
            .collect();
        let _ = &mut events;
        verifier::VerifyOut {
            events,
            k: 0,
            status: "skipped: drums stem too short for template patches".to_string(),
        }
    } else {
        verifier::verify_from_spec(&spec, &kicks, &others, &protected)
    };
    let events_json: Vec<serde_json::Value> = result
        .events
        .iter()
        .map(|e| {
            serde_json::json!({
                "t": e.t, "prob": e.prob, "margin": e.margin,
                "score": e.score, "kept": e.kept,
            })
        })
        .collect();
    let out_doc = serde_json::json!({
        "K": result.k, "status": result.status, "events": events_json,
    });
    let text = serde_json::to_string_pretty(&out_doc).unwrap();
    match out {
        Some(p) => std::fs::write(&p, text).expect("write verify output"),
        None => println!("{text}"),
    }
}

// ---------- session ----------

fn load_session(model: &PathBuf) -> ort::session::Session {
    // load-dynamic: ORT_DYLIB_PATH env wins; else libonnxruntime beside the
    // executable; else ort's default library search.
    let env = if let Ok(p) = env::var("ORT_DYLIB_PATH") {
        ort::init_from(&p)
            .unwrap_or_else(|e| {
                eprintln!("cannot load ONNX Runtime from ORT_DYLIB_PATH={p}: {e}");
                exit(1);
            })
            .build()
            .expect("ort environment")
    } else {
        let lib_name = if cfg!(target_os = "macos") {
            "libonnxruntime.dylib"
        } else if cfg!(target_os = "windows") {
            "onnxruntime.dll"
        } else {
            "libonnxruntime.so"
        };
        let beside = env::current_exe()
            .ok()
            .and_then(|e| e.parent().map(|d| d.join(lib_name)));
        match beside {
            Some(p) if p.exists() => ort::init_from(&p)
                .unwrap_or_else(|e| {
                    eprintln!("cannot load ONNX Runtime from {}: {e}", p.display());
                    exit(1);
                })
                .build()
                .expect("ort environment"),
            _ => ort::init().build().expect("ort environment"),
        }
    };
    ort::session::Session::builder(&env)
        .expect("ort builder")
        .commit_from_file(model)
        .unwrap_or_else(|e| {
            eprintln!("cannot load model {}: {e}", model.display());
            exit(1);
        })
}

/// Decode + resample + features + inference + PeakPicker, exactly as the
/// default transcription path. Returns (probs [t*5+c], t_frames, onsets).
fn transcribe_probs(
    session: &mut ort::session::Session,
    input: &PathBuf,
) -> (Vec<f32>, usize, Vec<Vec<usize>>) {
    let (mono, sr) = decode_audio(input);
    let pcm = resample_to_44100(&mono, sr);
    let fb = load_filterbank();
    let feats = extract_features(&pcm, &fb);
    let t_frames = feats.len() / N_BINS;
    let probs = infer(session, &feats, t_frames, false);
    let onsets = pick_all(&probs, t_frames, None);
    (probs, t_frames, onsets)
}

// ---------- kick-lane CLI ----------

/// drum-transcribe kick-lane --mix <wav> --stem <wav> --model <onnx> --out <json>
/// ADTOF inference on the mix + render verifier on the stem. Writes
/// {"status","K","kept":[{"t","prob","score"}],"suppressed":[...],
///  "other_onsets":{"snare":[],"hihat":[],"cymbal":[],"tom":[]}}.
/// Any failure exits nonzero with a stderr message and writes no JSON
/// (output goes to a temp file renamed into place only on success).
fn kick_lane_cli(argv: &[String]) {
    let mut mix: Option<PathBuf> = None;
    let mut stem: Option<PathBuf> = None;
    let mut model: Option<PathBuf> = None;
    let mut out: Option<PathBuf> = None;
    let mut i = 0;
    while i < argv.len() {
        let take = |i: &mut usize| -> String {
            *i += 1;
            argv.get(*i).unwrap_or_else(|| usage()).clone()
        };
        match argv[i].as_str() {
            "--mix" => mix = Some(PathBuf::from(take(&mut i))),
            "--stem" => stem = Some(PathBuf::from(take(&mut i))),
            "--model" => model = Some(PathBuf::from(take(&mut i))),
            "--out" => out = Some(PathBuf::from(take(&mut i))),
            _ => usage(),
        }
        i += 1;
    }
    let (mix, stem, model, out) = match (mix, stem, model, out) {
        (Some(a), Some(b), Some(c), Some(d)) => (a, b, c, d),
        _ => usage(),
    };
    for (label, p) in [("mix", &mix), ("stem", &stem), ("model", &model)] {
        if !p.is_file() {
            eprintln!("kick-lane: {label} file not found: {}", p.display());
            exit(1);
        }
    }
    let mut session = load_session(&model);
    let (probs, _t_frames, onsets) = transcribe_probs(&mut session, &mix);
    let frame_time = |f: usize| f as f64 / 100.0;
    let kicks: Vec<(f64, f64)> = onsets[0]
        .iter()
        .map(|&f| (frame_time(f), probs[f * 5] as f64))
        .collect();
    let times_of = |c: usize| -> Vec<f64> { onsets[c].iter().map(|&f| frame_time(f)).collect() };
    let (stem_pcm, stem_sr, _tag) = verifier::decode_stem_mono(&stem);
    let stem_pcm = resample_to_44100(&stem_pcm, stem_sr);
    let spec = verifier::spectrogram(&stem_pcm);
    let result = if spec.n_frames == 0 {
        verifier::VerifyOut {
            events: kicks
                .iter()
                .map(|&(t, p)| verifier::ScoredKick {
                    t,
                    prob: p,
                    margin: 0.0,
                    score: 0.0,
                    kept: true,
                })
                .collect(),
            k: 0,
            status: "skipped: drums stem too short for template patches".to_string(),
        }
    } else {
        let others = |name: &str| -> Vec<f64> {
            match name {
                "snare" => times_of(1),
                "hihat" => times_of(3),
                "cymbal" => times_of(4),
                _ => Vec::new(),
            }
        };
        verifier::verify_from_spec(&spec, &kicks, &others, &[])
    };
    let split = |kept: bool| -> Vec<serde_json::Value> {
        result
            .events
            .iter()
            .filter(|e| e.kept == kept)
            .map(|e| serde_json::json!({"t": e.t, "prob": e.prob, "score": e.score}))
            .collect()
    };
    let doc = serde_json::json!({
        "status": result.status,
        "K": result.k,
        "kept": split(true),
        "suppressed": split(false),
        "other_onsets": {
            "snare": times_of(1),
            "hihat": times_of(3),
            "cymbal": times_of(4),
            "tom": times_of(2),
        },
    });
    let text = serde_json::to_string_pretty(&doc).unwrap();
    let tmp = out.with_extension("json.tmp");
    std::fs::write(&tmp, text).unwrap_or_else(|e| {
        eprintln!("kick-lane: cannot write {}: {e}", tmp.display());
        exit(1);
    });
    std::fs::rename(&tmp, &out).unwrap_or_else(|e| {
        eprintln!("kick-lane: cannot move output into place {}: {e}", out.display());
        exit(1);
    });
}

// ---------- main ----------

fn main() {
    let argv: Vec<String> = env::args().skip(1).collect();
    match argv.first().map(|s| s.as_str()) {
        Some("fixture-check") => {
            let mut fixture = PathBuf::from("fixture");
            let mut stems: Option<PathBuf> = None;
            let mut i = 1;
            while i < argv.len() {
                match argv[i].as_str() {
                    "--fixture" => {
                        i += 1;
                        fixture = PathBuf::from(argv.get(i).unwrap_or_else(|| usage()));
                    }
                    "--stems" => {
                        i += 1;
                        stems = Some(PathBuf::from(argv.get(i).unwrap_or_else(|| usage())));
                    }
                    _ => usage(),
                }
                i += 1;
            }
            fixture_check::run(&fixture, stems.as_ref());
            return;
        }
        Some("verify") => {
            verify_cli(&argv[1..]);
            return;
        }
        Some("kick-lane") => {
            kick_lane_cli(&argv[1..]);
            return;
        }
        Some("controls") => {
            let mut fixture = PathBuf::from("fixture");
            let mut i = 1;
            while i < argv.len() {
                match argv[i].as_str() {
                    "--fixture" => {
                        i += 1;
                        fixture = PathBuf::from(argv.get(i).unwrap_or_else(|| usage()));
                    }
                    _ => usage(),
                }
                i += 1;
            }
            fixture_check::run_controls(&fixture);
            return;
        }
        Some("bench") => {
            let mut product = PathBuf::from("product_inputs");
            let mut i = 1;
            while i < argv.len() {
                match argv[i].as_str() {
                    "--product" => {
                        i += 1;
                        product = PathBuf::from(argv.get(i).unwrap_or_else(|| usage()));
                    }
                    _ => usage(),
                }
                i += 1;
            }
            fixture_check::run_bench(&product);
            return;
        }
        _ => {}
    }
    let t0 = Instant::now();
    let args = parse_args();

    let (pcm, in_sr, decode_ms) = if let Some(p) = &args.pcm_f32 {
        let s = Instant::now();
        let pcm = read_pcm_f32(p);
        (pcm, SAMPLE_RATE, s.elapsed().as_secs_f64() * 1000.0)
    } else {
        let input = args.input.as_ref().unwrap();
        let s = Instant::now();
        let (mono, sr) = decode_audio(input);
        let pcm = resample_to_44100(&mono, sr);
        (pcm, sr, s.elapsed().as_secs_f64() * 1000.0)
    };

    if let Some(p) = &args.dump_pcm {
        let mut buf = Vec::with_capacity(pcm.len() * 4);
        for v in &pcm {
            buf.extend_from_slice(&v.to_le_bytes());
        }
        std::fs::write(p, buf).expect("write pcm dump");
    }

    let s = Instant::now();
    let fb = load_filterbank();
    let feats = extract_features(&pcm, &fb);
    let t_frames = feats.len() / N_BINS;
    let feature_ms = s.elapsed().as_secs_f64() * 1000.0;

    if let Some(p) = &args.dump_features {
        write_npy(p, &feats, &[t_frames, N_BINS, 1]);
    }

    let s = Instant::now();
    let mut session = load_session(&args.model);
    let session_ms = s.elapsed().as_secs_f64() * 1000.0;

    let s = Instant::now();
    let probs = infer(&mut session, &feats, t_frames, args.no_chunk);
    let infer_ms = s.elapsed().as_secs_f64() * 1000.0;

    if let Some(p) = &args.dump_probs {
        write_npy(p, &probs, &[t_frames, 5]);
    }

    let onsets = pick_all(&probs, t_frames, args.override_threshold);

    if let Some(p) = &args.out_onsets {
        write_onsets_json(p, &onsets);
    }
    if let Some(p) = &args.out_midi {
        write_midi(p, &onsets);
    }

    let counts: Vec<usize> = onsets.iter().map(|v| v.len()).collect();
    let summary = serde_json::json!({
        "samples": pcm.len(),
        "input_sample_rate": in_sr,
        "duration_s": pcm.len() as f64 / SAMPLE_RATE as f64,
        "frames": t_frames,
        "onset_counts": {
            "kick": counts[0], "snare": counts[1], "tom": counts[2],
            "hat": counts[3], "cymbal": counts[4]
        },
        "timing_ms": {
            "decode_resample": decode_ms,
            "features": feature_ms,
            "session_load": session_ms,
            "infer": infer_ms,
            "total": t0.elapsed().as_secs_f64() * 1000.0
        }
    });
    println!("{}", serde_json::to_string(&summary).unwrap());
}
