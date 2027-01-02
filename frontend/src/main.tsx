import React from "react";
import ReactDOM from "react-dom/client";
import "./style.css";
import { createSource } from "@audio-ui/react/source";
import DrumPianoRoll from "./DrumPianoRoll";
import DrumStaff from "./DrumStaff";
import type { RollCommit } from "./drumRoll";
import type { PlayheadSource } from "./playback";
import WaveformPanel, { type WaveformPanelHandle } from "./WaveformPanel";

type DrumEvent = {
  id: string;
  time_seconds: number;
  instrument: string;
  velocity: number;
  manually_corrected: boolean;
  /** Verifier margin score; present on suppressed events. */
  verifier_score?: number | null;
  articulation?: "accent"|"ghost"|"flam"|"roll"|"rimshot"|"cross_stick"|"choke"|"bell"|"half_open"|null;
};

type Performance = {
  duration_seconds: number;
  events: DrumEvent[];
  /** Kick events the render verifier suppressed (absent in old files). */
  suppressed_events?: DrumEvent[];
  /** "applied" | "skipped: <reason>" | "fallback: <reason>". */
  verifier_status?: string;
  tempo_map?: { time_seconds: number; bpm: number; numerator: number; denominator: number }[];
};

type SavedProject = {
  id: string;
  original_filename: string;
  created_at: string;
  status: string;
  latest_job_id: string | null;
  latest_job_status: string | null;
};

type AnalysisSummary = {
  jobId: string;
  projectId: string;
  durationSeconds: number;
  totalEvents: number;
  instruments: Record<string, number>;
  events: DrumEvent[];
  suppressedEvents: DrumEvent[];
  verifierStatus: string;
  bpm: number;
  tempoMap: NonNullable<Performance["tempo_map"]>;
};

const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "http://127.0.0.1:8000";
const TIMELINE_LANES = [
  "kick", "snare", "closed_hihat", "open_hihat", "ride", "crash",
  "high_tom", "mid_tom", "low_tom", "pedal_hihat", "other",
];
const INSTRUMENTS = [
  "kick", "snare", "closed_hihat", "open_hihat", "pedal_hihat",
  "ride", "crash", "high_tom", "mid_tom", "low_tom", "other",
];

function responseError(data: Record<string, unknown>, fallback: string): string {
  if (typeof data.detail === "string") return data.detail;
  if (data.detail) return JSON.stringify(data.detail);
  return fallback;
}

function summarizePerformance(
  jobId: string,
  projectId: string,
  performance: Performance,
): AnalysisSummary {
  const instruments: Record<string, number> = {};
  for (const event of performance.events) {
    instruments[event.instrument] = (instruments[event.instrument] ?? 0) + 1;
  }
  return {
    jobId,
    projectId,
    durationSeconds: performance.duration_seconds,
    totalEvents: performance.events.length,
    instruments,
    events: [...performance.events].sort((a, b) => a.time_seconds - b.time_seconds),
    suppressedEvents: [...(performance.suppressed_events ?? [])].sort((a, b) => a.time_seconds - b.time_seconds),
    verifierStatus: performance.verifier_status ?? "",
    bpm: performance.tempo_map?.[0]?.bpm ?? 120,
    tempoMap: performance.tempo_map ?? [],
  };
}

type TimelineBeat = { time: number; isBar: boolean };

function buildTimelineBeats(duration: number, tempoMap: AnalysisSummary["tempoMap"]): TimelineBeat[] {
  const changes = [...tempoMap].sort((a, b) => a.time_seconds - b.time_seconds);
  const boundaries = [0, ...changes.filter((change) => change.time_seconds > 0).map((change) => change.time_seconds)];
  const beats: TimelineBeat[] = [];
  let beatsIntoBar = 0;
  let previousSignature = "";
  for (let segment = 0; segment < boundaries.length; segment += 1) {
    const start = boundaries[segment];
    const end = boundaries[segment + 1] ?? duration;
    const active = [...changes].reverse().find((change) => change.time_seconds <= start);
    const bpm = active?.bpm ?? 120;
    const numerator = active?.numerator ?? 4;
    const denominator = active?.denominator ?? 4;
    const signature = numerator + "/" + denominator;
    const beatSeconds = 60 / bpm;
    const beatsPerBar = numerator * 4 / denominator;
    if (signature !== previousSignature) beatsIntoBar = 0;
    previousSignature = signature;
    const segmentBeatCount = Math.max(0, Math.ceil((end - start) / beatSeconds));
    for (let beat = 0; beat < segmentBeatCount; beat += 1) {
      const time = start + beat * beatSeconds;
      if (time >= end - 0.000001 || time > duration) break;
      beats.push({ time, isBar: beatsIntoBar < 0.000001 });
      beatsIntoBar += 1;
      if (beatsIntoBar >= beatsPerBar - 0.000001) beatsIntoBar = 0;
    }
  }
  if (beats.length === 0 || beats[0].time > 0.000001) beats.unshift({ time: 0, isBar: true });
  return beats;
}

/** Tempo x2 / 1/2 toggle: three gears anchored to the analysis tempo
 * (half / original / double). The backend clamps, so the buttons only
 * reflect the current gear; a click at a limit is a server-side no-op. */
function TempoToggle({ bpm, ratio, disabled, onChange }: {
  bpm: number;
  ratio: number;
  disabled: boolean;
  onChange: (factor: 2 | 0.5) => void;
}) {
  const gear = ratio >= 2 ? "原始速度的 ×2" : ratio <= 0.5 ? "原始速度的 ×½" : "原始速度";
  return (
    <span className="tempo-toggle" aria-label="速度倍速切换">
      <span className="tempo-toggle-bpm">{bpm.toFixed(1)} BPM</span>
      <button type="button" disabled={disabled || ratio >= 2} onClick={() => onChange(2)} title="速度 ×2（速度减半误判时用）">×2</button>
      <button type="button" disabled={disabled || ratio <= 0.5} onClick={() => onChange(0.5)} title="速度 ×½（速度翻倍误判时用）">½</button>
      <small className="tempo-gear">{gear}</small>
    </span>
  );
}

function stageLabel(stage?: string): string {
  return ({ queued: "排队等待", starting: "启动引擎", transcribing: "分离鼓轨并识别鼓件", saving: "保存鼓谱", completed: "完成", failed: "失败" } as Record<string, string>)[stage ?? ""] ?? "处理中";
}

function App() {
  const [file, setFile] = React.useState<File | null>(null);
  const [message, setMessage] = React.useState("选择一首完整歌曲，上传后启动鼓谱分析。");
  const [busy, setBusy] = React.useState(false);
  const [saving, setSaving] = React.useState(false);
  const [summary, setSummary] = React.useState<AnalysisSummary | null>(null);
  const [projects, setProjects] = React.useState<SavedProject[]>([]);
  const [newTime, setNewTime] = React.useState("0");
  const [newInstrument, setNewInstrument] = React.useState("kick");
  const [newVelocity, setNewVelocity] = React.useState("96");
  const [pdfMeasuresPerSystem, setPdfMeasuresPerSystem] = React.useState<"4" | "5">("4");
  const [exportTarget, setExportTarget] = React.useState<"drum-score" | "source-audio">("drum-score");
  const [exportFormat, setExportFormat] = React.useState<"midi" | "musicxml" | "pdf" | "csv">("midi");
  const [exportInstrument, setExportInstrument] = React.useState("all");
  const [quantizeSubdivision, setQuantizeSubdivision] = React.useState("1/16");
  const [quantizeStrength, setQuantizeStrength] = React.useState(100);
  const [quantizePreview, setQuantizePreview] = React.useState<Performance | null>(null);
  const [history, setHistory] = React.useState({ current_revision: 0, can_undo: false, can_redo: false });
  const [tempoRatio, setTempoRatio] = React.useState(1);
  const [selectedEventId, setSelectedEventId] = React.useState<string | null>(null);
  const [audioTime, setAudioTime] = React.useState(0);
  const [audioDuration, setAudioDuration] = React.useState(0);
  const [audioPlaying, setAudioPlaying] = React.useState(false);
  const [loopEnabled, setLoopEnabled] = React.useState(false);
  const [loopStart, setLoopStart] = React.useState(0);
  const [loopEnd, setLoopEnd] = React.useState(0);
  const [metronomeEnabled, setMetronomeEnabled] = React.useState(false);
  const [activeEventId, setActiveEventId] = React.useState<string | null>(null);
  const [hiddenLanes, setHiddenLanes] = React.useState<string[]>([]);
  const [soloLane, setSoloLane] = React.useState<string | null>(null);
  const [eventTableOpen, setEventTableOpen] = React.useState(false);
  const [selectedEventIds, setSelectedEventIds] = React.useState<string[]>([]);
  const [batchTimeOffset, setBatchTimeOffset] = React.useState("0.010");
  const [batchInstrument, setBatchInstrument] = React.useState("crash");
  const [jobProgress, setJobProgress] = React.useState<{ stage: string; progress: number } | null>(null);
  const clipboardRef = React.useRef<{ dt: number; instrument: string; velocity: number }[]>([]);
  const [duplicateInterval, setDuplicateInterval] = React.useState("1.000");
  const [duplicateRepeatCount, setDuplicateRepeatCount] = React.useState("1");
  const [sourceBarNumber, setSourceBarNumber] = React.useState("1");
  const [targetBarNumber, setTargetBarNumber] = React.useState("2");
  const [timelineSelectionBox, setTimelineSelectionBox] = React.useState<{
    startTime: number; endTime: number; startLane: string; endLane: string;
  } | null>(null);
  const [annotationMode, setAnnotationMode] = React.useState(false);
  /** Render-verifier UI state. The app has no persisted-settings
   * mechanism (zoom is in-memory per project), so these toggles are
   * local UI state only. Turning the verifier off restores every
   * suppressed event through the normal commit pathway (one undoable
   * history revision), so display and backend exports agree. */
  const [verifierEnabled, setVerifierEnabled] = React.useState(true);
  const [showSuppressed, setShowSuppressed] = React.useState(true);
  const [selectedGhostId, setSelectedGhostId] = React.useState<string | null>(null);
  const [annotationDoneBars, setAnnotationDoneBars] = React.useState<number[]>([]);
  const [annotationNote, setAnnotationNote] = React.useState("");
  const [projectFile, setProjectFile] = React.useState<File | null>(null);
  /** Shared zoom (P0-2) in px/s, null = fit the width: one state for the
   * roll, staff and waveform, so they zoom together. Remembered per
   * project (see applyZoom / refreshPerformance). */
  const [zoom, setZoom] = React.useState<number | null>(null);
  const zoomByProjectRef = React.useRef(new Map<string, number | null>());
  /** Shared playhead (P0-1/P0-2): a live source published outside React
   * (see playback.ts). The <audio> element is the only clock — the
   * effects below mirror its currentTime into this source; the source
   * itself never ticks on its own. */
  const playheadSource: PlayheadSource = React.useMemo(() => createSource(0), []);
  const [timelineDragDelta, setTimelineDragDelta] = React.useState(0);
  const timelineDragRef = React.useRef<{
    mode: "select" | "move"; pointerId: number; startX: number; startY: number;
    startTime: number; currentTime: number; startLane: string; currentLane: string;
    trackLeft: number; trackWidth: number; eventIds: string[]; moved: boolean;
  } | null>(null);
  const suppressTimelineClickRef = React.useRef(false);
  const audioRef = React.useRef<HTMLAudioElement | null>(null);
  const waveformRef = React.useRef<WaveformPanelHandle | null>(null);
  const audioContextRef = React.useRef<AudioContext | null>(null);
  const lastMetronomeBeatRef = React.useRef(-1);
  const visibleLanesForBox = (box: { startLane: string; endLane: string }, hidden: string[], lanes: string[]) => {
    const visible = lanes.filter((lane) => !hidden.includes(lane));
    const first = visible.indexOf(box.startLane);
    const last = visible.indexOf(box.endLane);
    return visible.slice(Math.min(first, last), Math.max(first, last) + 1);
  };
  const timelineBeats = React.useMemo(
    () => summary ? buildTimelineBeats(summary.durationSeconds, summary.tempoMap) : [],
    [summary],
  );
  // Waveform bar grid: the same bar derivation the copy-bar tool uses —
  // bar-start beats from the tempo map, plus the duration as final boundary.
  const waveformBars = React.useMemo(() => {
    if (!summary) return [];
    const starts = timelineBeats.filter((beat) => beat.isBar).map((beat) => beat.time);
    if (!starts.length || starts[0] > 0.000001) starts.unshift(0);
    const boundaries = [...starts, summary.durationSeconds];
    return boundaries.slice(0, -1).map((start, index) => {
      const active=[...summary.tempoMap].reverse().find(c=>c.time_seconds<=start+0.000001);
      return { number:index+1, start, end:boundaries[index+1], numerator:active?.numerator??4, denominator:active?.denominator??4 };
    });
  }, [summary, timelineBeats]);
  const activeLoopEnd = loopEnd || audioDuration || summary?.durationSeconds || 0;
  const loopRangeValid = activeLoopEnd > loopStart;
  /** Lanes actually shown in the roll, timeline and waveform markers.
   * Solo wins over hidden; the model (events, table, exports) is untouched. */
  const effectiveVisibleLanes = React.useMemo(
    () => (soloLane ? [soloLane] : TIMELINE_LANES.filter((lane) => !hiddenLanes.includes(lane))),
    [soloLane, hiddenLanes],
  );
  const visibleEvents = React.useMemo(
    () => (summary ? summary.events.filter((event) => effectiveVisibleLanes.includes(event.instrument)) : []),
    [summary, effectiveVisibleLanes],
  );
  /** Suppressed events still worth showing as ghosts: verifier on,
   * ghosts visible, and not already restored (a restored event comes
   * back through refreshPerformance as a real event at the same time,
   * while the backend may keep listing it as suppressed). */
  const ghostEvents = React.useMemo(() => {
    if (!summary || !verifierEnabled || !showSuppressed) return [];
    return summary.suppressedEvents.filter(
      (ghost) => !summary.events.some(
        (event) => event.instrument === ghost.instrument
          && Math.abs(event.time_seconds - ghost.time_seconds) <= 0.002,
      ),
    );
  }, [summary, verifierEnabled, showSuppressed]);
  const visibleGhostEvents = React.useMemo(
    () => ghostEvents.filter((event) => effectiveVisibleLanes.includes(event.instrument)),
    [ghostEvents, effectiveVisibleLanes],
  );
  const selectedGhost = ghostEvents.find((event) => event.id === selectedGhostId) ?? null;
  const verifierNotice = summary && (summary.verifierStatus.startsWith("skipped") || summary.verifierStatus.startsWith("fallback"))
    ? summary.verifierStatus
    : null;
  /** Shared zoom setter: records the zoom against the current project so
   * switching projects restores each project's own zoom. */
  const applyZoom = (next: number | null) => {
    if (summary) zoomByProjectRef.current.set(summary.projectId, next);
    setZoom(next);
  };

  /** Playback clock (P0-2): while the <audio> element plays, mirror its
   * currentTime into the shared playhead source every animation frame.
   * The source notifies subscribers directly in the DOM, so the roll
   * playhead moves at 60fps without re-rendering any React component. */
  React.useEffect(() => {
    if (!audioPlaying) return;
    let frame = 0;
    const tick = () => {
      const audio = audioRef.current;
      if (audio && !audio.paused) playheadSource.set(audio.currentTime);
      frame = window.requestAnimationFrame(tick);
    };
    frame = window.requestAnimationFrame(tick);
    return () => window.cancelAnimationFrame(frame);
  }, [audioPlaying, playheadSource]);

  /** Seeks and jumps while paused (slider, A / D keys, bar buttons,
   * restore): push the new time into the source so the roll, staff and
   * waveform follow even without playback running. */
  React.useEffect(() => {
    playheadSource.set(audioTime);
  }, [audioTime, playheadSource]);

  React.useEffect(() => {
    if (!audioPlaying || !loopEnabled || !loopRangeValid) return;
    let frame = 0;
    const enforceLoop = () => {
      const audio = audioRef.current;
      if (audio && !audio.paused && audio.currentTime >= activeLoopEnd) {
        audio.currentTime = loopStart;
        lastMetronomeBeatRef.current = -1;
      }
      frame = window.requestAnimationFrame(enforceLoop);
    };
    frame = window.requestAnimationFrame(enforceLoop);
    return () => window.cancelAnimationFrame(frame);
  }, [activeLoopEnd, audioPlaying, loopEnabled, loopRangeValid, loopStart]);
  React.useEffect(() => {
    if (!metronomeEnabled || !audioPlaying) return;
    let frame = 0;
    const tick = () => {
      const audio = audioRef.current;
      const context = audioContextRef.current;
      if (audio && !audio.paused && context && timelineBeats.length) {
        const time = audio.currentTime;
        let beatIndex = -1;
        for (let index = 0; index < timelineBeats.length; index += 1) {
          if (timelineBeats[index].time <= time + 0.005) beatIndex = index;
          else break;
        }
        if (beatIndex < lastMetronomeBeatRef.current) lastMetronomeBeatRef.current = -1;
        if (beatIndex >= 0 && beatIndex !== lastMetronomeBeatRef.current) {
          const beat = timelineBeats[beatIndex];
          const oscillator = context.createOscillator();
          const gain = context.createGain();
          oscillator.frequency.value = beat.isBar ? 1320 : 880;
          gain.gain.setValueAtTime(0.0001, context.currentTime);
          gain.gain.exponentialRampToValueAtTime(0.12, context.currentTime + 0.004);
          gain.gain.exponentialRampToValueAtTime(0.0001, context.currentTime + 0.055);
          oscillator.connect(gain);
          gain.connect(context.destination);
          oscillator.start();
          oscillator.stop(context.currentTime + 0.06);
          lastMetronomeBeatRef.current = beatIndex;
        }
      }
      frame = window.requestAnimationFrame(tick);
    };
    frame = window.requestAnimationFrame(tick);
    return () => window.cancelAnimationFrame(frame);
  }, [audioPlaying, metronomeEnabled, timelineBeats]);

  React.useEffect(() => () => {
    if (audioContextRef.current) void audioContextRef.current.close();
  }, []);

  function toggleMetronome() {
    if (!audioContextRef.current) audioContextRef.current = new window.AudioContext();
    if (audioContextRef.current.state === "suspended") void audioContextRef.current.resume();
    lastMetronomeBeatRef.current = -1;
    setMetronomeEnabled((enabled) => !enabled);
  }

  async function loadProjects() {
    try {
      const response = await fetch(`${API_BASE}/api/projects?limit=30`);
      if (!response.ok) return;
      const result = await response.json() as { projects?: SavedProject[] };
      setProjects(result.projects ?? []);
    } catch {
      // The API may not be running yet when the workspace first mounts.
    }
  }

  async function restoreProject(projectId: string) {
    if (!projectId) return;
    const project = projects.find((item) => item.id === projectId);
    if (!project) {
      setMessage("找不到该项目，请刷新项目列表。");
      return;
    }
    setSaving(true);
    setSummary(null);
    audioRef.current?.pause();
    setLoopEnabled(false);
    setMetronomeEnabled(false);
    setLoopStart(0);
    setLoopEnd(0);
    setAudioTime(0);
    setAudioDuration(0);
    setSelectedEventId(null);
    setActiveEventId(null);
    setSelectedEventIds([]);
    try {
      let jobId = project.latest_job_id;
      let completed = project.latest_job_status === "completed";
      if (!jobId || project.latest_job_status === "failed") {
        setMessage(project.latest_job_status === "failed" ? "上次分析失败，正在重新启动…" : "正在为该项目启动分析…");
        const startedResponse = await fetch(`${API_BASE}/api/projects/${projectId}/analyze`, { method: "POST" });
        const started = await startedResponse.json() as { job_id?: string; detail?: unknown };
        if (!startedResponse.ok || !started.job_id) {
          throw new Error(responseError(started as Record<string, unknown>, "无法重新启动分析任务。"));
        }
        jobId = started.job_id;
        completed = false;
      }
      for (let attempt = 0; attempt < 180 && !completed; attempt += 1) {
        await new Promise((resolve) => window.setTimeout(resolve, 1500));
        const response = await fetch(`${API_BASE}/api/analysis-jobs/${jobId}`);
        const job = await response.json() as { status?: string; error_message?: string | null; stage?: string; progress?: number };
        if (!response.ok) throw new Error("无法恢复分析任务状态。");
        if (job.status === "failed") throw new Error(job.error_message ?? "该项目的分析任务失败。");
        completed = job.status === "completed";
        if (job.stage) setJobProgress({ stage: job.stage, progress: job.progress ?? 0 });
        setMessage(completed ? "分析完成，正在恢复鼓谱…" : `分析中：${stageLabel(job.stage)} ${job.progress ?? 0}%`);
      }
      if (!completed) throw new Error("分析仍在后台运行；请稍后刷新项目列表并重试。");
      await refreshPerformance(projectId, jobId);
      await loadProjects();
      setMessage(`已恢复项目：${project.original_filename}`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "恢复项目失败");
    } finally {
      setSaving(false);
    }
  }

  React.useEffect(() => {
    void loadProjects();
  }, []);

  async function deleteCurrentProject() {
    if (!summary || saving || busy) return;
    const projectId = summary.projectId;
    if (!window.confirm("确定删除当前项目？原始音频、转写结果和编辑历史都会被永久删除。")) return;
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${projectId}`, { method: "DELETE" });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "删除项目失败"));
      audioRef.current?.pause();
      setSummary(null);
      setAudioPlaying(false);
      setAudioTime(0);
      setAudioDuration(0);
      setLoopEnabled(false);
      setMetronomeEnabled(false);
      setSelectedEventId(null);
      setActiveEventId(null);
      setSelectedEventIds([]);
      setQuantizePreview(null);
      setHistory({ current_revision: 0, can_undo: false, can_redo: false });
      await loadProjects();
      setMessage("项目及其音频、分析产物和编辑历史已删除。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "删除项目失败");
    } finally {
      setSaving(false);
    }
  }

  async function uploadAndAnalyze() {
    if (!file) return;
    setBusy(true);
    audioRef.current?.pause();
    setSummary(null);
    setAudioPlaying(false);
    setLoopEnabled(false);
    setLoopStart(0);
    setLoopEnd(0);
    setMetronomeEnabled(false);
    setAudioTime(0);
    setAudioDuration(0);
    setSelectedEventId(null);
    setActiveEventId(null);
    setSelectedEventIds([]);
    setMessage("正在上传音频…");
    try {
      const body = new FormData();
      body.append("audio", file);
      const uploadResponse = await fetch(`${API_BASE}/api/projects`, {
        method: "POST",
        body,
      });
      const project = await uploadResponse.json() as Record<string, unknown>;
      if (!uploadResponse.ok) throw new Error(responseError(project, "上传失败"));
      const projectId = String(project.id);

      setMessage("上传完成，正在创建分析任务…");
      const startResponse = await fetch(
        `${API_BASE}/api/projects/${projectId}/analyze`,
        { method: "POST" },
      );
      const started = await startResponse.json() as Record<string, unknown>;
      if (!startResponse.ok) throw new Error(responseError(started, "无法启动分析"));
      const jobId = String(started.job_id);
      setMessage("分析任务已排队，正在识别鼓件…");

      let completed = false;
      for (let attempt = 0; attempt < 180; attempt += 1) {
        await new Promise((resolve) => window.setTimeout(resolve, 1500));
        const jobResponse = await fetch(`${API_BASE}/api/analysis-jobs/${jobId}`);
        const job = await jobResponse.json() as {
          status?: string; error_message?: string | null; stage?: string; progress?: number;
        };
        if (!jobResponse.ok) throw new Error("无法读取分析任务状态");
        if (job.status === "failed") {
          throw new Error(job.error_message ?? "鼓谱分析失败，请检查后端引擎配置。");
        }
        if (job.status === "completed") {
          completed = true;
          break;
        }
        if (job.stage) setJobProgress({ stage: job.stage, progress: job.progress ?? 0 });
        setMessage(`分析中：${stageLabel(job.stage)} ${job.progress ?? 0}%`);
      }
      if (!completed) throw new Error("分析耗时较长，任务仍在后台运行；请稍后刷新项目结果。");

      await refreshPerformance(projectId, jobId);
      await loadProjects();
      setMessage(`分析完成：项目 ${projectId}`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "处理失败，请检查后端服务。");
    } finally {
      setBusy(false);
    }
  }

  async function refreshPerformance(projectId: string, jobId: string) {
    const response = await fetch(`${API_BASE}/api/projects/${projectId}/performance`);
    const result = await response.json() as { performance?: Performance };
    if (!response.ok || !result.performance) {
      throw new Error("无法读取标准鼓事件结果。");
    }
    setSummary(summarizePerformance(jobId, projectId, result.performance));
    setZoom(zoomByProjectRef.current.get(projectId) ?? null);
    setQuantizePreview(null);
    setSelectedEventIds([]);
    setSelectedGhostId(null);
    const tempoResponse = await fetch(`${API_BASE}/api/projects/${projectId}/tempo`);
    if (tempoResponse.ok) {
      const tempo = await tempoResponse.json() as { ratio?: number };
      if (typeof tempo.ratio === "number") setTempoRatio(tempo.ratio);
    }
    const historyResponse = await fetch(`${API_BASE}/api/projects/${projectId}/history`);
    if (historyResponse.ok) setHistory(await historyResponse.json());
  }

  async function moveHistory(direction: "undo" | "redo") {
    if (!summary) return;
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/${direction}`, { method: "POST" });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, `${direction} 操作失败`));
      await refreshPerformance(summary.projectId, summary.jobId);
      setMessage(direction === "undo" ? "已撤销上一步，MIDI 已同步。" : "已重做上一步，MIDI 已同步。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "历史操作失败");
    } finally {
      setSaving(false);
    }
  }

  /** Tempo x2 / 1/2 toggle: scales the tempo map (never the event times),
   * saves a normal undoable history revision, then refreshes so the roll,
   * timeline, waveform bars and staff all re-derive from the new tempo. */
  async function changeTempo(factor: 2 | 0.5) {
    if (!summary || saving) return;
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/tempo`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ factor }),
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "切换速度失败"));
      if (typeof result.ratio === "number") setTempoRatio(result.ratio);
      await refreshPerformance(summary.projectId, summary.jobId);
      const bpm = typeof result.bpm === "number" ? result.bpm : summary.bpm;
      setMessage(`速度已切换：${bpm.toFixed(1)} BPM（原始速度的 ×${result.ratio ?? 1}），小节网格、MIDI 与谱面已同步。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "切换速度失败");
    } finally {
      setSaving(false);
    }
  }

  React.useEffect(() => {
    const handleEditorHistoryShortcut = (event: KeyboardEvent) => {
      if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
      const target = event.target;
      if (target instanceof HTMLElement && (
        target.isContentEditable ||
        target.closest("input, textarea, select, [contenteditable='true']")
      )) return;
      const key = event.key.toLowerCase();
      const undo = key === "z" && !event.shiftKey;
      const redo = (key === "z" && event.shiftKey) || key === "y";
      if ((!undo && !redo) || !summary || saving) return;
      event.preventDefault();
      void moveHistory(undo ? "undo" : "redo");
    };
    window.addEventListener("keydown", handleEditorHistoryShortcut);
    return () => window.removeEventListener("keydown", handleEditorHistoryShortcut);
  }, [summary, saving]);

  // A / D: jump the playhead to the previous / next hit (signal-style
  // neighbour navigation). Ignored while typing in a field.
  React.useEffect(() => {
    const handleHitNavigation = (event: KeyboardEvent) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const target = event.target;
      if (target instanceof HTMLElement && (
        target.isContentEditable ||
        target.closest("input, textarea, select, [contenteditable='true']")
      )) return;
      const key = event.key.toLowerCase();
      if ((key !== "a" && key !== "d") || !summary) return;
      const time = audioRef.current?.currentTime ?? audioTime;
      const times = summary.events.map((item) => item.time_seconds).sort((x, y) => x - y);
      const next = key === "d"
        ? times.find((item) => item > time + 0.005)
        : [...times].reverse().find((item) => item < time - 0.005);
      if (next === undefined) return;
      event.preventDefault();
      if (audioRef.current) audioRef.current.currentTime = next;
      setAudioTime(next);
      waveformRef.current?.seek(next);
    };
    window.addEventListener("keydown", handleHitNavigation);
    return () => window.removeEventListener("keydown", handleHitNavigation);
  }, [summary, audioTime]);

  React.useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target;
      if (target instanceof HTMLElement && (target.isContentEditable ||
        target.closest("input, textarea, select, [contenteditable='true']"))) return;
      const key = event.key.toLowerCase();
      if ((event.ctrlKey || event.metaKey) && !event.altKey && summary && !saving) {
        if (key === "c" && selectedEventIds.length) { event.preventDefault(); copySelected(); }
        else if (key === "v") { event.preventDefault(); void pasteClipboard(); }
        else if (key === "a") { event.preventDefault(); setSelectedEventIds(summary.events.map((e) => e.id)); }
        else if (key === "d" && selectedEventIds.length) { event.preventDefault(); void duplicateSelectedEvents(); }
        return;
      }
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (key === " " && !(target instanceof HTMLButtonElement)) {
        event.preventDefault();
        if (audioRef.current) { if (audioRef.current.paused) void audioRef.current.play(); else audioRef.current.pause(); }
      } else if ((key === "delete" || key === "backspace") && summary && selectedEventIds.length && !saving) {
        event.preventDefault(); void batchDeleteEvents();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  async function editEvent(eventId: string, changes: Partial<Pick<DrumEvent, "time_seconds" | "instrument" | "velocity">>) {
    if (!summary) return;
    setSaving(true);
    try {
      const response = await fetch(
        `${API_BASE}/api/projects/${summary.projectId}/events/${eventId}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(changes),
        },
      );
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "无法保存鼓事件"));
      await refreshPerformance(summary.projectId, summary.jobId);
      setMessage("鼓事件已更新，MIDI 下载也已同步。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "保存鼓事件失败");
    } finally {
      setSaving(false);
    }
  }

  async function addEventAt(timeSeconds: number, instrument: string, velocity: number) {
    if (!summary) return;
    const response = await fetch(
      `${API_BASE}/api/projects/${summary.projectId}/events`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          time_seconds: timeSeconds,
          instrument,
          velocity,
        }),
      },
    );
    const result = await response.json() as Record<string, unknown>;
    if (!response.ok) throw new Error(responseError(result, "无法添加鼓事件"));
  }

  async function addEvent() {
    if (!summary) return;
    setSaving(true);
    try {
      await addEventAt(Number(newTime), newInstrument, Number(newVelocity));
      await refreshPerformance(summary.projectId, summary.jobId);
      setMessage("已添加手动鼓事件。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "添加鼓事件失败");
    } finally {
      setSaving(false);
    }
  }

  /** Persist one piano-roll / staff gesture as ONE history revision:
   * the whole commit (added + changed + removed) goes through the
   * atomic /events/commit endpoint, so one gesture is one Ctrl+Z step
   * instead of one step per sub-call. */
  async function handleRollCommit(commit: RollCommit) {
    if (!summary) return;
    if (!commit.added.length && !commit.changed.length && !commit.removed.length) return;
    setSaving(true);
    try {
      const projectId = summary.projectId;
      const response = await fetch(`${API_BASE}/api/projects/${projectId}/events/commit`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          added: commit.added,
          changed: commit.changed.map((patch) => ({
            event_id: patch.eventId,
            ...patch.changes,
          })),
          removed: commit.removed,
        }),
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "钢琴卷帘保存失败"));
      await refreshPerformance(projectId, summary.jobId);
      setSelectedEventIds((current) => current.filter((id) => !commit.removed.includes(id)));
      setMessage(
        `钢琴卷帘已保存：新增 ${commit.added.length} 个，修改 ${commit.changed.length} 个，删除 ${commit.removed.length} 个；一条历史记录，MIDI 已同步。`,
      );
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "钢琴卷帘保存失败");
      if (summary) await refreshPerformance(summary.projectId, summary.jobId);
    } finally {
      setSaving(false);
    }
  }

  /** Restore suppressed events through the same atomic commit pathway
   * as roll gestures: each becomes a manual event (manually_corrected
   * server-side), one history revision, exports pick it up. */
  async function restoreSuppressedEvents(targets: DrumEvent[]) {
    if (!summary || !targets.length) return;
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/events/commit`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          added: targets.map((event) => ({
            time_seconds: event.time_seconds,
            instrument: event.instrument,
            velocity: event.velocity,
          })),
          changed: [],
          removed: [],
        }),
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "恢复抑制项失败"));
      await refreshPerformance(summary.projectId, summary.jobId);
      setSelectedGhostId(null);
      setMessage(targets.length === 1
        ? `已恢复抑制的 ${targets[0].instrument}（${targets[0].time_seconds.toFixed(3)}s），记为人工修订，导出已包含。`
        : `已恢复全部 ${targets.length} 个抑制项，记为人工修订，导出已包含；一条历史记录，可撤销。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "恢复抑制项失败");
    } finally {
      setSaving(false);
    }
  }

  /** Verifier off = suppressed events count as normal events again.
   * Implemented as a restore-all commit so backend exports (MIDI /
   * MusicXML / PDF / CSV / project file) include them too; turning it
   * back on only re-arms the display — re-suppression happens on the
   * next analysis run, and restored (manual) events are never
   * re-suppressed. */
  function toggleVerifier(enabled: boolean) {
    setVerifierEnabled(enabled);
    if (!enabled && summary && ghostEvents.length) {
      void restoreSuppressedEvents(ghostEvents);
    } else if (enabled) {
      setMessage("验证器已开启：抑制会在下一次分析时重新应用；已恢复的人工鼓点不会再被抑制。");
    }
  }

  async function downloadSourceAudio() {
    if (!summary) return;
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/audio`);
      if (!response.ok) throw new Error("下载原始音频失败");
      const blob = await response.blob();
      const mime = blob.type.toLowerCase();
      const extension = mime.includes("mpeg") ? "mp3"
        : mime.includes("wav") ? "wav"
        : mime.includes("flac") ? "flac"
        : mime.includes("ogg") ? "ogg"
        : mime.includes("mp4") || mime.includes("m4a") ? "m4a"
        : "audio";
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `${summary.projectId}-source.${extension}`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      setMessage("原始音频已导出。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "下载原始音频失败");
    } finally {
      setSaving(false);
    }
  }

  async function downloadProjectFile() {
    if (!summary) return;
    setSaving(true);
    try {
      const doneBars = [...annotationDoneBars].sort((a, b) => a - b);
      const status = !waveformBars.length ? "not_started"
        : doneBars.length === waveformBars.length ? "done"
        : doneBars.length > 0 ? "in_progress" : "not_started";
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/project-file`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          annotation: { status, done_bars: doneBars, note: annotationNote },
        }),
      });
      if (!response.ok) {
        const result = await response.json() as Record<string, unknown>;
        throw new Error(responseError(result, "导出工程文件失败"));
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `${summary.projectId}.drumai.json`;
      link.click();
      URL.revokeObjectURL(url);
      setMessage("工程文件已导出：含全部鼓事件、速度图与标注状态，可再导入继续改。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "导出工程文件失败");
    } finally {
      setSaving(false);
    }
  }

  async function importProjectFile() {
    if (!summary || !projectFile) return;
    setSaving(true);
    try {
      const body = new FormData();
      body.append("project_file", projectFile);
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/project-file/import`, {
        method: "POST", body,
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "导入工程文件失败"));
      await refreshPerformance(summary.projectId, summary.jobId);
      const annotation = result.annotation as { done_bars?: number[]; note?: string } | undefined;
      if (annotation) {
        setAnnotationDoneBars(annotation.done_bars ?? []);
        setAnnotationNote(annotation.note ?? "");
      }
      setProjectFile(null);
      setMessage(`工程文件已导入：恢复 ${Number(result.imported_event_count ?? 0)} 个鼓事件与标注状态；原版本仍可撤销。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "导入工程文件失败");
    } finally {
      setSaving(false);
    }
  }

  async function removeEvent(eventId: string) {
    if (!summary) return;
    setSaving(true);
    try {
      const response = await fetch(
        `${API_BASE}/api/projects/${summary.projectId}/events/${eventId}`,
        { method: "DELETE" },
      );
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "无法删除鼓事件"));
      await refreshPerformance(summary.projectId, summary.jobId);
      setMessage("鼓事件已删除，MIDI 下载也已同步。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "删除鼓事件失败");
    } finally {
      setSaving(false);
    }
  }

  async function moveEventsByOffset(eventIds: string[], offset: number, instrument?: string) {
    if (!summary || !eventIds.length || (Math.abs(offset) < 0.001 && !instrument)) return;
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/events/batch`, {
        method: "PATCH", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          event_ids: eventIds,
          ...(Math.abs(offset) >= 0.001 ? { time_offset_seconds: offset } : {}),
          ...(instrument ? { instrument } : {}),
        }),
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "拖动移动失败"));
      await refreshPerformance(summary.projectId, summary.jobId);
      setMessage(`已移动 ${eventIds.length} 个鼓点${Math.abs(offset) >= 0.001 ? `（${offset >= 0 ? "+" : ""}${offset.toFixed(3)}s）` : ""}${instrument ? `至 ${instrument} 音轨` : ""}，已记录历史并同步 MIDI。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "拖动移动失败");
    } finally {
      setSaving(false);
    }
  }

  function timelinePointerDown(event: React.PointerEvent<HTMLDivElement>) {
    if (!summary || saving) return;
    const target = event.target as HTMLElement;
    // Ghost hits are display-only: select for restore, never drag.
    const ghostHit = target.closest(".timeline-ghost") as HTMLElement | null;
    if (ghostHit?.dataset.ghostId) {
      setSelectedGhostId(ghostHit.dataset.ghostId);
      return;
    }
    const track = target.closest(".timeline-track") as HTMLElement | null;
    if (!track) return;
    const lane = (track.closest(".timeline-lane") as HTMLElement | null)?.dataset.lane;
    if (!lane) return;
    const rect = track.getBoundingClientRect();
    const startTime = Math.max(0, Math.min(
      summary.durationSeconds,
      ((event.clientX - rect.left) / Math.max(1, rect.width)) * summary.durationSeconds,
    ));
    const hit = target.closest(".timeline-hit") as HTMLButtonElement | null;
    const eventId = hit?.dataset.eventId;
    const eventIds = eventId
      ? (selectedEventIds.includes(eventId) ? [...selectedEventIds] : [eventId])
      : [];
    if (eventId && !selectedEventIds.includes(eventId)) setSelectedEventIds(eventIds);
    if (eventId) setSelectedEventId(eventId);
    timelineDragRef.current = {
      mode: hit ? "move" : "select",
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      startTime,
      currentTime: startTime,
      startLane: lane,
      currentLane: lane,
      trackLeft: rect.left,
      trackWidth: rect.width,
      eventIds,
      moved: false,
    };
    event.currentTarget.setPointerCapture(event.pointerId);
    if (!hit) setTimelineSelectionBox({ startTime, endTime: startTime, startLane: lane, endLane: lane });
  }

  function timelinePointerMove(event: React.PointerEvent<HTMLDivElement>) {
    const drag = timelineDragRef.current;
    if (!summary || !drag || drag.pointerId !== event.pointerId) return;
    if (Math.abs(event.clientX - drag.startX) > 3 || Math.abs(event.clientY - drag.startY) > 3) {
      drag.moved = true;
    }
    drag.currentTime = Math.max(0, Math.min(
      summary.durationSeconds,
      ((event.clientX - drag.trackLeft) / Math.max(1, drag.trackWidth)) * summary.durationSeconds,
    ));
    const underPointer = document.elementFromPoint(event.clientX, event.clientY) as HTMLElement | null;
    const laneUnderPointer = underPointer?.closest(".timeline-lane") as HTMLElement | null;
    if (laneUnderPointer?.dataset.lane) drag.currentLane = laneUnderPointer.dataset.lane;
    if (drag.mode === "select") {
      setTimelineSelectionBox({
        startTime: drag.startTime,
        endTime: drag.currentTime,
        startLane: drag.startLane,
        endLane: drag.currentLane,
      });
    } else {
      setTimelineDragDelta(drag.moved ? drag.currentTime - drag.startTime : 0);
    }
  }

  function timelinePointerUp(event: React.PointerEvent<HTMLDivElement>) {
    const drag = timelineDragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    timelineDragRef.current = null;
    setTimelineSelectionBox(null);
    setTimelineDragDelta(0);
    if (!drag.moved || !summary) return;
    if (drag.mode === "select") {
      const visibleLanes = TIMELINE_LANES.filter((lane) => !hiddenLanes.includes(lane));
      const first = visibleLanes.indexOf(drag.startLane);
      const last = visibleLanes.indexOf(drag.currentLane);
      const laneStart = Math.min(first, last);
      const laneEnd = Math.max(first, last);
      const timeStart = Math.min(drag.startTime, drag.currentTime);
      const timeEnd = Math.max(drag.startTime, drag.currentTime);
      const ids = summary.events
        .filter((item) => {
          const laneIndex = visibleLanes.indexOf(item.instrument);
          return laneIndex >= laneStart && laneIndex <= laneEnd
            && item.time_seconds >= timeStart && item.time_seconds <= timeEnd;
        })
        .map((item) => item.id);
      setSelectedEventIds(ids);
      setSelectedEventId(ids[0] ?? null);
      setMessage(`框选完成：已选择 ${ids.length} 个鼓点。`);
      return;
    }
    const offset = drag.currentTime - drag.startTime;
    const laneChanged = drag.currentLane !== drag.startLane;
    if ((Math.abs(offset) >= 0.001 || laneChanged) && drag.eventIds.length) {
      suppressTimelineClickRef.current = true;
      void moveEventsByOffset(drag.eventIds, offset, laneChanged ? drag.currentLane : undefined);
    }
  }

  function timelinePointerCancel(event: React.PointerEvent<HTMLDivElement>) {
    if (timelineDragRef.current?.pointerId !== event.pointerId) return;
    timelineDragRef.current = null;
    setTimelineSelectionBox(null);
    setTimelineDragDelta(0);
  }

  async function batchEditEvents() {
    if (!summary || !selectedEventIds.length) return;
    const offset = Number(batchTimeOffset);
    if (!Number.isFinite(offset) || offset === 0) { setMessage("请输入非零的时间偏移量。"); return; }
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/events/batch`, {
        method: "PATCH", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ event_ids: selectedEventIds, time_offset_seconds: offset }),
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "批量移动失败"));
      await refreshPerformance(summary.projectId, summary.jobId);
      setMessage(`已批量移动 ${selectedEventIds.length} 个鼓点，生成一条历史记录并同步 MIDI。`);
    } catch (error) { setMessage(error instanceof Error ? error.message : "批量移动失败"); }
    finally { setSaving(false); }
  }

  async function copyBarToTarget() {
    if (!summary) return;
    const starts = timelineBeats.filter((beat) => beat.isBar).map((beat) => beat.time);
    if (!starts.length || starts[0] > 0.000001) starts.unshift(0);
    const boundaries = [...starts, summary.durationSeconds];
    const sourceIndex = Number(sourceBarNumber) - 1;
    const targetIndex = Number(targetBarNumber) - 1;
    if (!Number.isInteger(sourceIndex) || !Number.isInteger(targetIndex)
      || sourceIndex < 0 || targetIndex < 0
      || sourceIndex >= boundaries.length - 1 || targetIndex >= boundaries.length - 1) {
      setMessage("请选择有效的源小节和目标小节。"); return;
    }
    const sourceStart = boundaries[sourceIndex];
    const sourceEnd = boundaries[sourceIndex + 1];
    const targetStart = boundaries[targetIndex];
    if (sourceEnd <= sourceStart) { setMessage("源小节长度无效。"); return; }
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/events/copy-bar`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source_start_seconds: sourceStart,
          source_end_seconds: sourceEnd,
          target_start_seconds: targetStart,
          target_end_seconds: boundaries[targetIndex + 1],
        }),
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "小节复制失败"));
      const count = Number(result.pasted_count ?? 0);
      await refreshPerformance(summary.projectId, summary.jobId);
      setSelectedEventIds([]);
      setMessage(`第 ${sourceIndex + 1} 小节已复制到第 ${targetIndex + 1} 小节，粘贴 ${count} 个鼓点；原段落保留，MIDI 已同步。`);
    } catch (error) { setMessage(error instanceof Error ? error.message : "小节复制失败"); }
    finally { setSaving(false); }
  }

  async function duplicateSelectedEvents() {
    if (!summary || !selectedEventIds.length) return;
    const interval = Number(duplicateInterval);
    const repeatCount = Number(duplicateRepeatCount);
    if (!Number.isFinite(interval) || interval <= 0 || !Number.isInteger(repeatCount) || repeatCount < 1 || repeatCount > 16) {
      setMessage("重复间隔必须大于 0 秒，重复次数须为 1–16。"); return;
    }
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/events/duplicate`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ event_ids: selectedEventIds, interval_seconds: interval, repeat_count: repeatCount }),
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "重复鼓点失败"));
      const count = Number(result.duplicated_count ?? 0);
      await refreshPerformance(summary.projectId, summary.jobId);
      setSelectedEventIds([]);
      setMessage(`已复制所选 ${selectedEventIds.length} 个鼓点并生成 ${count} 个新鼓点；仅创建一条历史记录，MIDI 已同步。`);
    } catch (error) { setMessage(error instanceof Error ? error.message : "重复鼓点失败"); }
    finally { setSaving(false); }
  }

  async function batchReclassify() {
    if (!summary || !selectedEventIds.length) return;
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/events/batch`, {
        method: "PATCH", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ event_ids: selectedEventIds, instrument: batchInstrument }),
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "批量改类失败"));
      await refreshPerformance(summary.projectId, summary.jobId);
      setMessage(`已把 ${selectedEventIds.length} 个鼓点改成 ${batchInstrument}，一条历史记录，可撤销。`);
    } catch (error) { setMessage(error instanceof Error ? error.message : "批量改类失败"); }
    finally { setSaving(false); }
  }

  function copySelected() {
    if (!summary || !selectedEventIds.length) return;
    const sel = summary.events.filter((e) => selectedEventIds.includes(e.id));
    const t0 = Math.min(...sel.map((e) => e.time_seconds));
    clipboardRef.current = sel.map((e) => ({ dt: e.time_seconds - t0, instrument: e.instrument, velocity: e.velocity }));
    void navigator.clipboard?.writeText(JSON.stringify(clipboardRef.current)).catch(() => undefined);
    setMessage(`已复制 ${sel.length} 个鼓点，Ctrl+V 粘贴到播放头。`);
  }

  async function pasteClipboard() {
    if (!summary || !clipboardRef.current.length) return;
    const at = audioRef.current?.currentTime ?? audioTime;
    const added = clipboardRef.current
      .map((c) => ({ time_seconds: at + c.dt, instrument: c.instrument, velocity: c.velocity }))
      .filter((e) => e.time_seconds <= summary.durationSeconds);
    if (!added.length) { setMessage("粘贴位置超出歌曲长度。"); return; }
    await handleRollCommit({ added, changed: [], removed: [] } as RollCommit);
    setMessage(`已粘贴 ${added.length} 个鼓点到 ${at.toFixed(2)}s，可撤销。`);
  }

  async function batchDeleteEvents() {
    if (!summary || !selectedEventIds.length) return;
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/events/batch`, {
        method: "DELETE", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ event_ids: selectedEventIds }),
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "批量删除失败"));
      const count = selectedEventIds.length;
      await refreshPerformance(summary.projectId, summary.jobId);
      setMessage(`已批量删除 ${count} 个鼓点，生成一条历史记录并同步 MIDI。`);
    } catch (error) { setMessage(error instanceof Error ? error.message : "批量删除失败"); }
    finally { setSaving(false); }
  }

  async function previewQuantization() {
    if (!summary) return;
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/quantize`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ subdivision: quantizeSubdivision, strength: quantizeStrength, apply: false }),
      });
      const result = await response.json() as { performance?: Performance } & Record<string, unknown>;
      if (!response.ok || !result.performance) throw new Error(responseError(result, "无法生成量化预览"));
      setQuantizePreview(result.performance);
      const changed = result.performance.events.filter((event) => {
        const original = summary.events.find((item) => item.id === event.id);
        return original !== undefined && Math.abs(original.time_seconds - event.time_seconds) > 0.001;
      }).length;
      setMessage(`量化预览已生成：${changed} 个鼓点将发生移动；原始鼓谱尚未修改。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "量化预览失败");
    } finally {
      setSaving(false);
    }
  }

  async function applyQuantization() {
    if (!summary || !quantizePreview) return;
    setSaving(true);
    try {
      const response = await fetch(`${API_BASE}/api/projects/${summary.projectId}/quantize`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ subdivision: quantizeSubdivision, strength: quantizeStrength, apply: true }),
      });
      const result = await response.json() as Record<string, unknown>;
      if (!response.ok) throw new Error(responseError(result, "量化失败"));
      await refreshPerformance(summary.projectId, summary.jobId);
      setMessage(`量化已应用：${quantizeSubdivision} 网格，强度 ${quantizeStrength}%，MIDI 已同步。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "量化失败");
    } finally {
      setSaving(false);
    }
  }
  return (
    <main className="shell">
      <header className="topbar">
        <div className="brand-mark">D</div>
        <div><strong>DrumAI Studio</strong><span>从整曲到可编辑鼓谱</span></div>
        <span className="status">P2 · 鼓事件编辑</span>
      </header>
      <section className="hero">
        <p className="eyebrow">AI DRUM TRANSCRIPTION WORKSPACE</p>
        <h1>把一首歌，拆解成<br /><em>看得懂、改得动的鼓谱。</em></h1>
        <p className="intro">导入完整混音，启动异步鼓谱分析，并在统一的标准鼓事件上进行人工修订。</p>
      </section>
      <section className="panel">
        <div className="panel-heading"><div><p className="eyebrow">NEW PROJECT</p><h2>导入并分析音频</h2></div><span className="step">01 / 04</span></div>
        <div className="saved-projects">
          <label>恢复已保存项目<select value={summary?.projectId ?? ""} disabled={busy || saving} onChange={(event) => void restoreProject(event.target.value)}>
            <option value="">{projects.length ? "选择已保存项目" : "暂无已保存项目"}</option>
            {projects.map((project) => <option key={project.id} value={project.id} >
              {project.original_filename} · {project.latest_job_status ?? project.status}{project.latest_job_status === "failed" ? "（点击重试）" : ""}
            </option>)}
          </select></label>
          <button type="button" onClick={() => void loadProjects()} disabled={busy || saving}>刷新列表</button>
        </div>
        <label className="dropzone">
          <input type="file" accept=".wav,.mp3,.flac,.m4a,.ogg,.aac,audio/*" onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
          <span className="upload-icon">↑</span>
          <strong>{file ? file.name : "选择音频文件"}</strong>
          <small>支持 WAV、MP3、FLAC、M4A、OGG、AAC · 当前上传上限 100 MB</small>
        </label>
        {jobProgress && busy && (<div className="job-progress" role="progressbar" aria-valuenow={jobProgress.progress} aria-valuemin={0} aria-valuemax={100}><div style={{ width: `${jobProgress.progress}%` }} /><span>{stageLabel(jobProgress.stage)} {jobProgress.progress}%</span></div>)}
        <div className="actions"><span>{message}</span><a className="diag-link" href={`${API_BASE}/api/diagnostics/export`} download>导出诊断日志</a><button disabled={!file || busy} onClick={uploadAndAnalyze}>{busy ? "分析中…" : "上传并分析"}</button></div>
      </section>
      {summary && (
        <section className="result-panel">
          <div className="panel-heading"><div><p className="eyebrow">CANONICAL PERFORMANCE</p><h2>标准鼓事件编辑器</h2></div><div className="result-heading-actions"><span className="complete">可编辑</span><button type="button" className="danger-button" onClick={() => void deleteCurrentProject()} disabled={saving || busy}>删除项目</button></div></div>
          <div className="history-controls">
            <button disabled={saving || !history.can_undo} onClick={() => void moveHistory("undo")}>↶ 撤销</button>
            <button disabled={saving || !history.can_redo} onClick={() => void moveHistory("redo")}>↷ 重做</button>
            <small>历史版本 {history.current_revision}</small>
          </div>
          {(summary.suppressedEvents.length > 0 || summary.verifierStatus) && (
            <div className="verifier-banner" aria-label="渲染验证器状态">
              <span className="verifier-banner-text">
                {ghostEvents.length > 0
                  ? `验证器抑制了 ${ghostEvents.length} 个疑似误触发底鼓（虚线幽灵音符，不进导出；点选后可恢复）`
                  : summary.suppressedEvents.length > 0
                    ? `验证器抑制的 ${summary.suppressedEvents.length} 个底鼓已全部恢复`
                    : "验证器未抑制任何底鼓"}
              </span>
              <label className="verifier-toggle">
                <input type="checkbox" checked={verifierEnabled} disabled={saving}
                  onChange={(event) => toggleVerifier(event.target.checked)} />
                验证器
              </label>
              <label className="verifier-toggle">
                <input type="checkbox" checked={showSuppressed} disabled={!verifierEnabled}
                  onChange={(event) => setShowSuppressed(event.target.checked)} />
                显示抑制项
              </label>
              {ghostEvents.length > 0 && (
                <button type="button" disabled={saving} onClick={() => void restoreSuppressedEvents(ghostEvents)}>
                  全部恢复
                </button>
              )}
              {selectedGhost && (
                <span className="verifier-ghost-actions">
                  <small>已选抑制项：{selectedGhost.instrument} · {selectedGhost.time_seconds.toFixed(3)}s{typeof selectedGhost.verifier_score === "number" ? ` · 验证分 ${selectedGhost.verifier_score.toFixed(2)}` : ""}</small>
                  <button type="button" disabled={saving} onClick={() => void restoreSuppressedEvents([selectedGhost])}>
                    恢复此鼓点
                  </button>
                </span>
              )}
            </div>
          )}
          {verifierNotice && (
            <div className="verifier-notice" role="note">
              验证器本次未应用（{verifierNotice}），底鼓按模型原始结果显示。
            </div>
          )}
          <div className="transport-bar" aria-label="走带控制">
            <button
              type="button"
              onClick={() => {
                const audio = audioRef.current;
                if (!audio) return;
                if (audio.paused) void audio.play();
                else audio.pause();
              }}
            >
              {audioPlaying ? "⏸ 暂停" : "▶ 播放"}
            </button>
            <span className="transport-time">{audioTime.toFixed(2)}s / {(audioDuration || summary.durationSeconds).toFixed(2)}s</span>
            <TempoToggle bpm={summary.bpm} ratio={tempoRatio} disabled={saving} onChange={(factor) => void changeTempo(factor)} />
            <button type="button" className={metronomeEnabled ? "metronome-on" : ""} onClick={toggleMetronome}>{metronomeEnabled ? "节拍器：开" : "节拍器：关"}</button>
            <label className="loop-toggle"><input type="checkbox" checked={loopEnabled} disabled={!loopRangeValid} onChange={(event) => setLoopEnabled(event.target.checked)} /> A–B 循环</label>
            <small>走带条常驻顶部；跳转滑块与 A/B 点在下方播放器里。</small>
          </div>
          <div className="metrics">
            <div><strong>{summary.totalEvents.toLocaleString()}</strong><small>鼓事件</small></div>
            <div><strong>{summary.durationSeconds.toFixed(1)}s</strong><small>音频时长</small></div>
            <div><strong>{Object.keys(summary.instruments).length}</strong><small>鼓件类别</small></div>
          </div>
          <div className="instrument-list">
            {Object.entries(summary.instruments).sort((a, b) => b[1] - a[1]).map(([name, count]) => (
              <span key={name}><strong>{name}</strong><small>{count}</small></span>
            ))}
          </div>
          <div className="project-file-panel" aria-label="导出菜单">
            <div><p className="eyebrow">EXPORT · SOUND × FORMAT</p><h3>导出菜单</h3></div>
            <div className="project-file-actions">
              <label>声音 / 声部
                <select value={exportTarget} onChange={(event) => setExportTarget(event.target.value as "drum-score" | "source-audio")}>
                  <option value="drum-score">鼓谱声部</option>
                  <option value="source-audio">原始音频</option>
                </select>
              </label>
              {exportTarget === "drum-score" && (
                <label>鼓件
                  <select value={exportInstrument} onChange={(event) => setExportInstrument(event.target.value)}>
                    <option value="all">完整鼓组</option>
                    <option value="kick">底鼓 Kick</option>
                    <option value="snare">军鼓 Snare</option>
                    <option value="closed_hihat">闭合踩镲</option>
                    <option value="open_hihat">开放踩镲</option>
                    <option value="pedal_hihat">脚踩镲</option>
                    <option value="ride">Ride</option>
                    <option value="crash">Crash</option>
                    <option value="high_tom">高桶鼓</option>
                    <option value="mid_tom">中桶鼓</option>
                    <option value="low_tom">低桶鼓</option>
                    <option value="other">其他</option>
                  </select>
                </label>
              )}
              <label>格式
                <select value={exportFormat} disabled={exportTarget === "source-audio"} onChange={(event) => setExportFormat(event.target.value as "midi" | "musicxml" | "pdf" | "csv")}>
                  <option value="midi">MIDI</option>
                  <option value="musicxml">MusicXML</option>
                  <option value="pdf">PDF</option>
                  <option value="csv">CSV（onset_seconds, instrument）</option>
                </select>
              </label>
              {exportTarget === "source-audio" ? (
                <button type="button" disabled={saving} onClick={() => void downloadSourceAudio()}>下载原始音频</button>
              ) : (
                <a className="download-link" href={`${API_BASE}/api/projects/${summary.projectId}/${exportFormat === "midi" ? "midi" : exportFormat === "musicxml" ? "musicxml" : exportFormat === "pdf" ? "pdf" : "annotation.csv"}${exportFormat === "pdf" ? `?measures_per_system=${pdfMeasuresPerSystem}` : ""}${exportInstrument === "all" ? "" : `${exportFormat === "pdf" ? "&" : "?"}instrument=${exportInstrument}`}`} download>
                  下载 {exportFormat.toUpperCase()} {exportInstrument === "all" ? "完整鼓组" : exportInstrument}
                </a>
              )}
              <label className="pdf-layout-control">PDF 每行小节数
                <select value={pdfMeasuresPerSystem} onChange={(event) => setPdfMeasuresPerSystem(event.target.value as "4" | "5")}>
                  <option value="4">4 小节</option>
                  <option value="5">5 小节</option>
                </select>
              </label>
            </div>
            <small>MIDI、MusicXML、PDF 与 CSV 均支持完整鼓组或单独鼓件；原始音频按上传时的格式导出。</small>
          </div>
          <a className="download-link" href={`${API_BASE}/api/projects/${summary.projectId}/bundle?measures_per_system=${pdfMeasuresPerSystem}`} download>下载完整项目备份（原音频 + 鼓谱文件）</a>
          <div className="project-file-panel">
            <div><p className="eyebrow">PROJECT FILE · ANNOTATION</p><h3>工程文件与人工标注</h3></div>
            <div className="project-file-actions">
              <button type="button" disabled={saving} onClick={() => void downloadProjectFile()}>导出工程文件 (.drumai.json)</button>
              <label className="project-file-import">导入工程文件
                <input type="file" accept=".json,application/json" onChange={(event) => setProjectFile(event.target.files?.[0] ?? null)} />
              </label>
              <button type="button" disabled={saving || !projectFile} onClick={() => void importProjectFile()}>确认导入{projectFile ? `：${projectFile.name}` : ""}</button>
            </div>
            <small>工程文件含全部鼓事件、速度图与标注状态，不含音频；导入只接受音频与本项目一致的文件，导入后可撤销。</small>
            <div className="annotation-toggle">
              <button type="button" className={annotationMode ? "annotation-on" : ""} aria-pressed={annotationMode} onClick={() => setAnnotationMode((value) => !value)}>
                {annotationMode ? "标注模式：开" : "标注模式：关"}
              </button>
              <small>标注模式：按小节听、逐小节改对，最后导出参考 CSV 直接进评测。</small>
            </div>
            {annotationMode && (
              <>
                <div className="annotation-bars" aria-label="按小节标注进度">
                  {waveformBars.map((bar) => {
                    const done = annotationDoneBars.includes(bar.number);
                    return (
                      <button
                        key={bar.number}
                        type="button"
                        className={done ? "annotation-bar done" : "annotation-bar"}
                        title={`第 ${bar.number} 小节 ${bar.start.toFixed(2)}s–${bar.end.toFixed(2)}s，点击跳到小节开头并标记完成`}
                        onClick={() => {
                          if (audioRef.current) audioRef.current.currentTime = bar.start;
                          setAudioTime(bar.start);
                          setAnnotationDoneBars((current) => done
                            ? current.filter((item) => item !== bar.number)
                            : [...current, bar.number]);
                        }}
                      >
                        {bar.number}
                      </button>
                    );
                  })}
                </div>
                <small>已标注 {annotationDoneBars.length} / {waveformBars.length} 小节；点小节号跳到该小节开头并标记完成，再点取消。</small>
                <label className="annotation-note">标注备注
                  <textarea value={annotationNote} onChange={(event) => setAnnotationNote(event.target.value)} placeholder="例如：第 3 小节军鼓跟打是误报，已删；第 5 小节补了一个底鼓。" />
                </label>
                <a className="download-link annotation-link" href={`${API_BASE}/api/projects/${summary.projectId}/annotation.csv`} download>导出参考 CSV（onset_seconds,instrument）</a>
              </>
            )}
          </div>
          <div className="quantize-panel">
            <div><p className="eyebrow">RHYTHM TOOLS</p><h3>节奏网格量化</h3><small>按速度变化分段对齐鼓点；预览不会修改原始事件。</small></div>
            <label>网格<select value={quantizeSubdivision} onChange={(event) => { setQuantizeSubdivision(event.target.value); setQuantizePreview(null); }}>
              <option value="1/4">1/4 · 四分音符</option>
              <option value="1/8">1/8 · 八分音符</option>
              <option value="1/16">1/16 · 十六分音符</option>
              <option value="1/32">1/32 · 三十二分音符</option>
            </select></label>
            <label className="strength-control">量化强度 <strong>{quantizeStrength}%</strong>
              <input type="range" min="0" max="100" step="5" value={quantizeStrength} onChange={(event) => { setQuantizeStrength(Number(event.target.value)); setQuantizePreview(null); }} />
            </label>
            <button disabled={saving || quantizeStrength === 0} onClick={previewQuantization}>预览量化</button>
            <button disabled={saving || !quantizePreview} onClick={applyQuantization}>确认应用并同步 MIDI</button>
            {quantizePreview && <small className="quantize-preview-status">
              预览：{quantizePreview.events.filter((event) => {
                const original = summary.events.find((item) => item.id === event.id);
                return original !== undefined && Math.abs(original.time_seconds - event.time_seconds) > 0.001;
              }).length} / {summary.totalEvents} 个鼓点将移动；确认后才写入历史记录。
            </small>}
          </div>
          <section className="audio-player">
            <div className="audio-player-heading">
              <div><p className="eyebrow">AUDIO PLAYBACK</p><h3>原音频同步播放</h3></div>
              <span>{audioTime.toFixed(2)}s / {(audioDuration || summary.durationSeconds).toFixed(2)}s</span>
            </div>
            <audio ref={audioRef} controls preload="metadata"
              src={API_BASE + "/api/projects/" + summary.projectId + "/audio"}
              onPlay={() => { waveformRef.current?.pause(); setAudioPlaying(true); }}
              onPause={() => setAudioPlaying(false)}
              onEnded={() => setAudioPlaying(false)}
              onLoadedMetadata={(event) => setAudioDuration(event.currentTarget.duration || summary.durationSeconds)}
              onDurationChange={(event) => setAudioDuration(event.currentTarget.duration || summary.durationSeconds)}
              onTimeUpdate={(event) => {
                const time = event.currentTarget.currentTime;
                setAudioTime(time);
                let nearest: DrumEvent | null = null;
                let distance = Number.POSITIVE_INFINITY;
                for (const item of summary.events) {
                  const delta = Math.abs(item.time_seconds - time);
                  if (delta < distance) { distance = delta; nearest = item; }
                }
                setActiveEventId(nearest && distance <= 0.14 ? nearest.id : null);
              }}
            />
            <input className="audio-seek" aria-label="音频播放位置" type="range" min="0"
              max={audioDuration || summary.durationSeconds} step="0.01"
              value={Math.min(audioTime, audioDuration || summary.durationSeconds)}
              onChange={(event) => {
                const nextTime = Number(event.target.value);
                if (audioRef.current) audioRef.current.currentTime = nextTime;
                setAudioTime(nextTime);
              }}
            />
            <div className="loop-controls">
              <label className="loop-toggle"><input type="checkbox" checked={loopEnabled} disabled={!loopRangeValid} onChange={(event) => setLoopEnabled(event.target.checked)} /> A–B 循环</label>
              <button type="button" className={metronomeEnabled ? "metronome-on" : ""} onClick={toggleMetronome}>{metronomeEnabled ? "关闭节拍器" : "开启节拍器"}</button>
              <span>A：{loopStart.toFixed(2)}s</span>
              <button type="button" onClick={() => {
                const point = audioRef.current?.currentTime ?? audioTime;
                setLoopStart(point);
                if (loopEnd > 0 && loopEnd <= point) setLoopEnd(audioDuration || summary.durationSeconds);
              }}>设为 A 点</button>
              <span>B：{activeLoopEnd.toFixed(2)}s</span>
              <button type="button" disabled={(audioRef.current?.currentTime ?? audioTime) <= loopStart} onClick={() => setLoopEnd(audioRef.current?.currentTime ?? audioTime)}>设为 B 点</button>
              <button type="button" onClick={() => { setLoopStart(0); setLoopEnd(audioDuration || summary.durationSeconds); setLoopEnabled(false); }}>重置</button>
            </div>
            <small>播放时播放头会跟随时间轴移动；点击任一鼓点可跳转音频位置。设置 A/B 点可循环练习指定段落。</small>
          </section>
          <WaveformPanel
            ref={waveformRef}
            audioUrl={API_BASE + "/api/projects/" + summary.projectId + "/audio"}
            durationSeconds={summary.durationSeconds}
            bars={waveformBars}
            events={visibleEvents}
            selectedEventId={selectedEventId}
            onSelectEvent={(eventId) => {
              setSelectedEventId(eventId);
            }}
            onWaveformPlay={() => { audioRef.current?.pause(); }}
            playheadSource={playheadSource}
            zoom={zoom}
            onZoomChange={applyZoom}
          />
          <DrumPianoRoll
            events={summary.events}
            ghostEvents={visibleGhostEvents}
            onRestoreGhost={(eventId) => {
              const target = ghostEvents.find((event) => event.id === eventId);
              if (target) void restoreSuppressedEvents([target]);
            }}
            durationSeconds={summary.durationSeconds}
            gridStepSeconds={60 / summary.bpm / 4}
            barMarks={waveformBars.map((bar) => ({ value: bar.start, label: String(bar.number) }))}
            playheadSource={playheadSource}
            zoom={zoom}
            onZoomChange={applyZoom}
            selectedEventId={selectedEventId}
            selectedEventIds={selectedEventIds}
            onSelectEvent={(eventId) => {
              setSelectedEventId(eventId);
            }}
            onSelectEvents={(eventIds) => {
              setSelectedEventIds(eventIds);
              if (eventIds.length === 0) setSelectedEventId(null);
            }}
            onCommit={(commit) => void handleRollCommit(commit)}
            onSeek={(timeSeconds) => {
              if (audioRef.current) audioRef.current.currentTime = timeSeconds;
              setAudioTime(timeSeconds);
            }}
            hiddenLanes={hiddenLanes}
            soloLane={soloLane}
            onToggleLaneVisibility={(instrument) => setHiddenLanes((current) =>
              current.includes(instrument)
                ? current.filter((item) => item !== instrument)
                : [...current, instrument])}
            onToggleLaneSolo={(instrument) => setSoloLane((current) =>
              current === instrument ? null : instrument)}
          />
          <DrumStaff
            events={summary.events}
            ghostEvents={visibleGhostEvents}
            bars={waveformBars}
            visibleInstruments={effectiveVisibleLanes}
            selectedEventId={selectedEventId}
            selectedEventIds={selectedEventIds}
            onSelectEvent={(eventId) => {
              setSelectedEventId(eventId);
            }}
            onSelectEvents={(eventIds) => {
              setSelectedEventIds(eventIds);
              if (eventIds.length === 0) setSelectedEventId(null);
            }}
            onCommit={(commit) => void handleRollCommit(commit)}
            onSeek={(timeSeconds) => {
              if (audioRef.current) audioRef.current.currentTime = timeSeconds;
              setAudioTime(timeSeconds);
            }}
            playheadSource={playheadSource}
            zoom={zoom}
            onZoomChange={applyZoom}
          />
          <div className="timeline-panel">
            <div className="timeline-heading">
              <div><p className="eyebrow">ARRANGEMENT VIEW</p><h3>鼓点时间轴</h3></div>
              <TempoToggle bpm={summary.bpm} ratio={tempoRatio} disabled={saving} onChange={(factor) => void changeTempo(factor)} />
              <span>{summary.durationSeconds.toFixed(1)} 秒</span>
            </div>
            <div className="tempo-map-labels">
              {(summary.tempoMap.length ? summary.tempoMap : [{ time_seconds: 0, bpm: 120, numerator: 4, denominator: 4 }]).map((change, index) => (
                <span key={change.time_seconds + "-" + index} style={{ left: (change.time_seconds / summary.durationSeconds) * 100 + "%" }}>
                  {change.bpm.toFixed(1)} BPM
                </span>
              ))}
            </div>
            <div className="timeline-ruler"><span>0:00</span><span>{(summary.durationSeconds * 0.25).toFixed(1)}s</span><span>{(summary.durationSeconds * 0.5).toFixed(1)}s</span><span>{(summary.durationSeconds * 0.75).toFixed(1)}s</span><span>{summary.durationSeconds.toFixed(1)}s</span></div>
            <div className="timeline-lane-filters" aria-label="时间轴轨道显示筛选">
              <span>显示轨道</span>
              <button type="button" onClick={() => setHiddenLanes([])} disabled={hiddenLanes.length === 0}>全部显示</button>
              <button type="button" onClick={() => setHiddenLanes(TIMELINE_LANES)} disabled={hiddenLanes.length === TIMELINE_LANES.length}>全部隐藏</button>
              {soloLane && (
                <button type="button" onClick={() => setSoloLane(null)}>取消独奏：{soloLane}</button>
              )}
              {TIMELINE_LANES.map((lane) => <label key={lane}>
                <input type="checkbox" checked={!hiddenLanes.includes(lane)} onChange={(event) => setHiddenLanes((current) => event.target.checked ? current.filter((item) => item !== lane) : [...current, lane])} />
                {lane.replace(/_/g, " ")}
                <button
                  type="button"
                  className={soloLane === lane ? "timeline-solo-on" : ""}
                  aria-pressed={soloLane === lane}
                  title={soloLane === lane ? `取消独奏 ${lane}` : `独奏 ${lane}（只看这一轨）`}
                  onClick={(event) => { event.preventDefault(); setSoloLane((current) => current === lane ? null : lane); }}
                >
                  S
                </button>
              </label>)}
            </div>
            <div className="timeline-scroll"><div className="timeline-grid" onPointerDown={timelinePointerDown} onPointerMove={timelinePointerMove} onPointerUp={timelinePointerUp} onPointerCancel={timelinePointerCancel}>
              {effectiveVisibleLanes.map((lane) => {
                const laneEvents = summary.events.filter((event) => event.instrument === lane);
                return <div className="timeline-lane" data-lane={lane} key={lane}><span className="timeline-lane-name">{lane.replace(/_/g, " ")}</span><div className="timeline-track">
                  {loopEnabled && loopRangeValid && <span className="timeline-loop-range" style={{ left: (loopStart / summary.durationSeconds) * 100 + "%", width: ((activeLoopEnd - loopStart) / summary.durationSeconds) * 100 + "%" }} />}
                  {timelineBeats.map((beat, index) => <span key={beat.time + "-" + index} className={"timeline-beat " + (beat.isBar ? "bar" : "")} style={{ left: (beat.time / summary.durationSeconds) * 100 + "%" }} />)}
                  {summary.tempoMap.filter((change) => change.time_seconds > 0).map((change) => <span key={"tempo-" + change.time_seconds} className="timeline-tempo-change" style={{ left: (change.time_seconds / summary.durationSeconds) * 100 + "%" }} />)}
                  <span className="timeline-playhead" style={{ left: `${(audioTime / summary.durationSeconds) * 100}%` }} />
                  {timelineSelectionBox && visibleLanesForBox(timelineSelectionBox, hiddenLanes, TIMELINE_LANES).includes(lane) && <span className="timeline-marquee" style={{ left: `${Math.min(timelineSelectionBox.startTime, timelineSelectionBox.endTime) / summary.durationSeconds * 100}%`, width: `${Math.abs(timelineSelectionBox.endTime - timelineSelectionBox.startTime) / summary.durationSeconds * 100}%` }} />}
                  {laneEvents.map((event) => {
                    const basePercent = event.time_seconds / summary.durationSeconds * 100;
                    const previewLeft = selectedEventIds.includes(event.id) && timelineDragDelta
                      ? `calc(${basePercent}% + ${timelineDragDelta / summary.durationSeconds * 100}%)`
                      : `${basePercent}%`;
                    return <button key={event.id} data-event-id={event.id} type="button" className={`timeline-hit ${selectedEventId === event.id || selectedEventIds.includes(event.id) ? "selected" : ""} ${activeEventId === event.id ? "active" : ""}`} style={{ left: previewLeft, opacity: 0.45 + (event.velocity / 127) * 0.55 }} title={`${lane} · ${event.time_seconds.toFixed(3)}s · velocity ${event.velocity}`} aria-label={`选择 ${lane} ${event.time_seconds.toFixed(3)} 秒鼓点`} onClick={() => { if (suppressTimelineClickRef.current) { suppressTimelineClickRef.current = false; return; } setSelectedEventId(event.id); if (audioRef.current) audioRef.current.currentTime = event.time_seconds; setAudioTime(event.time_seconds); }} />;
                  })}
                  {visibleGhostEvents.filter((event) => event.instrument === lane).map((event) => (
                    <button key={`ghost-${event.id}`} type="button" data-ghost-id={event.id}
                      className={`timeline-hit timeline-ghost ${selectedGhostId === event.id ? "selected" : ""}`}
                      style={{ left: `${event.time_seconds / summary.durationSeconds * 100}%` }}
                      title={`${lane} · ${event.time_seconds.toFixed(3)}s · 验证器抑制的疑似误触发，点击后在上方恢复`}
                      aria-label={`选择被抑制的 ${lane} ${event.time_seconds.toFixed(3)} 秒鼓点`}
                      onClick={() => { setSelectedGhostId(event.id); if (audioRef.current) audioRef.current.currentTime = event.time_seconds; setAudioTime(event.time_seconds); }} />
                  ))}
                </div></div>;
              })}
            </div></div>
            <small className="timeline-help">拖动空白区域可跨鼓件框选鼓点；拖动已选鼓点可整体移动选区。点击鼓点可跳转音频；标记亮度反映力度。</small>
          </div>
          <div className={`event-batch-controls ${selectedEventIds.length ? "selbar-active" : ""}`}>
            <label><input type="checkbox" checked={selectedEventIds.length === summary.events.length && summary.events.length > 0} onChange={(event) => setSelectedEventIds(event.target.checked ? summary.events.map((item) => item.id) : [])} /> 全选</label>
            <span>已选 {selectedEventIds.length} 个</span>
            <label>时间偏移（秒）<input type="number" step="0.001" value={batchTimeOffset} onChange={(event) => setBatchTimeOffset(event.target.value)} /></label>
            <button type="button" disabled={saving || selectedEventIds.length === 0 || !Number.isFinite(Number(batchTimeOffset)) || Number(batchTimeOffset) === 0} onClick={() => void batchEditEvents()}>批量移动</button>
            <label>改成<select value={batchInstrument} onChange={(event) => setBatchInstrument(event.target.value)}>{INSTRUMENTS.map((name) => <option key={name} value={name}>{name}</option>)}</select></label>
            <button type="button" disabled={saving || selectedEventIds.length === 0} onClick={() => void batchReclassify()}>批量改类</button>
            <button type="button" disabled={selectedEventIds.length === 0} onClick={copySelected}>复制 (Ctrl+C)</button>
            <button type="button" disabled={saving} onClick={() => void pasteClipboard()}>粘贴到播放头 (Ctrl+V)</button>
            <button type="button" className="delete-event" disabled={saving || selectedEventIds.length === 0} onClick={() => void batchDeleteEvents()}>批量删除 (Del)</button>
            <label>重复间隔（秒）<input type="number" min="0.001" step="0.001" value={duplicateInterval} onChange={(event) => setDuplicateInterval(event.target.value)} /></label>
            <label>重复次数<input type="number" min="1" max="16" step="1" value={duplicateRepeatCount} onChange={(event) => setDuplicateRepeatCount(event.target.value)} /></label>
            <button type="button" disabled={saving || selectedEventIds.length === 0 || Number(duplicateInterval) <= 0 || !Number.isInteger(Number(duplicateRepeatCount)) || Number(duplicateRepeatCount) < 1 || Number(duplicateRepeatCount) > 16} onClick={() => void duplicateSelectedEvents()}>复制/重复所选</button>
          </div>
          <div className="event-batch-controls bar-copy-controls">
            <strong>小节段落复制</strong>
            <label>源小节<input type="number" min="1" max={Math.max(1, timelineBeats.filter((beat) => beat.isBar).length)} step="1" value={sourceBarNumber} onChange={(event) => setSourceBarNumber(event.target.value)} /></label>
            <label>目标小节<input type="number" min="1" max={Math.max(1, timelineBeats.filter((beat) => beat.isBar).length)} step="1" value={targetBarNumber} onChange={(event) => setTargetBarNumber(event.target.value)} /></label>
            <button type="button" disabled={saving || !Number.isInteger(Number(sourceBarNumber)) || !Number.isInteger(Number(targetBarNumber)) || Number(sourceBarNumber) < 1 || Number(targetBarNumber) < 1 || Number(sourceBarNumber) > timelineBeats.filter((beat) => beat.isBar).length || Number(targetBarNumber) > timelineBeats.filter((beat) => beat.isBar).length} onClick={() => void copyBarToTarget()}>复制小节到目标位置</button>
            <small>按当前速度与拍号网格定位小节；保留鼓点相对位置、鼓件和力度。</small>
          </div>
          <div className="editor-heading">
            <div><p className="eyebrow">EVENT EDITOR</p><h3>添加鼓点</h3></div>
          </div>
          <div className="event-add">
            <label>时间（秒）<input type="number" min="0" max={summary.durationSeconds} step="0.001" value={newTime} onChange={(event) => setNewTime(event.target.value)} /></label>
            <label>鼓件<select value={newInstrument} onChange={(event) => setNewInstrument(event.target.value)}>{INSTRUMENTS.map((name) => <option key={name} value={name}>{name}</option>)}</select></label>
            <label>力度<input type="number" min="1" max="127" value={newVelocity} onChange={(event) => setNewVelocity(event.target.value)} /></label>
            <button disabled={saving} onClick={addEvent}>添加事件</button>
          </div>
          <details className="event-table-details" open={eventTableOpen} onToggle={(event) => setEventTableOpen(event.currentTarget.open)}><summary>事件表（备用视图）· {summary.totalEvents} 个鼓点</summary>
          <div className="event-table-wrap">
            <table className="event-table">
              <thead><tr><th>选择</th><th>时间（秒）</th><th>鼓件</th><th>力度</th><th>来源</th><th>操作</th></tr></thead>
              <tbody>
                {summary.events.map((event) => (
                  <tr id={`event-${event.id}`} key={`${event.id}-${event.time_seconds}-${event.instrument}-${event.velocity}`} className={selectedEventId === event.id ? "selected-event-row" : ""}>
                    <td><input aria-label={`选择 ${event.instrument} 事件`} type="checkbox" checked={selectedEventIds.includes(event.id)} onChange={(input) => setSelectedEventIds((current) => input.target.checked ? [...current, event.id] : current.filter((id) => id !== event.id))} /></td>
                    <td><input aria-label="事件时间" type="number" min="0" max={summary.durationSeconds} step="0.001" defaultValue={event.time_seconds} onBlur={(input) => { const value = Number(input.currentTarget.value); if (value !== event.time_seconds) void editEvent(event.id, { time_seconds: value }); }} /></td>
                    <td><select aria-label="鼓件" defaultValue={event.instrument} onChange={(input) => void editEvent(event.id, { instrument: input.target.value })}>{INSTRUMENTS.map((name) => <option key={name} value={name}>{name}</option>)}</select></td>
                    <td><input aria-label="力度" type="number" min="1" max="127" defaultValue={event.velocity} onBlur={(input) => { const value = Number(input.currentTarget.value); if (value !== event.velocity) void editEvent(event.id, { velocity: value }); }} /></td>
                    <td>{event.manually_corrected ? "人工修订" : "模型"}</td>
                    <td><button className="delete-event" disabled={saving} onClick={() => void removeEvent(event.id)}>删除</button></td>
                  </tr>
                ))}
                {ghostEvents.length > 0 && (
                  <tr className="suppressed-section-row"><td colSpan={6}>验证器抑制项（{ghostEvents.length} 个，不进导出；恢复后记为人工修订）</td></tr>
                )}
                {ghostEvents.map((event) => (
                  <tr key={`suppressed-${event.id}`} className={`suppressed-event-row ${selectedGhostId === event.id ? "selected-event-row" : ""}`}>
                    <td>—</td>
                    <td>{event.time_seconds.toFixed(3)}</td>
                    <td>{event.instrument}</td>
                    <td>{event.velocity}</td>
                    <td>验证器抑制{typeof event.verifier_score === "number" ? ` · 验证分 ${event.verifier_score.toFixed(2)}` : ""}</td>
                    <td><button type="button" disabled={saving} onClick={() => void restoreSuppressedEvents([event])}>恢复</button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          </details>
          <small className="job-id">任务 ID：{summary.jobId} · {saving ? "正在保存…" : "编辑自动保存到标准事件和 MIDI"}</small>
        </section>
      )}
      <section className="pipeline">
        {["音频导入", "鼓轨分离 / 转录", "标准鼓事件", "编辑与导出"].map((item, index) => (
          <div className="pipeline-item" key={item}><span>0{index + 1}</span><strong>{item}</strong><small>{index === 0 || index === 2 || index === 3 ? "已接入" : "需要配置引擎运行时"}</small></div>
        ))}
      </section>
      <footer>提示：分析服务需要在后端安装 DrumScript、CPU PyTorch 与 FFmpeg。模型输出未经人工校对；手动编辑会同步更新标准事件和 MIDI 文件。</footer>
    </main>
  );
}

ReactDOM.createRoot(document.getElementById("root")!).render(<React.StrictMode><App /></React.StrictMode>);
