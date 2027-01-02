/**
 * Unit tests for the DrumEvent <-> staff mapping (drumStaffUtils.ts).
 * Run with: npm run test:roll
 * (esbuild bundles the test files to /tmp and node --test runs them;
 * no test runner dependency is added to the repo.)
 */
import assert from "node:assert/strict";
import test from "node:test";

import {
  buildStaffBars,
  buildVoiceSegments,
  findBoxOverlaps,
  restKeyForVoice,
  systemBarWidths,
  totalUnitsForMeter,
  instrumentAtStep,
  isCymbal,
  positionForInstrument,
  slotTimeSeconds,
  snapToSlot,
  type StaffBar,
} from "./drumStaffUtils";

const BARS: StaffBar[] = [
  { number: 1, start: 0, end: 2 },
  { number: 2, start: 2, end: 4 },
  { number: 3, start: 4, end: 6 },
];

test("kick / snare / hats sit on distinct staff steps with the right heads", () => {
  assert.equal(positionForInstrument("kick").key, "f/4");
  assert.equal(positionForInstrument("kick").step, 1);
  assert.equal(positionForInstrument("kick").noteType, undefined);
  assert.equal(positionForInstrument("snare").key, "c/5");
  assert.equal(positionForInstrument("snare").step, 5);
  assert.equal(positionForInstrument("closed_hihat").key, "g/5");
  assert.equal(positionForInstrument("closed_hihat").noteType, "x");
  assert.equal(positionForInstrument("open_hihat").key, "g/5");
  assert.equal(positionForInstrument("open_hihat").noteType, "x");
  assert.equal(positionForInstrument("crash").key, "a/5");
  assert.equal(positionForInstrument("crash").noteType, "x");
  assert.equal(positionForInstrument("ride").noteType, "x");
  assert.equal(positionForInstrument("pedal_hihat").key, "d/4");
  assert.equal(positionForInstrument("pedal_hihat").step, -1);
  assert.equal(isCymbal("kick"), false);
  assert.equal(isCymbal("crash"), true);
  assert.equal(positionForInstrument("unknown").instrument, "other");
});

test("drag target snaps to the nearest lane by step", () => {
  assert.equal(instrumentAtStep(1), "kick");
  assert.equal(instrumentAtStep(5), "snare");
  assert.equal(instrumentAtStep(9), "closed_hihat");
  assert.equal(instrumentAtStep(10), "crash");
  assert.equal(instrumentAtStep(11), "crash");
  assert.equal(instrumentAtStep(-1), "pedal_hihat");
  assert.equal(instrumentAtStep(0), "kick");
  assert.equal(instrumentAtStep(3), "low_tom");
});

test("events land in the right bar and unit slot, 48 units per 4/4 bar", () => {
  const laid = buildStaffBars(
    [
      { id: "a", time_seconds: 0.0, instrument: "kick", velocity: 100 },
      { id: "b", time_seconds: 0.13, instrument: "snare", velocity: 90 },
      { id: "c", time_seconds: 1.0, instrument: "closed_hihat", velocity: 80 },
    ],
    BARS,
  );
  assert.equal(laid.length, 3);
  for (const barNotes of laid) assert.equal(barNotes.slots.length, 48);
  // Bar 1 is 2s long: a 16th is 0.125s. 0.13s snaps to slot 1.
  assert.equal(laid[0].slots[0].hits[0].eventId, "a");
  assert.equal(laid[0].slots[3].hits[0].eventId, "b");
  assert.equal(laid[0].slots[24].hits[0].eventId, "c");
  assert.equal(laid[0].slots[6].hits.length, 0);
  assert.equal(laid[1].slots.flatMap((slot) => slot.hits).length, 0);
  assert.equal(slotTimeSeconds(laid[0], 24), 1.0);
  assert.equal(snapToSlot(1.06, laid[0]), 1.0);
});

test("a bar-boundary hit belongs to the bar that starts there", () => {
  const laid = buildStaffBars(
    [
      { id: "edge", time_seconds: 2.0, instrument: "kick", velocity: 100 },
      { id: "before", time_seconds: 1.99, instrument: "snare", velocity: 100 },
      { id: "end", time_seconds: 6.0, instrument: "crash", velocity: 100 },
    ],
    BARS,
  );
  assert.equal(laid[0].slots.flatMap((slot) => slot.hits).length, 1);
  assert.equal(laid[0].slots[47].hits[0].eventId, "before");
  assert.equal(laid[1].slots[0].hits[0].eventId, "edge");
  assert.equal(laid[2].slots[47].hits[0].eventId, "end");
});

test("same-slot hits of different drums form one chord, same drum collapses", () => {
  const laid = buildStaffBars(
    [
      { id: "k", time_seconds: 0.5, instrument: "kick", velocity: 100 },
      { id: "h", time_seconds: 0.51, instrument: "closed_hihat", velocity: 70 },
      { id: "k2", time_seconds: 0.52, instrument: "kick", velocity: 60 },
      { id: "s", time_seconds: 0.52, instrument: "snare", velocity: 90 },
    ],
    BARS,
  );
  const slot = laid[0].slots[12];
  assert.deepEqual(
    slot.hits.map((hit) => hit.eventId),
    ["h", "s", "k"],
  );
  assert.equal(slot.hits.length, 3);
});

test("cross-bar: a groove keeps its bar numbers and slot times", () => {
  const laid = buildStaffBars(
    [
      { id: "b1", time_seconds: 0.25, instrument: "kick", velocity: 100 },
      { id: "b2", time_seconds: 2.25, instrument: "kick", velocity: 100 },
      { id: "b3", time_seconds: 4.25, instrument: "kick", velocity: 100 },
    ],
    BARS,
  );
  assert.equal(laid[0].bar.number, 1);
  assert.equal(laid[0].slots[6].hits[0].eventId, "b1");
  assert.equal(laid[1].bar.number, 2);
  assert.equal(laid[1].slots[6].hits[0].eventId, "b2");
  assert.equal(laid[2].bar.number, 3);
  assert.equal(laid[2].slots[6].hits[0].eventId, "b3");
  assert.equal(slotTimeSeconds(laid[2], 6), 4.25);
});

test("real meters: 3/4 and 6/8 bars get 36 units, 7/8 gets 42", () => {
  assert.equal(totalUnitsForMeter(3,4),36); assert.equal(totalUnitsForMeter(6,8),36); assert.equal(totalUnitsForMeter(7,8),42);
  const laid=buildStaffBars([{id:"a",time_seconds:0,instrument:"kick",velocity:90}], [{number:1,start:0,end:1.5,numerator:3,denominator:4},{number:2,start:1.5,end:3,numerator:6,denominator:8}]);
  assert.equal(laid[0].totalUnits,36); assert.equal(laid[1].numerator,6);
});
test("triplet eighths land on 4-unit positions and spell as tuplets", () => {
  const laid=buildStaffBars([0,1/6,1/3].map((t,i)=>({id:String(i),time_seconds:t,instrument:"snare",velocity:90})),[{number:1,start:0,end:2}]);
  const segs=buildVoiceSegments(laid[0],false).filter(s=>s.kind==="note");
  assert.deepEqual(segs.map(s=>s.startUnit),[0,4,8]);
  assert.ok(segs.every(s=>s.tuplet&&s.duration==="8"));
});
test("duration spelling: gap to next hit, rests fill the bar", () => {
  const laid=buildStaffBars([{id:"a",time_seconds:0,instrument:"snare",velocity:90},{id:"b",time_seconds:1,instrument:"snare",velocity:90}],BARS);
  const segs=buildVoiceSegments(laid[0],false);
  assert.equal(segs[0].duration,"q");
  assert.equal(segs.reduce((n,s)=>n+s.durationUnits,0),48);
});
test("rest spelling merges by beat and never crosses the half-bar", () => {
  const restsFor = (kickUnit: number) => {
    const laid = buildStaffBars(
      [{ id: "a", time_seconds: kickUnit / 24, instrument: "kick", velocity: 90 }],
      [{ number: 1, start: 0, end: 2 }],
    );
    return buildVoiceSegments(laid[0], true)
      .filter((s) => s.kind === "rest")
      .map((s) => `${s.startUnit}:${s.duration}${".".repeat(s.dots)}`);
  };
  // A kick on the "a" of beat 3 is a dotted eighth ending on beat 4,
  // leaving one quarter rest — not a quarter spilling over the beat
  // with 16th+eighth rests behind it. Same at unit 9 (16th note,
  // then quarter+half rests).
  assert.deepEqual(restsFor(27), ["0:h", "24:16", "36:q"]);
  assert.deepEqual(restsFor(9), ["0:8.", "12:q", "24:h"]);
  // No dotted-half rest across the middle of 4/4: half+quarter+16th.
  assert.deepEqual(restsFor(39), ["0:h", "24:q", "36:16"]);
});
test("articulation rides through layout", () => {
  const laid=buildStaffBars([{id:"a",time_seconds:0,instrument:"snare",velocity:90,articulation:"ghost"}],BARS);
  assert.equal(laid[0].slots[0].hits[0].articulation,"ghost");
});

test("overlap guards: first bar wider, rests clear of kick, box check", () => {
  const w = systemBarWidths(1200, 4);
  assert.equal(Math.round(w.reduce((a,b)=>a+b,0)), 1200);
  assert.ok(w[0] > w[1] + 50);
  assert.notEqual(restKeyForVoice(true), positionForInstrument("kick").key);
  const boxes=[{x:0,y:0,w:10,h:10,label:"a"},{x:20,y:0,w:10,h:10,label:"b"},{x:5,y:5,w:10,h:10,label:"c"}];
  assert.deepEqual(findBoxOverlaps(boxes).map(([a,b])=>a.label+b.label), ["ac"]);
});
