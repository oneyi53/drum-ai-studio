//! Rust replication of the Phase 0b kick render-verifier
//! (drum-ai-studio backend/app/kick_verifier.py). Semantics frozen; every
//! numeric choice mirrors the Python/numpy implementation:
//! symmetric Hann window, unnormalized rfft magnitude, 32 log bands
//! ([f_low, f_high) bins, empty band = 0), background-median patch
//! subtraction, median templates, Pearson-style correlation with +1e-9
//! norm guards, stable-sort ranks, K = round-half-to-even(sum(p^2.2)*1.1).

use std::fs::File;
use std::io::Read;
use std::path::Path;

use rustfft::{num_complex::Complex, FftPlanner};

pub const SR: f64 = 44100.0;
pub const N_FFT: usize = 2048;
pub const HOP: usize = 256;
pub const PRE_FRAMES: i64 = 3;
pub const POST_FRAMES: i64 = 21;
pub const BG_FRAMES: i64 = 18;
pub const NBANDS: usize = 32;
pub const FMIN_HZ: f64 = 25.0;
pub const FMAX_HZ: f64 = 9000.0;
pub const PATCH_W: usize = (PRE_FRAMES + POST_FRAMES) as usize; // 24

const DONOR_PROB_MIN: f64 = 0.95;
const DONOR_FALLBACK_COUNT: usize = 10;
const MIN_TEMPLATE_PATCHES: usize = 3;
const MAX_TEMPLATE_PATCHES: usize = 40;
const COMPETING_EXCLUDE_SECONDS: f64 = 0.05;
const K_GAMMA: f64 = 2.2;
const K_MULTIPLIER: f64 = 1.1;

/// Python round(): round-half-to-even on the f64 value.
pub fn py_round(x: f64) -> f64 {
    let f = x.floor();
    let d = x - f;
    if d < 0.5 {
        f
    } else if d > 0.5 {
        f + 1.0
    } else if f % 2.0 == 0.0 {
        f
    } else {
        f + 1.0
    }
}

/// 32-band magnitude spectrogram, row-major [band][frame], f64.
pub struct Spec {
    pub data: Vec<f64>,
    pub n_frames: usize,
}

impl Spec {
    pub fn at(&self, band: usize, frame: usize) -> f64 {
        self.data[band * self.n_frames + frame]
    }
}

/// Band edges exactly as numpy: exp(linspace(ln25, ln9000, 33)).
/// numpy linspace: y[i] = start + i*step, step=(stop-start)/32, endpoint forced.
fn band_edges() -> [f64; NBANDS + 1] {
    let start = FMIN_HZ.ln();
    let stop = FMAX_HZ.ln();
    let step = (stop - start) / NBANDS as f64;
    let mut edges = [0.0f64; NBANDS + 1];
    for i in 0..NBANDS {
        edges[i] = (start + i as f64 * step).exp();
    }
    edges[NBANDS] = stop.exp();
    edges
}

/// Bin ranges per band, mirroring (freqs >= lo) & (freqs < hi) with
/// numpy rfftfreq: freq[k] = k * (1.0 / (n * d)), d = 1/44100.
fn band_bins() -> Vec<Vec<usize>> {
    let val = 1.0 / (N_FFT as f64 * (1.0 / SR));
    let freqs: Vec<f64> = (0..=N_FFT / 2).map(|k| k as f64 * val).collect();
    let edges = band_edges();
    (0..NBANDS)
        .map(|b| {
            freqs
                .iter()
                .enumerate()
                .filter(|(_, &f)| f >= edges[b] && f < edges[b + 1])
                .map(|(k, _)| k)
                .collect()
        })
        .collect()
}

pub fn spectrogram(pcm: &[f32]) -> Spec {
    spectrogram_variant(pcm, WindowKind::Symmetric, HOP)
}

#[derive(Clone, Copy, PartialEq)]
pub enum WindowKind {
    Symmetric,
    Periodic,
}

/// Spectrogram with control variants (G3 negative controls only; production
/// path always uses Symmetric + HOP via spectrogram()).
pub fn spectrogram_variant(pcm: &[f32], window_kind: WindowKind, hop: usize) -> Spec {
    if pcm.len() < N_FFT {
        return Spec {
            data: Vec::new(),
            n_frames: 0,
        };
    }
    let n_frames = 1 + (pcm.len() - N_FFT) / hop;
    // Symmetric: np.hanning w[n] = 0.5 - 0.5*cos(2*pi*n/(N-1))
    // Periodic:  w[n] = 0.5 - 0.5*cos(2*pi*n/N)  (NC1 control)
    let denom = match window_kind {
        WindowKind::Symmetric => (N_FFT - 1) as f64,
        WindowKind::Periodic => N_FFT as f64,
    };
    let window: Vec<f64> = (0..N_FFT)
        .map(|i| 0.5 - 0.5 * (2.0 * std::f64::consts::PI * i as f64 / denom).cos())
        .collect();
    let bins = band_bins();
    let mut planner = FftPlanner::<f64>::new();
    let fft = planner.plan_fft_forward(N_FFT);
    let mut buffer: Vec<Complex<f64>> = vec![Complex::new(0.0, 0.0); N_FFT];
    let mut scratch: Vec<Complex<f64>> = vec![Complex::new(0.0, 0.0); fft.get_inplace_scratch_len()];
    let mut data = vec![0.0f64; NBANDS * n_frames];
    let mut mag = vec![0.0f64; N_FFT / 2 + 1];
    for t in 0..n_frames {
        let start = t * hop;
        for i in 0..N_FFT {
            buffer[i] = Complex::new(pcm[start + i] as f64 * window[i], 0.0);
        }
        fft.process_with_scratch(&mut buffer, &mut scratch);
        for k in 0..=N_FFT / 2 {
            // numpy complex abs uses hypot
            mag[k] = buffer[k].re.hypot(buffer[k].im);
        }
        for b in 0..NBANDS {
            if !bins[b].is_empty() {
                let mut acc = 0.0f64;
                for &k in &bins[b] {
                    acc += mag[k];
                }
                data[b * n_frames + t] = acc / bins[b].len() as f64;
            }
        }
    }
    Spec { data, n_frames }
}

fn median(vals: &mut [f64]) -> f64 {
    vals.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let n = vals.len();
    if n % 2 == 1 {
        vals[n / 2]
    } else {
        (vals[n / 2 - 1] + vals[n / 2]) / 2.0
    }
}

/// Patch 32x24 row-major [band][frame], or None exactly where Python returns None.
pub fn patch(spec: &Spec, time_seconds: f64) -> Option<Vec<f64>> {
    patch_variant(spec, time_seconds, HOP, 0)
}

/// Patch with control variants: hop used for time->frame, frame_offset shifts
/// the patch start (NC2). Production uses HOP/0 via patch().
pub fn patch_variant(spec: &Spec, time_seconds: f64, hop: usize, frame_offset: i64) -> Option<Vec<f64>> {
    let center = py_round(time_seconds * SR / hop as f64) as i64 + frame_offset;
    let lo = center - PRE_FRAMES;
    let hi = center + POST_FRAMES;
    if lo - BG_FRAMES < 0 || hi > spec.n_frames as i64 {
        return None;
    }
    let lo = lo as usize;
    let hi = hi as usize;
    let bg_lo = lo - BG_FRAMES as usize;
    let mut out = vec![0.0f64; NBANDS * PATCH_W];
    let mut bg = vec![0.0f64; BG_FRAMES as usize];
    for b in 0..NBANDS {
        for j in 0..BG_FRAMES as usize {
            bg[j] = spec.at(b, bg_lo + j);
        }
        let background = median(&mut bg);
        for j in 0..PATCH_W {
            let v = spec.at(b, lo + j) - background;
            out[b * PATCH_W + j] = if v > 0.0 { v } else { 0.0 };
        }
    }
    let _ = hi;
    Some(out)
}

fn template(spec: &Spec, times: &[f64], exclude: Option<&[f64]>) -> Option<Vec<f64>> {
    template_hop(spec, times, exclude, HOP)
}

fn template_hop(spec: &Spec, times: &[f64], exclude: Option<&[f64]>, hop: usize) -> Option<Vec<f64>> {
    let mut patches: Vec<Vec<f64>> = Vec::new();
    for &t in times {
        if let Some(ex) = exclude {
            if ex.iter().any(|&e| (t - e).abs() <= COMPETING_EXCLUDE_SECONDS) {
                continue;
            }
        }
        if let Some(p) = patch_variant(spec, t, hop, 0) {
            let mx = p.iter().fold(f64::MIN, |a, &b| a.max(b));
            if mx > 0.0 {
                patches.push(p.iter().map(|&v| v / mx).collect());
            }
        }
        if patches.len() >= MAX_TEMPLATE_PATCHES {
            break;
        }
    }
    if patches.len() < MIN_TEMPLATE_PATCHES {
        return None;
    }
    let mut out = vec![0.0f64; NBANDS * PATCH_W];
    let mut col: Vec<f64> = Vec::with_capacity(patches.len());
    for i in 0..NBANDS * PATCH_W {
        col.clear();
        col.extend(patches.iter().map(|p| p[i]));
        out[i] = median(&mut col);
    }
    Some(out)
}

fn corr(p: &[f64], t: &[f64]) -> f64 {
    let mut dot = 0.0f64;
    let mut np = 0.0f64;
    let mut nt = 0.0f64;
    for i in 0..p.len() {
        dot += p[i] * t[i];
        np += p[i] * p[i];
        nt += t[i] * t[i];
    }
    dot / ((np.sqrt() + 1e-9) * (nt.sqrt() + 1e-9))
}

fn ranks(values: &[f64]) -> Vec<f64> {
    ranks_variant(values, false)
}

/// Ranks; reversed=true breaks value ties by descending index (NC4 control).
fn ranks_variant(values: &[f64], reversed: bool) -> Vec<f64> {
    let n = values.len();
    let mut order: Vec<usize> = (0..n).collect();
    if reversed {
        order.sort_by(|&a, &b| {
            values[a]
                .partial_cmp(&values[b])
                .unwrap()
                .then(b.cmp(&a))
        });
    } else {
        order.sort_by(|&a, &b| values[a].partial_cmp(&values[b]).unwrap()); // stable
    }
    let denom = (n.saturating_sub(1)).max(1) as f64;
    let mut out = vec![0.0f64; n];
    for (rank, i) in order.into_iter().enumerate() {
        out[i] = rank as f64 / denom;
    }
    out
}

pub fn keep_count(probs: &[f64]) -> i64 {
    let mut s = 0.0f64;
    for &p in probs {
        s += p.powf(K_GAMMA);
    }
    py_round(s * K_MULTIPLIER) as i64
}

#[derive(Clone, Debug)]
pub struct ScoredKick {
    pub t: f64,
    pub prob: f64,
    pub margin: f64,
    pub score: f64,
    pub kept: bool,
}

pub struct VerifyOut {
    pub events: Vec<ScoredKick>, // input order
    pub k: i64,
    pub status: String,
}

pub fn verify_from_spec(
    spec: &Spec,
    kicks: &[(f64, f64)],
    others: &dyn Fn(&str) -> Vec<f64>,
    protected: &[(f64, f64)],
) -> VerifyOut {
    verify_from_spec_variant(spec, kicks, others, protected, &VerifyVariant::default())
}

/// G3 control variants. Default = production semantics.
#[derive(Clone)]
pub struct VerifyVariant {
    /// Break score/prob/margin ties by descending index (NC4).
    pub tie_break_reversed: bool,
    /// (seed, fraction, bias): add bias to a seeded fraction of margins (NC3).
    pub margin_bias: Option<(u64, f64, f64)>,
    /// Hop used for patch/template frame math (NC6: 512 with a 512-hop spec).
    pub spec_hop: usize,
}

impl Default for VerifyVariant {
    fn default() -> Self {
        Self::new()
    }
}

impl VerifyVariant {
    pub fn new() -> Self {
        VerifyVariant { tie_break_reversed: false, margin_bias: None, spec_hop: HOP }
    }
}

pub fn verify_from_spec_variant(
    spec: &Spec,
    kicks: &[(f64, f64)],
    others: &dyn Fn(&str) -> Vec<f64>,
    protected: &[(f64, f64)],
    variant: &VerifyVariant,
) -> VerifyOut {
    if kicks.is_empty() && protected.is_empty() {
        return VerifyOut {
            events: Vec::new(),
            k: 0,
            status: "skipped: no kick predictions".to_string(),
        };
    }
    let times: Vec<f64> = kicks.iter().map(|k| k.0).collect();
    let probs: Vec<f64> = kicks.iter().map(|k| k.1).collect();
    let mut donors: Vec<f64> = kicks
        .iter()
        .filter(|k| k.1 >= DONOR_PROB_MIN)
        .map(|k| k.0)
        .collect();
    if donors.len() < DONOR_FALLBACK_COUNT {
        let mut order: Vec<usize> = (0..times.len()).collect();
        if variant.tie_break_reversed {
            order.sort_by(|&a, &b| probs[b].partial_cmp(&probs[a]).unwrap().then(b.cmp(&a)));
        } else {
            order.sort_by(|&a, &b| probs[b].partial_cmp(&probs[a]).unwrap()); // stable desc
        }
        donors = order
            .into_iter()
            .take(DONOR_FALLBACK_COUNT)
            .map(|i| times[i])
            .collect();
    }
    let kick_template = if donors.is_empty() {
        None
    } else {
        template_hop(spec, &donors, None, variant.spec_hop)
    };
    let kick_template = match kick_template {
        Some(t) => t,
        None => {
            let mut events: Vec<ScoredKick> = kicks
                .iter()
                .map(|&(t, p)| ScoredKick {
                    t,
                    prob: p,
                    margin: 0.0,
                    score: 0.0,
                    kept: true,
                })
                .collect();
            events.extend(protected.iter().map(|&(t, p)| ScoredKick {
                t,
                prob: p,
                margin: 0.0,
                score: 0.0,
                kept: true,
            }));
            return VerifyOut {
                events,
                k: 0,
                status: "skipped: insufficient kick donor patches for a template".to_string(),
            };
        }
    };
    let mut competing: Vec<Vec<f64>> = Vec::new();
    for name in ["snare", "hihat", "cymbal"] {
        if let Some(t) = template_hop(spec, &others(name), Some(&times), variant.spec_hop) {
            competing.push(t);
        }
    }
    let mut margins: Vec<f64> = Vec::with_capacity(times.len());
    for &t in &times {
        match patch_variant(spec, t, variant.spec_hop, 0) {
            None => margins.push(-1.0),
            Some(p) => {
                let mut m = corr(&p, &kick_template);
                if !competing.is_empty() {
                    let best = competing
                        .iter()
                        .map(|t| corr(&p, t))
                        .fold(f64::MIN, |a, b| a.max(b));
                    m -= best;
                }
                margins.push(m);
            }
        }
    }
    if let Some((seed, frac, bias)) = variant.margin_bias {
        // Deterministic LCG selection (NC3): same seed -> same events.
        let mut state = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        for m in margins.iter_mut() {
            state = state.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            let u = (state >> 11) as f64 / (1u64 << 53) as f64;
            if u < frac {
                *m += bias;
            }
        }
    }
    let mr = ranks_variant(&margins, variant.tie_break_reversed);
    let pr = ranks_variant(&probs, variant.tie_break_reversed);
    let scores: Vec<f64> = (0..times.len()).map(|i| mr[i] + pr[i]).collect();
    let k = keep_count(&probs).clamp(0, times.len() as i64);
    let mut ranked: Vec<usize> = (0..times.len()).collect();
    if variant.tie_break_reversed {
        ranked.sort_by(|&a, &b| scores[b].partial_cmp(&scores[a]).unwrap().then(b.cmp(&a)));
    } else {
        ranked.sort_by(|&a, &b| scores[b].partial_cmp(&scores[a]).unwrap()); // stable desc
    }
    let mut kept_flag = vec![false; times.len()];
    for &i in ranked.iter().take(k as usize) {
        kept_flag[i] = true;
    }
    let mut events: Vec<ScoredKick> = (0..times.len())
        .map(|i| ScoredKick {
            t: times[i],
            prob: probs[i],
            margin: margins[i],
            score: scores[i],
            kept: kept_flag[i],
        })
        .collect();
    let n_kept = k as usize + protected.len();
    let n_supp = times.len() - k as usize;
    events.extend(protected.iter().map(|&(t, p)| ScoredKick {
        t,
        prob: p,
        margin: 0.0,
        score: 2.0,
        kept: true,
    }));
    VerifyOut {
        events,
        k,
        status: format!("applied: kept {n_kept} suppressed {n_supp}"),
    }
}

/// Decode a stem wav to mono f32 at native rate, mirroring librosa.load:
/// PCM16 -> /32768.0, mono = channel mean (f32 arithmetic).
/// Returns (mono, sample_rate, format_tag).
pub fn decode_stem_mono(path: &Path) -> (Vec<f32>, u32, String) {
    use symphonia::core::audio::{AudioBufferRef, SampleBuffer, Signal};
    use symphonia::core::codecs::DecoderOptions;
    use symphonia::core::errors::Error as SymError;
    use symphonia::core::formats::FormatOptions;
    use symphonia::core::io::MediaSourceStream;
    use symphonia::core::meta::MetadataOptions;
    use symphonia::core::probe::Hint;

    let file = File::open(path).unwrap_or_else(|e| panic!("cannot open {}: {e}", path.display()));
    let mss = MediaSourceStream::new(Box::new(file), Default::default());
    let mut hint = Hint::new();
    if let Some(ext) = path.extension().and_then(|e| e.to_str()) {
        hint.with_extension(ext);
    }
    let probed = symphonia::default::get_probe()
        .format(
            &hint,
            mss,
            &FormatOptions::default(),
            &MetadataOptions::default(),
        )
        .unwrap_or_else(|e| panic!("probe failed for {}: {e}", path.display()));
    let mut format = probed.format;
    let track = format.default_track().expect("no default track");
    let track_id = track.id;
    let sample_rate = track.codec_params.sample_rate.unwrap_or(0);
    let mut decoder = symphonia::default::get_codecs()
        .make(&track.codec_params, &DecoderOptions::default())
        .expect("decoder init");
    let mut mono: Vec<f32> = Vec::new();
    let mut tag = String::new();
    loop {
        let packet = match format.next_packet() {
            Ok(p) => p,
            Err(SymError::IoError(ref e)) if e.kind() == std::io::ErrorKind::UnexpectedEof => break,
            Err(SymError::ResetRequired) => {
                decoder.reset();
                continue;
            }
            Err(e) => panic!("packet read error: {e}"),
        };
        if packet.track_id() != track_id {
            continue;
        }
        let decoded = match decoder.decode(&packet) {
            Ok(d) => d,
            Err(SymError::DecodeError(_)) => continue,
            Err(e) => panic!("decode error: {e}"),
        };
        let spec = *decoded.spec();
        let channels = spec.channels.count();
        match decoded {
            AudioBufferRef::S16(buf) => {
                tag = "s16".to_string();
                let samples = buf.chan(0);
                let frames = buf.frames();
                for f in 0..frames {
                    let mut acc = 0.0f32;
                    for c in 0..channels {
                        acc += buf.chan(c)[f] as f32 / 32768.0;
                    }
                    mono.push(acc / channels as f32);
                }
                let _ = samples;
            }
            other => {
                tag = "f32".to_string();
                let mut buf = SampleBuffer::<f32>::new(other.capacity() as u64, spec);
                buf.copy_interleaved_ref(other);
                let samples = buf.samples();
                if channels <= 1 {
                    mono.extend_from_slice(samples);
                } else {
                    for frame in samples.chunks_exact(channels) {
                        let s: f32 = frame.iter().sum::<f32>() / channels as f32;
                        mono.push(s);
                    }
                }
            }
        }
    }
    (mono, sample_rate, tag)
}

pub fn read_f32_bin(path: &Path) -> Vec<f32> {
    let mut bytes = Vec::new();
    File::open(path)
        .and_then(|mut f| f.read_to_end(&mut bytes))
        .unwrap_or_else(|e| panic!("cannot read {}: {e}", path.display()));
    bytes
        .chunks_exact(4)
        .map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]]))
        .collect()
}

pub fn read_f64_bin(path: &Path) -> Vec<f64> {
    let mut bytes = Vec::new();
    File::open(path)
        .and_then(|mut f| f.read_to_end(&mut bytes))
        .unwrap_or_else(|e| panic!("cannot read {}: {e}", path.display()));
    bytes
        .chunks_exact(8)
        .map(|c| f64::from_le_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]))
        .collect()
}
