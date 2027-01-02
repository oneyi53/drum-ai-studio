/**
 * Editable drum staff (VexFlow 5, MIT), sharing the canonical event
 * model with the piano roll.
 *
 * Layout: one system per bar, four bars per page — a long song is never
 * drawn in one go. Each bar is a 4/4 voice of 16 sixteenth slots
 * (see drumStaffUtils.ts for the slot layout); empty slots are rests.
 * Cymbal-only slots get x noteheads; a slot mixing cymbals and drums
 * renders with normal heads (VexFlow carries one head type per note).
 *
 * v1 interactions (same commit interface as the roll — add / PATCH /
 * batch / DELETE through onCommit, never a local model write):
 * - Click a notehead: select that event (synced with the roll and the
 *   event table). Click empty staff: seek the audio to that time.
 * - Drag a note: horizontally moves it in time (snapped to the 16th
 *   grid of its bar), vertically reclassifies it to the nearest lane.
 *   A ghost shows the drop target; the commit lands on release.
 * - Delete / Backspace: delete the selected events.
 * The staff only renders the visible lanes; hidden lanes keep their
 * events in the model and stay editable in the roll/table.
 */
import React from "react";
import { BarlineType, Beam, Dot, Formatter, GhostNote, Renderer, Stave, StaveModifierPosition, StaveNote, TimeSignature, Tuplet, Voice } from "vexflow";

import {
  ARTICULATIONS,
  beatGroupUnits,
  buildStaffBars,
  buildVoiceSegments,
  findBarIndexAtTime,
  findBoxOverlaps,
  restKeyForVoice,
  systemBarWidths,
  type StaffBox,
  instrumentAtStep,
  pageIndexForBar,
  positionForInstrument,
  updateTrail,
  type Articulation,
  type SnapMode,
  type StaffBar,
  type TrailMode,
  type TrailState,
} from "./drumStaffUtils";
import type { RollCommit } from "./drumRoll";
import { INSTRUMENT_COLORS } from "./WaveformPanel";
import { fitZoom, wheelZoomFactor, zoomByFactor } from "./playback";
import type { PlayheadSource } from "./playback";

export type DrumEventLike = { id:string; time_seconds:number; instrument:string; velocity:number; articulation?:Articulation|null };

// VexFlow 把 Bravura / Academico 以 base64 data: URL 嵌在包里，入口模块
// 在 import 时就用 FontFace 加载（不依赖 CDN、不断网也能画）。首绘前等
// 字体就绪，避免字体晚到导致第一页符头空白；3 秒超时后照常画。
let musicFontsReady = false;
async function ensureMusicFonts(): Promise<void> {
  if (musicFontsReady || typeof document === "undefined" || !("fonts" in document)) return;
  try {
    await Promise.race([
      Promise.all([
        document.fonts.load('30px "Bravura"', "\uE084"),
        document.fonts.load('10px "Academico"', "4"),
      ]),
      new Promise((resolve) => setTimeout(resolve, 3000)),
    ]);
  } catch {
    // 字体没等到也照常画：VexFlow 的 FontFace 是 display:block，
    // 浏览器会在阻塞期后用已加载的字体画出来。
  }
  musicFontsReady = true;
}

export type StaffBarInput = StaffBar;

type DrumStaffProps = {
  events: DrumEventLike[];
  /** Verifier-suppressed events drawn as muted ghost noteheads
   * (display-only: excluded from hit-testing, clicks pass through). */
  ghostEvents?: DrumEventLike[];
  bars: StaffBarInput[];
  /** Lanes currently shown (solo wins over hidden). */
  visibleInstruments: string[];
  selectedEventId: string | null;
  selectedEventIds: string[];
  onSelectEvent: (eventId: string | null) => void;
  onSelectEvents: (eventIds: string[]) => void;
  onCommit: (commit: RollCommit) => void;
  onSeek: (timeSeconds: number) => void;
  /** Live playhead time, published outside React (see playback.ts). */
  playheadSource: PlayheadSource;
  /** Shared zoom in px/s (null = fit the page); owned by the parent so
   * the roll, staff and waveform zoom together. */
  zoom: number | null;
  onZoomChange: (zoom: number | null) => void;
};

const BARS_PER_SYSTEM = 4;
const SYSTEMS_PER_PAGE = 4;
const BARS_PER_PAGE = BARS_PER_SYSTEM * SYSTEMS_PER_PAGE;
const STAVE_HEIGHT = 156;
const STAVE_TOP = 26;
const STAVE_X = 12;

type RenderedHit = {
  eventId: string;
  instrument: string;
  step: number;
  /** Notehead left edge, px inside the SVG. */
  x: number;
  /** Notehead centre y, px inside the SVG. */
  y: number;
  barIndex: number;
  slotIndex: number;
  time: number; articulation?:Articulation|null;
};

type BarGeometry = {
  bar: StaffBar;
  x0: number;
  x1: number;
  y: number;
  sixteenthSeconds: number; unitSeconds:number; totalUnits:number; numerator:number; denominator:number;
};

type StaffGeometry = {
  hits: RenderedHit[];
  bars: BarGeometry[];
  /** px per diatonic step, calibrated from rendered notes (fallback 5). */
  pxPerStep: number;
  stepRef: number;
  yRef: number;
};

type DragState = {
  eventId: string;
  barIndex: number;
  startTime: number;
  startStep: number;
  startX: number;
  startY: number;
  moved: boolean;
  targetTime: number;
  targetInstrument: string;
} | null;

export default function DrumStaff({
  events,
  ghostEvents = [],
  bars,
  visibleInstruments,
  selectedEventId,
  selectedEventIds,
  onSelectEvent,
  onSelectEvents,
  onCommit,
  onSeek,
  playheadSource,
  zoom,
  onZoomChange,
}: DrumStaffProps) {
  const outerRef = React.useRef<HTMLDivElement | null>(null);
  const svgRef = React.useRef<HTMLDivElement | null>(null);
  const nowlineRef = React.useRef<HTMLSpanElement | null>(null);
  const [containerWidth, setContainerWidth] = React.useState(960);
  const [page, setPage] = React.useState(0);
  const [geometry, setGeometry] = React.useState<StaffGeometry | null>(null);
  const [ghost, setGhost] = React.useState<{ x: number; y: number; label: string } | null>(null);
  const dragRef = React.useRef<DragState>(null);
  const seekCandidateRef = React.useRef<{ x: number; y: number } | null>(null);
  /** Follow-playback (P0-1): on by default, Hold trail, now-line at the
   * left third. §5 Q1 was left open by the plan; these are the defaults
   * the plan itself recommends (Hold default, manual toggle to change). */
  const [followEnabled, setFollowEnabled] = React.useState(true);
  const [nowPosition, setNowPosition] = React.useState<"third" | "center">("third");
  const [trailMode, setTrailMode] = React.useState<TrailMode>("hold");
  const [snapMode,setSnapMode]=React.useState<SnapMode>("16th");
  const [trail, setTrail] = React.useState<TrailState>({ ids: [], time: -1 });
  const trailRef = React.useRef<TrailState>({ ids: [], time: -1 });
  const geometryRef = React.useRef<StaffGeometry | null>(null);
  const pageRef = React.useRef(0);
  const nowlineLeftRef = React.useRef(-1);
  /** Bar to vertically anchor-scroll to after a follow page-turn. */
  const followScrollPendingRef = React.useRef<number | null>(null);
  /** {time, offsetX} to hold still across a Ctrl+wheel zoom redraw. */
  const zoomAnchorRef = React.useRef<{ time: number; offsetX: number } | null>(null);
  /** Latest props for the rAF / wheel listeners (attached once). The
   * initial value is overwritten by the sync effect below before any
   * listener reads it. */
  const latestRef = React.useRef({
    bars,
    events,
    trailMode,
    zoom,
    onZoomChange,
    pageSpanSeconds: 0,
  });
  React.useEffect(() => {
    latestRef.current = {
      bars,
      events,
      trailMode,
      zoom,
      onZoomChange,
      pageSpanSeconds,
    };
  });

  const pageCount = Math.max(1, Math.ceil(bars.length / BARS_PER_PAGE));
  const safePage = Math.min(page, pageCount - 1);
  // Memoized: a fresh slice every render would retrigger the VexFlow draw
  // effect (pageBars is in its deps) and redraw the staff in a loop.
  const pageBars = React.useMemo(
    () => bars.slice(safePage * BARS_PER_PAGE, (safePage + 1) * BARS_PER_PAGE),
    [bars, safePage],
  );
  const pageSpanSeconds =
    pageBars.length > 0 ? pageBars[pageBars.length - 1].end - pageBars[0].start : 0;
  const fitWidth = Math.max(320, containerWidth - 4);
  /** Drawn page width: fit the container, or zoom px/s over the page span. */
  // Dense bars (16ths throughout) need ~16px per notehead or the
  // x-heads touch; widen past the container and let it scroll.
  const maxBarHits = pageBars.reduce((m, b) => Math.max(m,
    events.filter((e) => e.time_seconds >= b.start && e.time_seconds < b.end).length), 0);
  const densityWidth = STAVE_X * 2 + 64 + BARS_PER_SYSTEM * (Math.min(24, maxBarHits) * 16 + 36);
  const drawWidth = Math.max(densityWidth,
    zoom === null ? fitWidth : Math.max(fitWidth, zoom * pageSpanSeconds));
  const visibleSet = React.useMemo(() => new Set(visibleInstruments), [visibleInstruments]);

  React.useEffect(() => {
    geometryRef.current = geometry;
  }, [geometry]);
  React.useEffect(() => {
    pageRef.current = safePage;
  }, [safePage]);

  React.useEffect(() => {
    const el = outerRef.current;
    if (!el) return;
    const update = () => setContainerWidth(el.clientWidth || 960);
    update();
    const observer = new ResizeObserver(update);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  React.useEffect(() => {
    let cancelled = false;
    void (async () => {
      await ensureMusicFonts();
      if (!cancelled) draw();
    })();
    return () => {
      cancelled = true;
    };
    function draw() {
      const host = svgRef.current;
      if (!host || pageBars.length === 0) {
        setGeometry(null);
        return;
      }
    const visibleEvents = events.filter((event) => visibleSet.has(event.instrument));
    const visibleGhosts = ghostEvents.filter((event) => visibleSet.has(event.instrument));
    const ghostIds = new Set(visibleGhosts.map((event) => event.id));
    // Real events first: buildStaffBars collapses same-instrument hits
    // in one slot, and a real hit must win over a ghost in that slot.
    const laid = buildStaffBars([...visibleEvents, ...visibleGhosts], pageBars);
    host.innerHTML = "";
    const width = drawWidth;
    const rows = Math.ceil(pageBars.length / BARS_PER_SYSTEM);
    // Paper fits the drawn systems: last row only needs room for the
    // feet stems below the staff (~148px from the stave top), not a
    // full extra row pitch — no blank half-panel under the music.
    const height = STAVE_TOP + (rows - 1) * STAVE_HEIGHT + 148;
    const renderer = new Renderer(host, Renderer.Backends.SVG);
    renderer.resize(width, height);
    const context = renderer.getContext();
    // 谱面用纸面浅底 + 深色墨迹：符干、连梁、谱线同为深色，
    // 不再出现深底上黑符干看不见、符头却发白的混杂对比。
    const ink = "#1c2430";
    context.setFillStyle(ink);
    context.setStrokeStyle("#3f4a5a");
    const hits: RenderedHit[] = [];
    const barGeometry: BarGeometry[] = [];
    laid.forEach((barNotes, barIndex) => {
      // PDF layout: 4 bars per system, hands stem-up / feet stem-down,
      // 16ths beamed per beat (4 per group), rests merged.
      const col = barIndex % BARS_PER_SYSTEM;
      const row = Math.floor(barIndex / BARS_PER_SYSTEM);
      const widths = systemBarWidths(width - STAVE_X * 2, BARS_PER_SYSTEM);
      const barWidth = widths[col];
      const x = STAVE_X + widths.slice(0, col).reduce((a, b) => a + b, 0);
      const y = STAVE_TOP + row * STAVE_HEIGHT;
      const stave = new Stave(x, y, barWidth, { spacingBetweenLinesPx: 12 });
      if (col === 0) stave.setClef("percussion");
      // Time signature only at the very start or where the meter
      // changes — never repeated at a system/page start (the clef is).
      // The previous bar may sit on the previous page, so look it up
      // in the full bar list, not just this page's laid-out bars.
      const globalIndex = safePage * BARS_PER_PAGE + barIndex;
      const prevBar = globalIndex > 0 ? bars[globalIndex - 1] : null;
      const prevMeter = prevBar ? `${prevBar.numerator ?? 4}/${prevBar.denominator ?? 4}` : null;
      const meter = `${barNotes.numerator}/${barNotes.denominator}`;
      if (prevMeter === null || meter !== prevMeter) {
        const timeSig = new TimeSignature(meter);
        stave.addModifier(timeSig, StaveModifierPosition.BEGIN);
      }
      if (barIndex === pageBars.length - 1) stave.setEndBarType(BarlineType.END);
      if (col === 0) stave.setMeasure(barNotes.bar.number);
      stave.setStyle({ fillStyle: ink, strokeStyle: "#3f4a5a" });
      stave.setContext(context).draw();
      const noteRefs: { note: StaveNote; slotIndex: number; hits: { eventId: string; instrument: string; articulation?:Articulation|null }[] }[] = [];
      const isFoot = (inst: string) => inst === "kick" || inst === "pedal_hihat";
      const buildVoice = (foot: boolean) => {
        const tickables:(StaveNote|GhostNote)[]=[];const beamGroups:StaveNote[][]=[];const tuplets:Tuplet[]=[];
        let run:StaveNote[]=[];let tripRun:StaveNote[]=[];
        const flushRun=()=>{if(run.length>=2)beamGroups.push(run);run=[];};
        const flushTrip=()=>{if(tripRun.length>=2)tuplets.push(new Tuplet(tripRun,{numNotes:3,notesOccupied:2,bracketed:true,ratioed:false}));tripRun=[];};
        const group=beatGroupUnits(barNotes.numerator,barNotes.denominator);
        for(const seg of buildVoiceSegments(barNotes,foot)){
          if(seg.kind==="rest"){
            flushRun();flushTrip();
            const dur=seg.duration+"d".repeat(seg.dots);
            const rest=new StaveNote({keys:[restKeyForVoice(foot)],duration:dur+"r",clef:"percussion",stemDirection:foot?-1:1});
            if(rest instanceof StaveNote){rest.setStyle({fillStyle:ink,strokeStyle:ink});rest.setStemStyle({fillStyle:ink,strokeStyle:ink});}
            if(seg.dots)Dot.buildAndAttach([rest],{all:true});
            tickables.push(rest);continue;
          }
          const ascending=[...seg.hits].sort((a,b)=>positionForInstrument(a.instrument).step-positionForInstrument(b.instrument).step);
          const dur=seg.duration+"d".repeat(seg.dots);
          const note=new StaveNote({keys:ascending.map(h=>{const pos=positionForInstrument(h.instrument);return pos.noteType==="x"?pos.key+"/x":pos.key;}),duration:dur,clef:"percussion",stemDirection:foot?-1:1,});
          if(seg.dots)Dot.buildAndAttach([note],{all:true});
          note.setStemLength(44);note.setStyle({fillStyle:ink,strokeStyle:ink});note.setStemStyle({fillStyle:ink,strokeStyle:ink});
          ascending.forEach((h,ki)=>{if(ghostIds.has(h.eventId))note.setKeyStyle(ki,{fillStyle:"#8a94a6",strokeStyle:"#8a94a6"});});
          noteRefs.push({note,slotIndex:seg.startUnit,hits:ascending.map(h=>({eventId:h.eventId,instrument:h.instrument,articulation:h.articulation??null}))});
          tickables.push(note);
          const beamable=seg.durationUnits<=6;
          if(beamable){if(run.length&&seg.startUnit%group===0)flushRun();run.push(note);}else flushRun();
          if(seg.tuplet){if(tripRun.length&&seg.startUnit%12===0)flushTrip();tripRun.push(note);}else flushTrip();
        }
        flushRun();flushTrip();
        const voice=new Voice({numBeats:barNotes.numerator,beatValue:barNotes.denominator}).setStrict(false).addTickables(tickables);
        return{voice,beams:beamGroups.map(g=>{const b=new Beam(g);b.renderOptions.beamWidth=3.2;return b;}),tuplets};
      };
      const hands = buildVoice(false);
      const feet = buildVoice(true);
      const formatWidth = barWidth - (stave.getNoteStartX() - stave.getX()) - 10;
      new Formatter().joinVoices([hands.voice, feet.voice]).format([hands.voice, feet.voice], Math.max(60, formatWidth));
      hands.voice.draw(context, stave);
      feet.voice.draw(context, stave);
      [...hands.beams, ...feet.beams].forEach((b) => { b.setStyle({ fillStyle: ink, strokeStyle: ink }); b.setContext(context).draw(); });
      [...hands.tuplets,...feet.tuplets].forEach(t=>{t.setStyle({fillStyle:ink,strokeStyle:ink});t.setContext(context).draw();});
      for (const ref of noteRefs) {
        const ys = ref.note.getYs();
        ref.hits.forEach((hit, keyIndex) => {
          if (ghostIds.has(hit.eventId)) return;
          hits.push({
            eventId: hit.eventId,
            instrument: hit.instrument,
            step: positionForInstrument(hit.instrument).step,
            x: ref.note.getAbsoluteX(),
            y: ys[keyIndex] ?? y + 40,
            barIndex,
            slotIndex: ref.slotIndex,
            articulation: hit.articulation ?? null,
            time: barNotes.slots[ref.slotIndex].time,
          });
        });
      }
      // Geometry guard: modifier zone, noteheads and rests must not
      // intersect. Same-chord heads share x at different y (fine);
      // stems/beams legitimately cross staff lines (not boxed).
      if (import.meta.env?.DEV) {
        const boxes: StaffBox[] = [{ x: stave.getX(), y, w: stave.getNoteStartX() - stave.getX(), h: 48, label: "clef/time" }];
        for (const ref of noteRefs) ref.note.getYs().forEach((ny, ki) =>
          boxes.push({ x: ref.note.getAbsoluteX(), y: ny - 5, w: 11, h: 10, label: ref.hits[ki]?.instrument ?? "note" }));
        const bad = findBoxOverlaps(boxes).filter(([a, b]) => a.label === "clef/time" || b.label === "clef/time" ||
          Math.abs(a.x - b.x) > 2);
        if (bad.length) console.warn("[staff] overlap", barNotes.bar.number, bad.map(([a,b])=>`${a.label}/${b.label}`));
      }
      barGeometry.push({
        bar: barNotes.bar,
        x0: stave.getNoteStartX(),
        x1: stave.getX() + stave.getWidth(),
        y,
        sixteenthSeconds: barNotes.sixteenthSeconds, unitSeconds:barNotes.unitSeconds,totalUnits:barNotes.totalUnits,numerator:barNotes.numerator,denominator:barNotes.denominator,
      });
    });
    // Calibrate px-per-step from two rendered notes at different steps;
    // fall back to VexFlow's default 5 px per diatonic step.
    let pxPerStep = 5;
    let stepRef = 1;
    let yRef = 0;
    const byStep = new Map<number, number>();
    for (const hit of hits) if (!byStep.has(hit.step)) byStep.set(hit.step, hit.y);
    const steps = [...byStep.keys()];
    if (steps.length >= 2) {
      const a = steps[0];
      const b = steps[1];
      const derived = Math.abs(byStep.get(a)! - byStep.get(b)!) / Math.abs(a - b);
      if (derived > 0.5 && derived < 20) pxPerStep = derived;
      stepRef = a;
      yRef = byStep.get(a)!;
    } else if (steps.length === 1) {
      stepRef = steps[0];
      yRef = byStep.get(steps[0])!;
    }
    setGeometry({ hits, bars: barGeometry, pxPerStep, stepRef, yRef });
    }
  }, [events, ghostEvents, pageBars, safePage, visibleSet, containerWidth, zoom, drawWidth]);

  /** Reset the trail when the bar grid is rebuilt (new project / tempo). */
  const barsKey = bars.length
    ? `${bars[0].number}:${bars[0].start}:${bars[bars.length - 1].end}`
    : "";
  React.useEffect(() => {
    trailRef.current = { ids: [], time: -1 };
    setTrail({ ids: [], time: -1 });
  }, [barsKey]);

  /** Ctrl+wheel zoom on the staff (native listener: React wheel handlers
   * are passive, so preventDefault would not stop the browser zoom).
   * The time under the cursor is held still across the redraw. */
  React.useEffect(() => {
    const el = outerRef.current;
    if (!el) return;
    const onWheel = (event: WheelEvent) => {
      if (!event.ctrlKey && !event.metaKey) return;
      event.preventDefault();
      const latest = latestRef.current;
      const rect = el.getBoundingClientRect();
      const offsetX = event.clientX - rect.left;
      const geo = geometryRef.current;
      let time = 0;
      if (geo) {
        const x = offsetX + el.scrollLeft;
        const barGeo = geo.bars.find((bar) => x >= bar.x0 - 4 && x <= bar.x1 + 4);
        if (barGeo) {
          const frac = (x - barGeo.x0) / Math.max(1, barGeo.x1 - barGeo.x0);
          time =
            barGeo.bar.start +
            Math.min(1, Math.max(0, frac)) * (barGeo.bar.end - barGeo.bar.start);
        }
      }
      if (time === 0 && latest.bars.length > 0) {
        time =
          (latest.bars[0].start + latest.bars[latest.bars.length - 1].end) / 2;
      }
      const fit = fitZoom(el.clientWidth, latest.pageSpanSeconds);
      zoomAnchorRef.current = { time, offsetX };
      latest.onZoomChange(
        zoomByFactor(latest.zoom, fit, wheelZoomFactor(event.deltaY)),
      );
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, []);

  /** Follow-playback (P0-1): one rAF loop, no React state per frame.
   * Reads the shared playhead source, turns the page when the current bar
   * leaves it, moves the now-line straight in the DOM, and advances the
   * trail (state only when the marked set changes, so no VexFlow redraw). */
  React.useEffect(() => {
    if (!followEnabled) {
      const line = nowlineRef.current;
      if (line) line.style.display = "none";
      return;
    }
    let raf = 0;
    const tick = () => {
      const latest = latestRef.current;
      const t = playheadSource.getSnapshot();
      const geo = geometryRef.current;
      if (geo && latest.bars.length > 0) {
        const barIndex = findBarIndexAtTime(latest.bars, t);
        if (barIndex >= 0) {
          const targetPage = pageIndexForBar(barIndex, BARS_PER_PAGE);
          if (targetPage !== pageRef.current) {
            followScrollPendingRef.current = barIndex;
            setPage(targetPage);
          }
          const localBar = barIndex - pageRef.current * BARS_PER_PAGE;
          const barGeo = geo.bars[localBar];
          const line = nowlineRef.current;
          if (line) {
            if (barGeo) {
              const frac = Math.min(
                1,
                Math.max(
                  0,
                  (t - barGeo.bar.start) /
                    Math.max(0.001, barGeo.bar.end - barGeo.bar.start),
                ),
              );
              const left = barGeo.x0 + frac * (barGeo.x1 - barGeo.x0);
              if (Math.abs(left - nowlineLeftRef.current) > 0.5 || line.style.display === "none") {
                line.style.display = "block";
                line.style.left = `${left}px`;
                line.style.top = `${barGeo.y - 2}px`;
                line.style.height = `${STAVE_HEIGHT}px`;
                nowlineLeftRef.current = left;
              }
            } else if (line.style.display !== "none") {
              line.style.display = "none";
            }
          }
          const next = updateTrail(
            trailRef.current,
            latest.events.map((event) => ({ eventId: event.id, time: event.time_seconds })),
            t,
            latest.trailMode,
          );
          if (next.ids.join(",") !== trailRef.current.ids.join(",")) {
            trailRef.current = next;
            setTrail(next);
          }
        }
      }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [followEnabled, playheadSource]);

  /** After a follow page-turn, scroll the active bar's row to the NOW
   * anchor (left third / centred) inside the visible staff height; a
   * no-op when the page fits. After a Ctrl+wheel zoom, restore the time
   * that was under the cursor. */
  React.useLayoutEffect(() => {
    const outer = outerRef.current;
    if (!outer || !geometry) return;
    const followBar = followScrollPendingRef.current;
    if (followBar !== null) {
      followScrollPendingRef.current = null;
      if (followEnabled) {
        const localBar = followBar - safePage * BARS_PER_PAGE;
        const barGeo = geometry.bars[localBar];
        if (barGeo) {
          const anchorFrac = nowPosition === "center" ? 0.5 : 1 / 3;
          const targetTop = barGeo.y - anchorFrac * outer.clientHeight;
          if (targetTop > 0) outer.scrollTop = targetTop;
        }
      }
    }
    const anchor = zoomAnchorRef.current;
    if (anchor) {
      zoomAnchorRef.current = null;
      const barIndex = findBarIndexAtTime(bars, anchor.time);
      if (barIndex >= 0) {
        const localBar = barIndex - safePage * BARS_PER_PAGE;
        const barGeo = geometry.bars[localBar];
        if (barGeo) {
          const frac =
            (anchor.time - barGeo.bar.start) /
            Math.max(0.001, barGeo.bar.end - barGeo.bar.start);
          const x = barGeo.x0 + frac * (barGeo.x1 - barGeo.x0);
          outer.scrollLeft = Math.max(0, x - anchor.offsetX);
        }
      }
    }
  }, [geometry, safePage, bars, followEnabled, nowPosition]);

  const yForStep = (step: number, geo: StaffGeometry) =>
    geo.yRef - (step - geo.stepRef) * geo.pxPerStep;

  const hitAt = (x: number, y: number, geo: StaffGeometry): RenderedHit | null => {
    let best: RenderedHit | null = null;
    let bestScore = Number.POSITIVE_INFINITY;
    for (const hit of geo.hits) {
      const dx = Math.abs(x - (hit.x + 7));
      const dy = Math.abs(y - hit.y);
      if (dx > 14 || dy > 10) continue;
      const score = dx * dx + dy * dy;
      if (score < bestScore) {
        bestScore = score;
        best = hit;
      }
    }
    return best;
  };

  const barAtX = (x: number, y: number, geo: StaffGeometry): BarGeometry | null => {
    for (const bar of geo.bars) {
      if (x >= bar.x0 - 4 && x <= bar.x1 + 4 && y >= bar.y - 4 && y <= bar.y + STAVE_HEIGHT) return bar;
    }
    return null;
  };

  const localPoint = (clientX: number, clientY: number) => {
    const rect = svgRef.current?.getBoundingClientRect();
    if (!rect) return null;
    return { x: clientX - rect.left, y: clientY - rect.top };
  };

  const handlePointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    const geo = geometry;
    if (!geo || event.button !== 0) return;
    const point = localPoint(event.clientX, event.clientY);
    if (!point) return;
    const hit = hitAt(point.x, point.y, geo);
    if (hit) {
      onSelectEvent(hit.eventId);
      onSelectEvents([hit.eventId]);
      dragRef.current = {
        eventId: hit.eventId,
        barIndex: hit.barIndex,
        startTime: hit.time,
        startStep: hit.step,
        startX: point.x,
        startY: point.y,
        moved: false,
        targetTime: hit.time,
        targetInstrument: hit.instrument,
      };
      seekCandidateRef.current = null;
      (event.currentTarget as HTMLDivElement).setPointerCapture(event.pointerId);
    } else {
      dragRef.current = null;
      seekCandidateRef.current = { x: point.x, y: point.y };
    }
  };

  const handlePointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const geo = geometry;
    const drag = dragRef.current;
    if (!geo || !drag) return;
    const point = localPoint(event.clientX, event.clientY);
    if (!point) return;
    const dx = point.x - drag.startX;
    const dy = point.y - drag.startY;
    if (!drag.moved && Math.abs(dx) < 3 && Math.abs(dy) < 3) return;
    drag.moved = true;
    const barGeo = geo.bars[drag.barIndex];
    if (!barGeo) return;
    const pxPerSecond = (barGeo.x1 - barGeo.x0) / (barGeo.bar.end - barGeo.bar.start);
    const rawTime = drag.startTime + dx / pxPerSecond;
    const stepUnits=snapMode==="triplet"?4:snapMode==="free"?1:3;
    const snapped=barGeo.bar.start+Math.max(0,Math.min(barGeo.totalUnits-1,Math.round(((rawTime-barGeo.bar.start)/barGeo.unitSeconds)/stepUnits)*stepUnits))*barGeo.unitSeconds;
    const targetStep = drag.startStep + Math.round(-dy / geo.pxPerStep);
    const targetInstrument = instrumentAtStep(targetStep);
    drag.targetTime = snapped;
    drag.targetInstrument = targetInstrument;
    setGhost({
      x: barGeo.x0 + (snapped - barGeo.bar.start) * pxPerSecond,
      y: yForStep(positionForInstrument(targetInstrument).step, geo),
      label: `${targetInstrument} · ${snapped.toFixed(2)}s`,
    });
  };

  const handlePointerUp = (event: React.PointerEvent<HTMLDivElement>) => {
    const geo = geometry;
    const drag = dragRef.current;
    dragRef.current = null;
    setGhost(null);
    if (!geo) return;
    const point = localPoint(event.clientX, event.clientY);
    if (!point) return;
    if (drag) {
      if (!drag.moved) return;
      const original = events.find((item) => item.id === drag.eventId);
      if (!original) return;
      const changes: { time_seconds?: number; instrument?: string } = {};
      if (Math.abs(drag.targetTime - original.time_seconds) > 0.001) {
        changes.time_seconds = Math.max(0, drag.targetTime);
      }
      if (drag.targetInstrument !== original.instrument) {
        changes.instrument = drag.targetInstrument;
      }
      if (Object.keys(changes).length > 0) {
        onCommit({ added: [], changed: [{ eventId: drag.eventId, changes }], removed: [] });
      }
      return;
    }
    const seekFrom = seekCandidateRef.current;
    seekCandidateRef.current = null;
    if (!seekFrom) return;
    if (Math.abs(point.x - seekFrom.x) > 3 || Math.abs(point.y - seekFrom.y) > 3) return;
    const barGeo = barAtX(point.x, point.y, geo);
    if (!barGeo) return;
    const pxPerSecond = (barGeo.x1 - barGeo.x0) / (barGeo.bar.end - barGeo.bar.start);
    const time = Math.max(
      barGeo.bar.start,
      Math.min(barGeo.bar.end, barGeo.bar.start + (point.x - barGeo.x0) / pxPerSecond),
    );
    onSeek(time);
  };

  const applyArticulation=(art:Articulation|null)=>{
    if(!selectedEventIds.length)return;
    onCommit({added:[],changed:selectedEventIds.map(id=>({eventId:id,changes:art?{articulation:art}:{clear_articulation:true}})),removed:[]});
  };
  const handleKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if(!selectedEventIds.length)return;
    const key=event.key.toLowerCase();
    if(event.key==="Delete"||event.key==="Backspace"){event.preventDefault();onCommit({added:[],changed:[],removed:[...selectedEventIds]});return;}
    const art=ARTICULATIONS.find(a=>a.key===key);
    if(art&&!event.ctrlKey&&!event.metaKey){event.preventDefault();applyArticulation(art.id);return;}
    if(event.key.startsWith("Arrow")){
      event.preventDefault();
      const geo=geometry;const first=geo?.hits.find(h=>selectedEventIds.includes(h.eventId));
      const barGeo=first?geo!.bars[first.barIndex]:null;
      const stepSec=barGeo?(snapMode==="triplet"?4:3)*barGeo.unitSeconds:0.125;
      const changed=selectedEventIds.map(id=>{
        const ev=events.find(e=>e.id===id)!;
        if(event.key==="ArrowLeft")return{eventId:id,changes:{time_seconds:Math.max(0,ev.time_seconds-stepSec)}};
        if(event.key==="ArrowRight")return{eventId:id,changes:{time_seconds:ev.time_seconds+stepSec}};
        const pos=positionForInstrument(ev.instrument).step+(event.key==="ArrowUp"?1:-1);
        return{eventId:id,changes:{instrument:instrumentAtStep(pos)}};
      });
      onCommit({added:[],changed,removed:[]});
    }
  };

  const selectedHits = (geometry?.hits ?? []).filter((hit) =>
    selectedEventIds.includes(hit.eventId),
  );
  const trailIdSet = React.useMemo(() => new Set(trail.ids), [trail.ids]);
  const trailHits = (geometry?.hits ?? []).filter((hit) =>
    trailIdSet.has(hit.eventId),
  );

  return (
    <div className="drum-staff-panel">
      <div className="drum-staff-heading">
        <div>
          <p className="eyebrow">DRUM STAFF · EDITABLE</p>
          <h3>鼓谱 · 可直接改</h3>
        </div>
        <span>
          {bars.length} 个小节 · 点符头选中，拖动移时间/改鼓件，←→移格 ↑↓改类，G/A/F 技法，Delete 删除
        </span>
      </div>
      <div className="drum-staff-toolbar">
        <button
          type="button"
          disabled={safePage <= 0}
          onClick={() => setPage((value) => Math.max(0, value - 1))}
        >
          ← 上一页
        </button>
        <span>
          第 {safePage + 1} / {pageCount} 页 · 第{" "}
          {pageBars.length ? pageBars[0].number : 0}–
          {pageBars.length ? pageBars[pageBars.length - 1].number : 0} 小节
        </span>
        <button
          type="button"
          disabled={safePage >= pageCount - 1}
          onClick={() => setPage((value) => Math.min(pageCount - 1, value + 1))}
        >
          下一页 →
        </button>
        <span className="drum-staff-meter" title="当前页拍号">{pageBars.length?`${pageBars[0].numerator??4}/${pageBars[0].denominator??4}`:"4/4"}</span>
        <span role="group" aria-label="吸附">{([["16th","16分"],["triplet","三连音"],["free","自由"]] as [SnapMode,string][]).map(([m,label])=>(
          <button key={m} type="button" className={snapMode===m?"drum-staff-follow-on":""} aria-pressed={snapMode===m} onClick={()=>setSnapMode(m)}>{label}</button>))}</span>
        <span role="group" aria-label="技法">{ARTICULATIONS.map(a=>(
          <button key={a.id} type="button" disabled={!selectedEventIds.length} title={`${a.label} (${a.key.toUpperCase()})`} onClick={()=>applyArticulation(a.id)}>{a.mark} {a.label}</button>))}
          <button type="button" disabled={!selectedEventIds.length} onClick={()=>applyArticulation(null)}>清除技法</button></span>
        <span className="drum-staff-follow" role="group" aria-label="跟随播放">
          <button
            type="button"
            className={followEnabled ? "drum-staff-follow-on" : ""}
            aria-pressed={followEnabled}
            onClick={() => setFollowEnabled((value) => !value)}
            title="播放时谱面自动跟随：当前小节滚入视野，奏过的音符留品红墨色"
          >
            {followEnabled ? "跟随播放：开" : "跟随播放：关"}
          </button>
          {followEnabled && (
            <>
              <label>
                光标位置
                <select
                  value={nowPosition}
                  onChange={(event) =>
                    setNowPosition(event.target.value as "third" | "center")
                  }
                >
                  <option value="third">左三分之一</option>
                  <option value="center">居中</option>
                </select>
              </label>
              <label>
                已奏轨迹
                <select
                  value={trailMode}
                  onChange={(event) =>
                    setTrailMode(event.target.value as TrailMode)
                  }
                >
                  <option value="hold">保留</option>
                  <option value="flash">仅当前</option>
                </select>
              </label>
            </>
          )}
        </span>
        <small>每页 {BARS_PER_PAGE} 小节；只画当前页，长歌不一次画全曲。Ctrl+滚轮缩放谱面。</small>
      </div>
      {pageBars.length === 0 ? (
        <p className="drum-staff-empty">暂无小节网格，先完成一次分析。</p>
      ) : (
        <div
          ref={outerRef}
          className="drum-staff-page"
          tabIndex={0}
          role="application"
          aria-label="可编辑鼓谱"
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={() => {
            dragRef.current = null;
            seekCandidateRef.current = null;
            setGhost(null);
          }}
          onKeyDown={handleKeyDown}
        >
          <div ref={svgRef} className="drum-staff-svg" />
          {followEnabled && (
            <span
              ref={nowlineRef}
              className="drum-staff-nowline"
              style={{ display: "none" }}
              aria-hidden="true"
            />
          )}
          {followEnabled &&
            trailHits.map((hit) => (
              <span
                key={`trail-${hit.eventId}`}
                className="drum-staff-trail"
                style={{ left: hit.x + 7, top: hit.y }}
                aria-hidden="true"
              />
            ))}
          {selectedHits.map((hit) => (
            <span
              key={hit.eventId}
              className="drum-staff-selected"
              style={{
                left: hit.x - 3,
                top: hit.y - 10,
                background: INSTRUMENT_COLORS[hit.instrument] ?? "#94a3b8",
              }}
              aria-hidden="true"
            />
          ))}
          {(geometry?.hits??[]).filter(h=>h.articulation||h.instrument==='open_hihat').map(hit=>(
            <span key={`art-${hit.eventId}`} className="drum-staff-articulation" style={{left:hit.x+1,top:hit.y-(hit.articulation?44:58)}} aria-hidden="true">
              {hit.articulation?ARTICULATIONS.find(a=>a.id===hit.articulation)?.mark:'○'}</span>))}
          {ghost && (
            <span className="drum-staff-ghost" style={{ left: ghost.x - 3, top: ghost.y - 10 }}>
              {ghost.label}
            </span>
          )}
        </div>
      )}
      <small className="drum-staff-note">
        与钢琴卷帘共用同一套鼓事件：在谱面上的改动会同步到卷帘、事件表与 MIDI。
        混和弦（底鼓 + 镲同在一拍）暂按普通符头画，鼓件信息仍在事件里。
        {selectedEventId
          ? "已选鼓点与卷帘 / 事件表同步。"
          : "点一个符头开始改。"}
      </small>
    </div>
  );
}
