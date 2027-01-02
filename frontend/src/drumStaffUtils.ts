/**
 * Mapping between the canonical DrumEvent model and the editable drum
 * staff (DrumStaff.tsx, VexFlow 5, MIT).
 *
 * Staff positions follow the Weinberg/PAS drum-notation conventions
 * already recorded in the project memory: crash above the staff on a
 * ledger line, hi-hat in the space above the top line, ride on the top
 * line, snare in the 3rd space, high tom in the 4th space, mid tom on
 * the 3rd line, low tom in the 2nd space, kick in the bottom space,
 * pedal hi-hat below the staff.
 *
 * Positions are counted in diatonic steps above the bottom line (E4 =
 * 0): each step is half a staff-line gap (5 px at VexFlow's default
 * 10 px line spacing). Cymbals render with x noteheads, drums with
 * normal heads. A chord that mixes cymbals and drums renders with
 * normal heads — VexFlow's StaveNote carries one head type per note,
 * so the mixed case is a deliberate v1 simplification, not a bug.
 *
 * This module is pure: it knows nothing about VexFlow or the DOM, so
 * it is unit-testable on its own. The component only consumes the
 * slot layout it produces.
 */

export type Articulation = "accent"|"ghost"|"flam"|"roll"|"rimshot"|"cross_stick"|"choke"|"bell"|"half_open";
export const ARTICULATIONS: {id:Articulation;label:string;mark:string;key:string}[]=[
 {id:"accent",label:"重音",mark:">",key:"a"},{id:"ghost",label:"鬼音",mark:"( )",key:"g"},
 {id:"flam",label:"flam",mark:"𝄽",key:"f"},{id:"roll",label:"roll",mark:"///",key:"r"},
 {id:"rimshot",label:"rimshot",mark:"⊘",key:"s"},{id:"cross_stick",label:"cross-stick",mark:"×",key:"x"},
 {id:"choke",label:"choke",mark:"+",key:"c"},{id:"bell",label:"bell",mark:"◆",key:"b"},
 {id:"half_open",label:"半开",mark:"ø",key:"h"}];
export type DrumEventLike = {
  id: string; time_seconds: number; instrument: string; velocity: number;
  articulation?: Articulation | null;
};

export type StaffBar = { number:number; start:number; end:number; numerator?:number; denominator?:number };

export type StaffHit = { eventId:string; instrument:string; velocity:number; time:number; articulation?:Articulation|null };

export type StaffSlot = { index:number; time:number; hits:StaffHit[] };

export type StaffBarNotes = { bar:StaffBar; sixteenthSeconds:number; unitSeconds:number; totalUnits:number; numerator:number; denominator:number; slots:StaffSlot[] };
export const UNITS_PER_QUARTER=12;
export function meterOf(bar:StaffBar){return{numerator:bar.numerator??4,denominator:bar.denominator??4}}
export function totalUnitsForMeter(n:number,d:number){return Math.round(n*4/d*UNITS_PER_QUARTER)}
export function beatGroupUnits(n:number,d:number){return d===8&&n>3&&n%3===0?18:Math.round(48/d)}

/** One drum lane's place on the staff. `step` is diatonic steps above E4. */
export type StaffPosition = {
  instrument: string;
  /** VexFlow key on a treble/percussion staff. */
  key: string;
  step: number;
  /** "x" for cymbals (x notehead), undefined for drums (normal head). */
  noteType?: "x";
  label: string;
};

export const STAFF_POSITIONS: StaffPosition[] = [
  { instrument: "crash", key: "a/5", step: 10, noteType: "x", label: "crash" },
  { instrument: "closed_hihat", key: "g/5", step: 9, noteType: "x", label: "closed hihat" },
  { instrument: "open_hihat", key: "g/5", step: 9, noteType: "x", label: "open hihat" },
  { instrument: "ride", key: "f/5", step: 8, noteType: "x", label: "ride" },
  { instrument: "high_tom", key: "e/5", step: 7, label: "high tom" },
  { instrument: "snare", key: "c/5", step: 5, label: "snare" },
  { instrument: "mid_tom", key: "b/4", step: 4, label: "mid tom" },
  // 低落地嗵按 MuseScore 金标准放 G4（GM 41），不是 Weinberg 的 A4；
  // 与 MusicXML 导出（display-step/octave）保持同一显示位置。
  { instrument: "low_tom", key: "a/4", step: 3, label: "low tom" },
  { instrument: "kick", key: "f/4", step: 1, label: "kick" },
  { instrument: "pedal_hihat", key: "d/4", step: -1, noteType: "x", label: "pedal hihat" },
  { instrument: "other", key: "c/5", step: 5, label: "other" },
];

const POSITION_BY_INSTRUMENT = new Map(
  STAFF_POSITIONS.map((position) => [position.instrument, position]),
);
const FALLBACK = POSITION_BY_INSTRUMENT.get("other")!;

export function positionForInstrument(instrument: string): StaffPosition {
  return POSITION_BY_INSTRUMENT.get(instrument) ?? FALLBACK;
}

export function isCymbal(instrument: string): boolean {
  return positionForInstrument(instrument).noteType === "x";
}

/** Nearest lane for a dragged notehead, by diatonic step. */
export function instrumentAtStep(step: number): string {
  let best = FALLBACK;
  let bestDistance = Number.POSITIVE_INFINITY;
  for (const position of STAFF_POSITIONS) {
    if (position.instrument === "other") continue;
    const distance = Math.abs(position.step - step);
    if (distance < bestDistance) {
      bestDistance = distance;
      best = position;
    }
  }
  return best.instrument;
}

/** Legacy constant: 16th slots in 4/4. Real bars use totalUnits. */
export const SLOTS_PER_BAR = 16;
export function buildStaffBars(events: DrumEventLike[], bars: StaffBar[]): StaffBarNotes[] {
  const sorted=[...events].sort((a,b)=>a.time_seconds-b.time_seconds);
  return bars.map((bar)=>{
    const {numerator,denominator}=meterOf(bar);
    const totalUnits=totalUnitsForMeter(numerator,denominator);
    const unitSeconds=(bar.end-bar.start)/totalUnits;
    const sixteenthSeconds=unitSeconds*3;
    const slots:StaffSlot[]=Array.from({length:totalUnits},(_,index)=>({index,time:bar.start+index*unitSeconds,hits:[]}));
    for(const event of sorted){
      if(event.time_seconds<bar.start||event.time_seconds>bar.end)continue;
      if(event.time_seconds===bar.end&&bar!==bars[bars.length-1])continue;
      const index=Math.max(0,Math.min(totalUnits-1,Math.round((event.time_seconds-bar.start)/unitSeconds)));
      const slot=slots[index];
      if(slot.hits.some(h=>h.instrument===event.instrument))continue;
      slot.hits.push({eventId:event.id,instrument:event.instrument,velocity:event.velocity,time:event.time_seconds,articulation:event.articulation??null});
    }
    for(const slot of slots)slot.hits.sort((a,b)=>positionForInstrument(b.instrument).step-positionForInstrument(a.instrument).step);
    return{bar,sixteenthSeconds,unitSeconds,totalUnits,numerator,denominator,slots};
  });
}
export type VoiceSegment={kind:"note"|"rest";startUnit:number;durationUnits:number;duration:string;dots:number;tuplet:boolean;hits:StaffHit[]};
const SPELL:[number,string,number,boolean][]=[[48,"w",0,false],[36,"h",1,false],[24,"h",0,false],[18,"q",1,false],[12,"q",0,false],[9,"8",1,false],[6,"8",0,false],[4,"8",0,true],[3,"16",0,false],[2,"16",0,true],[1,"32",0,true]];
export function spellDuration(units:number){const f=SPELL.find(([u])=>u===units)??SPELL[SPELL.length-1];return{duration:f[1],dots:f[2],tuplet:f[3]}}
export function buildVoiceSegments(barNotes:StaffBarNotes,foot:boolean):VoiceSegment[]{
  const isFoot=(i:string)=>i==="kick"||i==="pedal_hihat";
  const positions=barNotes.slots.filter(s=>s.hits.some(h=>isFoot(h.instrument)===foot)).map(s=>s.index);
  const segs:VoiceSegment[]=[];let cursor=0;
  // Rest spelling follows real-chart rules: merge consecutive silence
  // into the largest rest that starts on its own grid position
  // (cursor % duration === 0), never cross the half-bar in 4/4 / 2/4 /
  // compound meters (a full-bar rest excepted), and only use a dotted
  // rest when it starts on a beat (or its undotted grid in compound
  // time). The old greedy "any rest up to an eighth anywhere" spelled
  // e.g. silence at unit 39 as eighth+16th instead of 16th+eighth,
  // and unit 21-36 as eighth+dotted-eighth instead of 16th+half.
  const halfBar=barNotes.totalUnits/2;
  const guardHalf=(barNotes.denominator===4&&barNotes.numerator%2===0)||(barNotes.denominator===8&&barNotes.numerator%3===0&&barNotes.numerator>3);
  const beat=beatGroupUnits(barNotes.numerator,barNotes.denominator);
  const pushRest=(to:number)=>{while(cursor<to){const rem=to-cursor;
    const onTripletGrid=cursor%3!==0;
    const cand=SPELL.filter(([u,,dots,t])=>{
      if(t||u>rem)return false;
      if(onTripletGrid)return u<=6;
      if(cursor%u!==0)return false;
      if(guardHalf&&u<barNotes.totalUnits&&cursor<halfBar&&cursor+u>halfBar)return false;
      if(dots>0&&cursor%beat!==0&&cursor%(u*2/3)!==0)return false;
      return true;
    }).sort((a,b)=>b[0]-a[0])[0]??[1,"32",0,true] as any;
    segs.push({kind:"rest",startUnit:cursor,durationUnits:cand[0],duration:cand[1],dots:cand[2],tuplet:false,hits:[]});cursor+=cand[0];}};
  for(let pi=0;pi<positions.length;pi++){
    const pos=positions[pi];pushRest(pos);
    const next=positions[pi+1]??barNotes.totalUnits;const inBeat=pos%12;const cap=(inBeat===4||inBeat===8)?4:12;const gap=Math.min(next-pos,cap);
    // A hit whose silence runs past the next beat is spelled to end
    // exactly on that beat (kick on the "a" of beat 3 = dotted eighth,
    // then a quarter rest) instead of a quarter note spilling over the
    // beat and leaving 16th+eighth rests behind it.
    const toBeat=beat-(pos%beat);
    const beatCand=next-pos>=toBeat?SPELL.find(([u,,,t])=>u===toBeat&&!t):undefined;
    const cand=beatCand??SPELL.find(([u])=>u<=gap)??SPELL[SPELL.length-1];
    const hits=barNotes.slots[pos].hits.filter(h=>isFoot(h.instrument)===foot);
    segs.push({kind:"note",startUnit:pos,durationUnits:cand[0],duration:cand[1],dots:cand[2],tuplet:cand[3],hits});
    cursor=pos+cand[0];
  }
  pushRest(barNotes.totalUnits);return segs;
}
/** Snapped time of a slot inside its bar. */
export function slotTimeSeconds(barNotes: StaffBarNotes, slotIndex: number): number {
  const clamped=Math.max(0,Math.min(barNotes.totalUnits-1,Math.round(slotIndex)));
  return barNotes.bar.start+clamped*barNotes.unitSeconds;
}

/** Snap an arbitrary time to the nearest 16th slot of its bar. */
export type SnapMode="16th"|"triplet"|"free";
export function snapToSlot(time:number,barNotes:StaffBarNotes,mode:SnapMode="16th"):number{
  if(mode==="free")return Math.max(barNotes.bar.start,Math.min(barNotes.bar.end,time));
  const step=mode==="triplet"?4:3;
  const raw=(time-barNotes.bar.start)/barNotes.unitSeconds;
  return slotTimeSeconds(barNotes,Math.round(raw/step)*step);
}

/** Index of the bar containing `time` (boundaries belong to the bar that
 * starts there; a time at/past the song end stays in the last bar). */
export function findBarIndexAtTime(bars: StaffBar[], time: number): number {
  if (bars.length === 0) return -1;
  let index = bars.length - 1;
  for (let i = 0; i < bars.length; i += 1) {
    if (time < bars[i].end) {
      index = i;
      break;
    }
  }
  return index;
}

/** Page (0-based) holding `barIndex` at `barsPerPage` bars per page. */
export function pageIndexForBar(barIndex: number, barsPerPage: number): number {
  if (barIndex < 0 || barsPerPage <= 0) return 0;
  return Math.floor(barIndex / barsPerPage);
}

/** How the follow-playback trail behaves (theDAW's TRAIL switch). */
export type TrailMode = "hold" | "flash";

export type TrailHit = { eventId: string; time: number };

export type TrailState = {
  /** Event ids the trail currently marks. */
  ids: string[];
  /** Playhead time the trail was last advanced to (-1 = never played). */
  time: number;
};

/** Window around the playhead that counts as "sounding now" in Flash. */
export const TRAIL_FLASH_WINDOW_SECONDS = 0.07;

/** Backward-jump threshold that counts as a seek (clears a Hold trail). */
export const TRAIL_SEEK_BACK_SECONDS = 0.1;

/**
 * Advance the follow-playback trail to `time` (pure: the component calls
 * this from its rAF loop and only re-renders when the ids change).
 *
 * - Hold: every hit the playhead passes stays inked. The window is
 *   (prev.time, time], so a hit is added exactly once.
 * - Flash: only hits sounding right now (|time - hit| <= 0.07s).
 * - A backward jump of more than 0.1s is a seek: the trail clears and
 *   re-accumulates from the seek point (theDAW rule), it does not refill
 *   with the notes before the seek point.
 */
export function updateTrail(
  prev: TrailState,
  hits: TrailHit[],
  time: number,
  mode: TrailMode,
): TrailState {
  if (time < prev.time - TRAIL_SEEK_BACK_SECONDS) {
    prev = { ids: [], time };
  }
  if (mode === "flash") {
    return {
      ids: hits
        .filter((hit) => Math.abs(hit.time - time) <= TRAIL_FLASH_WINDOW_SECONDS)
        .map((hit) => hit.eventId),
      time,
    };
  }
  const fresh = hits
    .filter((hit) => hit.time > prev.time && hit.time <= time)
    .map((hit) => hit.eventId);
  if (fresh.length === 0) return { ids: prev.ids, time };
  return { ids: [...prev.ids, ...fresh], time };
}

/** First bar of a system carries clef (+ time signature): give it
 * extra width so the first notehead never sits on the modifiers.
 * Remaining bars share what's left equally. */
export function systemBarWidths(totalWidth: number, cols: number, firstExtra = 64): number[] {
  const base = (totalWidth - firstExtra) / cols;
  return Array.from({ length: cols }, (_, i) => base + (i === 0 ? firstExtra : 0));
}
/** Rest glyph lane per voice, clear of that voice's noteheads:
 * feet rests sit above the kick (f/4), hands rests above the snare. */
export function restKeyForVoice(foot: boolean): string {
  return foot ? "a/4" : "d/5";
}
export type StaffBox = { x: number; y: number; w: number; h: number; label: string };
/** Pairs of boxes that intersect (touching edges don't count). */
export function findBoxOverlaps(boxes: StaffBox[]): [StaffBox, StaffBox][] {
  const out: [StaffBox, StaffBox][] = [];
  for (let i = 0; i < boxes.length; i++)
    for (let j = i + 1; j < boxes.length; j++) {
      const a = boxes[i], b = boxes[j];
      if (a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h) out.push([a, b]);
    }
  return out;
}
