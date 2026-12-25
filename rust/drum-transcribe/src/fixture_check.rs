//! Golden-fixture gate runner: G0-A (waveform), G0-B (spectrogram/patches),
//! G1 (margins/scores/K/kept). Prints raw diff stats as JSON plus a short
//! human summary. Gate thresholds live in the v2 acceptance spec.

use std::path::PathBuf;

use crate::verifier;

fn percentile_nearest_rank(sorted: &[f64], q: f64) -> f64 {
    if sorted.is_empty() {
        return 0.0;
    }
    let idx = ((q * sorted.len() as f64).ceil() as usize).saturating_sub(1);
    sorted[idx.min(sorted.len() - 1)]
}

fn sorted_abs(v: &[f64]) -> Vec<f64> {
    let mut s: Vec<f64> = v.iter().map(|x| x.abs()).collect();
    s.sort_by(|a, b| a.partial_cmp(b).unwrap());
    s
}

pub fn run(fixture_dir: &PathBuf, stems_dir: Option<&PathBuf>) {
    let manifest_text = std::fs::read_to_string(fixture_dir.join("manifest.json"))
        .expect("read manifest.json");
    let manifest: serde_json::Value = serde_json::from_str(&manifest_text).expect("parse manifest");
    let tracks = manifest.as_object().expect("manifest object");
    let g0_tracks = ["mdb-modaljazz", "mdb-disco", "mdb-freejazz"];

    let mut report = serde_json::Map::new();

    // ---------- G0-A waveform parity ----------
    let mut g0a = serde_json::Map::new();
    if let Some(stems) = stems_dir {
        for track in g0_tracks {
            let wav = stems.join(track).join("drums.wav");
            let (mono, sr, tag) = verifier::decode_stem_mono(&wav);
            let py = verifier::read_f32_bin(&fixture_dir.join(track).join("pcm_f32.bin"));
            let n = mono.len().min(py.len());
            let mut max_d = 0.0f64;
            let mut sum_d = 0.0f64;
            let mut max_ratio_dev = 0.0f64;
            for i in 0..n {
                let d = (mono[i] as f64 - py[i] as f64).abs();
                if d > max_d {
                    max_d = d;
                }
                sum_d += d;
                if py[i] != 0.0 {
                    let r = ((mono[i] as f64 / py[i] as f64) - 1.0).abs();
                    if r > max_ratio_dev {
                        max_ratio_dev = r;
                    }
                }
            }
            let pass = mono.len() == py.len() && max_d <= 1e-6;
            eprintln!(
                "G0-A {track}: sr={sr} fmt={tag} rust_n={} py_n={} max|d|={max_d:.3e} mean|d|={:.3e} max_ratio_dev={max_ratio_dev:.3e} {}",
                mono.len(),
                py.len(),
                sum_d / n.max(1) as f64,
                if pass { "PASS" } else { "FAIL" }
            );
            g0a.insert(
                track.to_string(),
                serde_json::json!({
                    "sample_rate": sr, "format": tag,
                    "rust_n": mono.len(), "py_n": py.len(),
                    "max_abs_diff": max_d,
                    "mean_abs_diff": sum_d / n.max(1) as f64,
                    "max_ratio_dev": max_ratio_dev,
                    "pass": pass,
                }),
            );
        }
    }
    report.insert("G0A".to_string(), serde_json::Value::Object(g0a));

    // ---------- G0-B spectrogram + patch parity (from fixture PCM) ----------
    let mut g0b = serde_json::Map::new();
    let mut all_e: Vec<f64> = Vec::new();
    let mut all_abs: Vec<f64> = Vec::new();
    let mut sum_abs = 0.0f64;
    let mut sum_py = 0.0f64;
    let mut n_elem = 0usize;
    let mut band_max_abs = vec![0.0f64; verifier::NBANDS];
    let mut band_max_rel = vec![0.0f64; verifier::NBANDS];
    let mut patch_none_mismatch = 0usize;
    let mut patches_compared = 0usize;
    for track in g0_tracks {
        let info = &tracks[track];
        let pcm = verifier::read_f32_bin(&fixture_dir.join(track).join("pcm_f32.bin"));
        let py_spec = verifier::read_f64_bin(&fixture_dir.join(track).join("spec_f64.bin"));
        let py_patches = verifier::read_f64_bin(&fixture_dir.join(track).join("patches_f64.bin"));
        let spec = verifier::spectrogram(&pcm);
        let py_t = info["spec_shape"][1].as_u64().unwrap() as usize;
        assert_eq!(spec.n_frames, py_t, "{track} frame count");
        assert_eq!(py_spec.len(), verifier::NBANDS * py_t);
        for b in 0..verifier::NBANDS {
            for t in 0..py_t {
                let py = py_spec[b * py_t + t];
                let d = (spec.at(b, t) - py).abs();
                sum_abs += d;
                sum_py += py.abs();
                n_elem += 1;
                if d > band_max_abs[b] {
                    band_max_abs[b] = d;
                }
                let rel = d / (py.abs() + 1e-12);
                if rel > band_max_rel[b] {
                    band_max_rel[b] = rel;
                }
            }
        }
        let events = info["events"].as_array().unwrap();
        let pw = verifier::NBANDS * verifier::PATCH_W;
        assert_eq!(py_patches.len(), events.len() * pw, "{track} patches size");
        for (i, ev) in events.iter().enumerate() {
            let t = ev["t"].as_f64().unwrap();
            let py_patch = &py_patches[i * pw..(i + 1) * pw];
            let py_none = py_patch.iter().all(|v| v.is_nan());
            match verifier::patch(&spec, t) {
                None => {
                    if !py_none {
                        patch_none_mismatch += 1;
                    }
                }
                Some(p) => {
                    if py_none {
                        patch_none_mismatch += 1;
                        continue;
                    }
                    patches_compared += 1;
                    let py_max = py_patch.iter().fold(f64::MIN, |a, &b| a.max(b));
                    let mut mx = 0.0f64;
                    for j in 0..pw {
                        let d = (p[j] - py_patch[j]).abs();
                        if d > mx {
                            mx = d;
                        }
                        all_abs.push(d);
                    }
                    all_e.push(mx / (py_max + 1e-12));
                }
            }
        }
        eprintln!(
            "G0-B {track}: frames={py_t} events={} done",
            events.len()
        );
    }
    let e_sorted = sorted_abs(&all_e);
    let abs_sorted = sorted_abs(&all_abs);
    let mae_rel_pct = 100.0 * sum_abs / sum_py.max(1e-300);
    let p99_e = percentile_nearest_rank(&e_sorted, 0.99);
    let max_e = e_sorted.last().copied().unwrap_or(0.0);
    let max_abs = abs_sorted.last().copied().unwrap_or(0.0);
    let g0b_pass = mae_rel_pct <= 0.01
        && p99_e <= 0.001
        && max_e <= 0.005
        && max_abs <= 1e-5
        && patch_none_mismatch == 0;
    eprintln!(
        "G0-B: elems={n_elem} patches={patches_compared} none_mismatch={patch_none_mismatch} MAE_rel={mae_rel_pct:.6}% P99_e={:.6}% max_e={:.6}% max|d|={max_abs:.3e} {}",
        p99_e * 100.0,
        max_e * 100.0,
        if g0b_pass { "PASS" } else { "FAIL" }
    );
    g0b.insert(
        "summary".to_string(),
        serde_json::json!({
            "spec_elements": n_elem,
            "patches_compared": patches_compared,
            "patch_none_mismatch": patch_none_mismatch,
            "mae_rel_pct": mae_rel_pct,
            "p99_e_pct": p99_e * 100.0,
            "max_e_pct": max_e * 100.0,
            "max_abs_diff": max_abs,
            "band_max_abs": band_max_abs,
            "band_max_rel": band_max_rel,
            "pass": g0b_pass,
        }),
    );
    report.insert("G0B".to_string(), serde_json::Value::Object(g0b));

    let g0a_pass = report["G0A"]
        .as_object()
        .map(|o| o.values().all(|v| v["pass"].as_bool().unwrap_or(false)))
        .unwrap_or(false);
    if !g0a_pass || !g0b_pass {
        eprintln!("G0 FAILED — stopping before G1");
        report.insert("G1".to_string(), serde_json::json!({"ran": false}));
        println!("{}", serde_json::to_string_pretty(&serde_json::Value::Object(report)).unwrap());
        std::process::exit(1);
    }

    // ---------- G1 margins / K / kept on all 23 tracks ----------
    let mut dmargins: Vec<f64> = Vec::new();
    let mut dprobs_max = 0.0f64;
    let mut sentinel_mismatch = 0usize;
    let mut k_mismatches: Vec<serde_json::Value> = Vec::new();
    let mut flips: Vec<serde_json::Value> = Vec::new();
    let mut status_mismatch: Vec<serde_json::Value> = Vec::new();
    let mut total_events = 0usize;
    let mut track_names: Vec<&String> = tracks.keys().collect();
    track_names.sort();
    for track in track_names {
        let info = &tracks[track];
        let pcm = verifier::read_f32_bin(&fixture_dir.join(track).join("pcm_f32.bin"));
        let spec = verifier::spectrogram(&pcm);
        let events = info["events"].as_array().unwrap();
        let kicks: Vec<(f64, f64)> = events
            .iter()
            .map(|e| (e["t"].as_f64().unwrap(), e["prob"].as_f64().unwrap()))
            .collect();
        let others = |name: &str| -> Vec<f64> {
            info["others"][name]
                .as_array()
                .map(|a| a.iter().map(|v| v.as_f64().unwrap()).collect())
                .unwrap_or_default()
        };
        let out = verifier::verify_from_spec(&spec, &kicks, &others, &[]);
        total_events += events.len();
        // K in manifest is the unclamped keep_count
        let py_k = info["K"].as_i64().unwrap();
        let rust_k_raw = verifier::keep_count(&kicks.iter().map(|k| k.1).collect::<Vec<_>>());
        if rust_k_raw != py_k {
            k_mismatches.push(serde_json::json!({"track": track, "py_K": py_k, "rust_K": rust_k_raw}));
        }
        if out.status != info["status"].as_str().unwrap() {
            status_mismatch.push(serde_json::json!({
                "track": track, "py": info["status"], "rust": out.status
            }));
        }
        // boundary score from Python ranking: min kept score / max suppressed score
        let py_scores: Vec<f64> = events.iter().map(|e| e["score"].as_f64().unwrap()).collect();
        let py_kept: Vec<bool> = events.iter().map(|e| e["kept"].as_bool().unwrap()).collect();
        let boundary = {
            let min_kept = py_scores
                .iter()
                .zip(&py_kept)
                .filter(|(_, &k)| k)
                .map(|(s, _)| *s)
                .fold(f64::INFINITY, f64::min);
            let max_supp = py_scores
                .iter()
                .zip(&py_kept)
                .filter(|(_, &k)| !k)
                .map(|(s, _)| *s)
                .fold(f64::NEG_INFINITY, f64::max);
            if min_kept.is_finite() && max_supp.is_finite() {
                (min_kept + max_supp) / 2.0
            } else if min_kept.is_finite() {
                min_kept
            } else {
                max_supp
            }
        };
        for (i, ev) in events.iter().enumerate() {
            let py_m = ev["margin"].as_f64().unwrap();
            let r = &out.events[i];
            if (r.prob - ev["prob"].as_f64().unwrap()).abs() > dprobs_max {
                dprobs_max = (r.prob - ev["prob"].as_f64().unwrap()).abs();
            }
            if (py_m == -1.0) != (r.margin == -1.0) {
                sentinel_mismatch += 1;
            }
            dmargins.push((r.margin - py_m).abs());
            if r.kept != py_kept[i] {
                flips.push(serde_json::json!({
                    "track": track, "idx": i, "t": r.t,
                    "py_margin": py_m, "rust_margin": r.margin,
                    "dmargin": (r.margin - py_m).abs(),
                    "py_score": py_scores[i], "rust_score": r.score,
                    "score_gap_to_boundary": (r.score - boundary).abs(),
                    "py_kept": py_kept[i], "rust_kept": r.kept,
                }));
            }
        }
        eprintln!(
            "G1 {track}: n={} K py={py_k} rust={rust_k_raw} status_ok={}",
            events.len(),
            out.status == info["status"].as_str().unwrap()
        );
    }
    let dm_sorted = sorted_abs(&dmargins);
    let p99 = percentile_nearest_rank(&dm_sorted, 0.99);
    let max_dm = dm_sorted.last().copied().unwrap_or(0.0);
    let over = dmargins.iter().filter(|&&d| d > 0.005).count();
    // flip audit: each flip gap<0.001 and |dmargin|<=0.001; total<=5; per-track<=1
    let mut flips_per_track: std::collections::HashMap<String, usize> = Default::default();
    let mut audit_ok = true;
    for f in &flips {
        *flips_per_track
            .entry(f["track"].as_str().unwrap().to_string())
            .or_default() += 1;
        if f["score_gap_to_boundary"].as_f64().unwrap() >= 0.001
            || f["dmargin"].as_f64().unwrap() > 0.001
        {
            audit_ok = false;
        }
    }
    if flips.len() > 5 || flips_per_track.values().any(|&c| c > 1) {
        audit_ok = false;
    }
    let g1_pass = p99 <= 0.005
        && max_dm <= 0.02
        && over <= 5
        && k_mismatches.is_empty()
        && sentinel_mismatch == 0
        && audit_ok;
    eprintln!(
        "G1: events={total_events} P99|dm|={p99:.6} max|dm|={max_dm:.6} over0.005={over} K_mismatch={} sentinel_mismatch={sentinel_mismatch} flips={} audit_ok={audit_ok} {}",
        k_mismatches.len(),
        flips.len(),
        if g1_pass { "PASS" } else { "FAIL" }
    );
    report.insert(
        "G1".to_string(),
        serde_json::json!({
            "ran": true,
            "total_events": total_events,
            "p99_dmargin": p99,
            "max_dmargin": max_dm,
            "over_0_005": over,
            "max_dprob": dprobs_max,
            "sentinel_mismatch": sentinel_mismatch,
            "k_mismatches": k_mismatches,
            "status_mismatches": status_mismatch,
            "flips": flips,
            "flip_audit_ok": audit_ok,
            "pass": g1_pass,
        }),
    );
    println!("{}", serde_json::to_string_pretty(&serde_json::Value::Object(report)).unwrap());
    if !g1_pass {
        std::process::exit(1);
    }
}

// ---------- G3 controls + G4 bench (added 2026-12-20) ----------

struct G0bStats {
    mae_rel_pct: f64,
    p99_e_pct: f64,
    max_e_pct: f64,
    max_abs: f64,
    patches: usize,
    none_mismatch: usize,
    pass: bool,
}

fn g0b_eval(
    fixture_dir: &PathBuf,
    tracks: &serde_json::Map<String, serde_json::Value>,
    spec_fn: &dyn Fn(&[f32]) -> verifier::Spec,
    patch_fn: &dyn Fn(&verifier::Spec, f64) -> Option<Vec<f64>>,
) -> G0bStats {
    let g0_tracks = ["mdb-modaljazz", "mdb-disco", "mdb-freejazz"];
    let mut all_e: Vec<f64> = Vec::new();
    let mut all_abs: Vec<f64> = Vec::new();
    let mut sum_abs = 0.0f64;
    let mut sum_py = 0.0f64;
    let mut none_mismatch = 0usize;
    let mut patches = 0usize;
    for track in g0_tracks {
        let info = &tracks[track];
        let pcm = verifier::read_f32_bin(&fixture_dir.join(track).join("pcm_f32.bin"));
        let py_spec = verifier::read_f64_bin(&fixture_dir.join(track).join("spec_f64.bin"));
        let py_patches = verifier::read_f64_bin(&fixture_dir.join(track).join("patches_f64.bin"));
        let spec = spec_fn(&pcm);
        let py_t = info["spec_shape"][1].as_u64().unwrap() as usize;
        if spec.n_frames == py_t {
            for b in 0..verifier::NBANDS {
                for t in 0..py_t {
                    let py = py_spec[b * py_t + t];
                    sum_abs += (spec.at(b, t) - py).abs();
                    sum_py += py.abs();
                }
            }
        }
        let events = info["events"].as_array().unwrap();
        let pw = verifier::NBANDS * verifier::PATCH_W;
        for (i, ev) in events.iter().enumerate() {
            let t = ev["t"].as_f64().unwrap();
            let py_patch = &py_patches[i * pw..(i + 1) * pw];
            let py_none = py_patch.iter().all(|v| v.is_nan());
            match patch_fn(&spec, t) {
                None => {
                    if !py_none {
                        none_mismatch += 1;
                    }
                }
                Some(p) => {
                    if py_none {
                        none_mismatch += 1;
                        continue;
                    }
                    patches += 1;
                    let py_max = py_patch.iter().fold(f64::MIN, |a, &b| a.max(b));
                    let mut mx = 0.0f64;
                    for j in 0..pw {
                        let d = (p[j] - py_patch[j]).abs();
                        if d > mx {
                            mx = d;
                        }
                        all_abs.push(d);
                    }
                    all_e.push(mx / (py_max + 1e-12));
                }
            }
        }
    }
    let e_sorted = sorted_abs(&all_e);
    let abs_sorted = sorted_abs(&all_abs);
    let mae_rel_pct = 100.0 * sum_abs / sum_py.max(1e-300);
    let p99_e = percentile_nearest_rank(&e_sorted, 0.99);
    let max_e = e_sorted.last().copied().unwrap_or(0.0);
    let max_abs = abs_sorted.last().copied().unwrap_or(0.0);
    let pass = mae_rel_pct <= 0.01 && p99_e <= 0.001 && max_e <= 0.005 && max_abs <= 1e-5 && none_mismatch == 0;
    G0bStats {
        mae_rel_pct,
        p99_e_pct: p99_e * 100.0,
        max_e_pct: max_e * 100.0,
        max_abs,
        patches,
        none_mismatch,
        pass,
    }
}

fn g0b_json(s: &G0bStats) -> serde_json::Value {
    serde_json::json!({
        "mae_rel_pct": s.mae_rel_pct, "p99_e_pct": s.p99_e_pct, "max_e_pct": s.max_e_pct,
        "max_abs_diff": s.max_abs, "patches_compared": s.patches,
        "patch_none_mismatch": s.none_mismatch, "g0b_pass": s.pass,
    })
}

struct G1Stats {
    p99: f64,
    max_dm: f64,
    over: usize,
    flips: Vec<serde_json::Value>,
    k_mismatch: usize,
    pass: bool,
}

fn g1_eval(
    fixture_dir: &PathBuf,
    tracks: &serde_json::Map<String, serde_json::Value>,
    variant: &verifier::VerifyVariant,
    spec_hop: usize,
) -> G1Stats {
    let mut dmargins: Vec<f64> = Vec::new();
    let mut flips: Vec<serde_json::Value> = Vec::new();
    let mut k_mismatch = 0usize;
    let mut names: Vec<&String> = tracks.keys().collect();
    names.sort();
    for track in names {
        let info = &tracks[track];
        let pcm = verifier::read_f32_bin(&fixture_dir.join(track).join("pcm_f32.bin"));
        let spec = if spec_hop == verifier::HOP {
            verifier::spectrogram(&pcm)
        } else {
            verifier::spectrogram_variant(&pcm, verifier::WindowKind::Symmetric, spec_hop)
        };
        let events = info["events"].as_array().unwrap();
        let kicks: Vec<(f64, f64)> = events
            .iter()
            .map(|e| (e["t"].as_f64().unwrap(), e["prob"].as_f64().unwrap()))
            .collect();
        let others = |name: &str| -> Vec<f64> {
            info["others"][name]
                .as_array()
                .map(|a| a.iter().map(|v| v.as_f64().unwrap()).collect())
                .unwrap_or_default()
        };
        let out = verifier::verify_from_spec_variant(&spec, &kicks, &others, &[], variant);
        let rust_k_raw = verifier::keep_count(&kicks.iter().map(|k| k.1).collect::<Vec<_>>());
        if rust_k_raw != info["K"].as_i64().unwrap() {
            k_mismatch += 1;
        }
        for (i, ev) in events.iter().enumerate() {
            let py_m = ev["margin"].as_f64().unwrap();
            let r = &out.events[i];
            dmargins.push((r.margin - py_m).abs());
            if r.kept != ev["kept"].as_bool().unwrap() {
                flips.push(serde_json::json!({
                    "track": track, "idx": i, "t": r.t,
                    "py_margin": py_m, "rust_margin": r.margin,
                    "dmargin": (r.margin - py_m).abs(),
                    "py_score": ev["score"], "rust_score": r.score,
                }));
            }
        }
    }
    let dm_sorted = sorted_abs(&dmargins);
    let p99 = percentile_nearest_rank(&dm_sorted, 0.99);
    let max_dm = dm_sorted.last().copied().unwrap_or(0.0);
    let over = dmargins.iter().filter(|&&d| d > 0.005).count();
    // G1 pass mirrors fixture_check::run criteria (flip audit simplified:
    // any flip with dmargin>0.001 fails audit; budget total<=5, per-track<=1)
    let mut per_track: std::collections::HashMap<String, usize> = Default::default();
    let mut audit_ok = true;
    for f in &flips {
        *per_track.entry(f["track"].as_str().unwrap().to_string()).or_default() += 1;
        if f["dmargin"].as_f64().unwrap() > 0.001 {
            audit_ok = false;
        }
    }
    if flips.len() > 5 || per_track.values().any(|&c| c > 1) {
        audit_ok = false;
    }
    let pass = p99 <= 0.005 && max_dm <= 0.02 && over <= 5 && k_mismatch == 0 && audit_ok;
    G1Stats { p99, max_dm, over, flips, k_mismatch, pass }
}

fn g1_json(s: &G1Stats) -> serde_json::Value {
    serde_json::json!({
        "p99_dmargin": s.p99, "max_dmargin": s.max_dm, "over_0_005": s.over,
        "k_mismatch_tracks": s.k_mismatch, "flip_count": s.flips.len(),
        "flips": s.flips, "g1_pass": s.pass,
    })
}

pub fn run_controls(fixture_dir: &PathBuf) {
    let manifest_text = std::fs::read_to_string(fixture_dir.join("manifest.json")).expect("read manifest");
    let manifest: serde_json::Value = serde_json::from_str(&manifest_text).expect("parse manifest");
    let tracks = manifest.as_object().expect("manifest object");
    let mut report = serde_json::Map::new();

    // NC1 periodic Hann
    let nc1 = g0b_eval(
        fixture_dir, tracks,
        &|pcm| verifier::spectrogram_variant(pcm, verifier::WindowKind::Periodic, verifier::HOP),
        &|spec, t| verifier::patch(spec, t),
    );
    eprintln!("NC1 periodic Hann: P99_e={:.4}% max_e={:.4}% max|d|={:.3e} g0b_pass={} (expect FAIL)", nc1.p99_e_pct, nc1.max_e_pct, nc1.max_abs, nc1.pass);
    report.insert("NC1_periodic_hann".into(), g0b_json(&nc1));

    // NC2 patch offset +1 frame
    let nc2 = g0b_eval(
        fixture_dir, tracks,
        &|pcm| verifier::spectrogram(pcm),
        &|spec, t| verifier::patch_variant(spec, t, verifier::HOP, 1),
    );
    eprintln!("NC2 patch+1frame: P99_e={:.4}% max_e={:.4}% max|d|={:.3e} g0b_pass={} (expect FAIL)", nc2.p99_e_pct, nc2.max_e_pct, nc2.max_abs, nc2.pass);
    report.insert("NC2_patch_offset_1frame".into(), g0b_json(&nc2));

    // NC6 hop=512 (spec + patch consistent)
    let nc6 = g0b_eval(
        fixture_dir, tracks,
        &|pcm| verifier::spectrogram_variant(pcm, verifier::WindowKind::Symmetric, 512),
        &|spec, t| verifier::patch_variant(spec, t, 512, 0),
    );
    eprintln!("NC6 hop512 G0: P99_e={:.4}% max_e={:.4}% g0b_pass={} (expect FAIL)", nc6.p99_e_pct, nc6.max_e_pct, nc6.pass);
    let mut v6 = verifier::VerifyVariant::new();
    v6.spec_hop = 512;
    let nc6g1 = g1_eval(fixture_dir, tracks, &v6, 512);
    eprintln!("NC6 hop512 G1: P99|dm|={:.4} max={:.4} flips={} g1_pass={}", nc6g1.p99, nc6g1.max_dm, nc6g1.flips.len(), nc6g1.pass);
    report.insert("NC6_hop512".into(), serde_json::json!({"g0": g0b_json(&nc6), "g1": g1_json(&nc6g1)}));

    // NC3 margin bias +0.006 on 1% (seed 42)
    let mut v3 = verifier::VerifyVariant::new();
    v3.margin_bias = Some((42, 0.01, 0.006));
    let nc3 = g1_eval(fixture_dir, tracks, &v3, verifier::HOP);
    eprintln!("NC3 bias: P99|dm|={:.6} max={:.6} over={} flips={} g1_pass={} (expect FAIL)", nc3.p99, nc3.max_dm, nc3.over, nc3.flips.len(), nc3.pass);
    report.insert("NC3_margin_bias_1pct".into(), g1_json(&nc3));

    // NC4 reversed tie-break; also list boundary ties from Python scores
    let mut v4 = verifier::VerifyVariant::new();
    v4.tie_break_reversed = true;
    let nc4 = g1_eval(fixture_dir, tracks, &v4, verifier::HOP);
    eprintln!("NC4 reversed tie-break: flips={} g1_pass={} (expect flips>0 / FAIL)", nc4.flips.len(), nc4.pass);
    let mut ties: Vec<serde_json::Value> = Vec::new();
    let mut names: Vec<&String> = tracks.keys().collect();
    names.sort();
    for track in names {
        let events = tracks[track]["events"].as_array().unwrap();
        let mut by_score: std::collections::HashMap<String, Vec<usize>> = Default::default();
        for (i, ev) in events.iter().enumerate() {
            by_score.entry(format!("{:.17}", ev["score"].as_f64().unwrap())).or_default().push(i);
        }
        for (s, idxs) in by_score.iter() {
            if idxs.len() > 1 {
                let kept_flags: Vec<bool> = idxs.iter().map(|&i| events[i]["kept"].as_bool().unwrap()).collect();
                if kept_flags.iter().any(|&k| k) && kept_flags.iter().any(|&k| !k) {
                    ties.push(serde_json::json!({"track": track, "score": s, "indices": idxs, "kept": kept_flags}));
                }
            }
        }
    }
    eprintln!("NC4 boundary tie groups (same score, mixed kept): {}", ties.len());
    report.insert("NC4_reversed_tie_break".into(), serde_json::json!({
        "g1": g1_json(&nc4), "boundary_tie_groups": ties,
    }));

    println!("{}", serde_json::to_string_pretty(&serde_json::Value::Object(report)).unwrap());
}

// ---------- G4 bench ----------

pub fn run_bench(product_dir: &PathBuf) {
    let bench_tracks = ["mdb-modaljazz", "mdb-disco", "mdb-freejazz", "mdb-gospel", "mdb-speedmetal"];
    let mut report = serde_json::Map::new();
    for track in bench_tracks {
        let tdir = product_dir.join(track);
        let stem = tdir.join("drums.wav");
        let text = std::fs::read_to_string(tdir.join("events.json")).expect("events.json");
        let doc: serde_json::Value = serde_json::from_str(&text).unwrap();
        let kicks: Vec<(f64, f64)> = doc["kicks"].as_array().unwrap().iter()
            .map(|e| (e["t"].as_f64().unwrap(), e["prob"].as_f64().unwrap())).collect();
        let others = |name: &str| -> Vec<f64> {
            doc["others"][name].as_array().map(|a| a.iter().map(|v| v.as_f64().unwrap()).collect()).unwrap_or_default()
        };
        let mut decode_ms = Vec::new();
        let mut spec_ms = Vec::new();
        let mut verify_ms = Vec::new();
        let mut total_ms = Vec::new();
        for rep in 0..6 {
            let t0 = std::time::Instant::now();
            let (pcm, sr, _tag) = verifier::decode_stem_mono(&stem);
            let pcm = crate::resample_to_44100(&pcm, sr);
            let t1 = std::time::Instant::now();
            let spec = verifier::spectrogram(&pcm);
            let t2 = std::time::Instant::now();
            let out = verifier::verify_from_spec(&spec, &kicks, &others, &[]);
            let t3 = std::time::Instant::now();
            std::hint::black_box(&out);
            if rep > 0 {
                decode_ms.push((t1 - t0).as_secs_f64() * 1000.0);
                spec_ms.push((t2 - t1).as_secs_f64() * 1000.0);
                verify_ms.push((t3 - t2).as_secs_f64() * 1000.0);
                total_ms.push((t3 - t0).as_secs_f64() * 1000.0);
            }
        }
        let stats = |v: &Vec<f64>| {
            let mut s = v.clone();
            s.sort_by(|a, b| a.partial_cmp(b).unwrap());
            (s[s.len() / 2], s[s.len() - 1])
        };
        let (d_med, d_p95) = stats(&decode_ms);
        let (s_med, s_p95) = stats(&spec_ms);
        let (v_med, v_p95) = stats(&verify_ms);
        let (t_med, t_p95) = stats(&total_ms);
        eprintln!("BENCH {track}: decode med={d_med:.1}ms spec med={s_med:.1}ms verify med={v_med:.1}ms total med={t_med:.1}ms p95={t_p95:.1}ms");
        report.insert(track.to_string(), serde_json::json!({
            "decode_ms": {"median": d_med, "p95": d_p95, "runs": decode_ms},
            "spec_ms": {"median": s_med, "p95": s_p95, "runs": spec_ms},
            "verify_ms": {"median": v_med, "p95": v_p95, "runs": verify_ms},
            "total_ms": {"median": t_med, "p95": t_p95, "runs": total_ms},
            "verifier_only_ms": {"median": s_med + v_med},
        }));
    }
    println!("{}", serde_json::to_string_pretty(&serde_json::Value::Object(report)).unwrap());
}
