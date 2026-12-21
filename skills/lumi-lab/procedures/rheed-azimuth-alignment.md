# Aligning the substrate azimuth to the RHEED beam

Turn the sample in-plane until the beam runs along a chosen crystal direction [uvw] of
the (hkl) surface. Done on the heating ramp, once the substrate is above 350 °C (the
lab's rule): the whole procedure fits inside a 30 °C/min ramp from 350 to 700 °C.
It also covers the gun: finding the beam, its deflection, and the filament.

**[hard] Do the gates A–I in order, each one in full.** Each ends with an **exit**
line: do not start the next gate until it holds, and write each exit's numbers into your
progress file (`procedures/run-checklist.md`). Every gate was skipped at least once on a
real run (HZO-YSZ-05, ITO-YSZ-01, ITO-YSZ-02), and each skip cost a wrong park or a
correction from the person. Do not reorder them from memory or from a past run.

**Aligned means all three, at the parked angle:**

1. **The steepest reachable equivalent.** θ and θ+180° compared (gate D), then every
   equivalent azimuth of the matched direction (end of gate E), and the steepest
   incidence kept.
2. **The simulator's periodicity.** The rods sit where `rheed_spots` puts them for
   [uvw] at the measured incidence: each first-order rod within ~10 px of its predicted
   offset from the specular, on both sides. This says *which* direction the beam is
   along.
3. **The simulator's on-axis symmetry.** Both first-order spots are lit, and the height
   difference of their lit spots (L−R, gate G) is near the simulator's on-axis value,
   reached from one side. This says the beam is *on* that direction, not beside it. For
   YSZ(111) ⟨1-10⟩ the simulator's on-axis value is 0: both spots at the same height.

A symmetric-looking pattern with the wrong spacing is another direction. The right
spacing alone holds over several degrees around the axis.

## Who does what

- Agent: `rheed_on` (the gun, pld driver), the beam deflection X/Y
  (`chamber.pld.set_rheed_deflection`), `rotate_sample_to` / `rotate_sample_by` (the
  stage's in-plane angle, the log's `Substrate` column), `rheed.camera.image`, integrator
  boxes, the simulator, the decision.
- Person, by hand: the beam screws, incidence angle, camera gain (and the gun itself
  under `--use-legacy-mi-mode`). **[hard]** Never ask for a gain change: align with the
  gain as you find it. Stage tilt is not motorised. Call them only
  as the last resort, when gate C's whole list is done and nothing shows.
- **[hard] The heating-laser spot follows any hand move of the sample stage.** After the
  person moves it (height, tilt, aligning by eye, the beam-path alignment), remind them to
  re-align the heating laser (LD) on the sample: before heating if possible, otherwise as
  soon as the move is done. It is easily forgotten.

## Before: the substrate and the ramp

The substrate is registered before heating (`register_substrate` / `current_substrate`),
so the `start` snapshot really is the start. Heating as in the growth procedure, with
`wait: false`. For an alignment on its own, the person names the temperature.

## Gate A. The simulator's prediction (no beam needed)

**[hard]** Call `rheed_spots` before you name any direction; never name one from a
table, a past run or memory. Leave `screen` out (the lab camera's geometry). The
arguments are nested, and a field in the wrong place is dropped without a warning:

```json
{"structure": {"name": "YSZ"},
 "surface": {"normal": [1, 1, 1], "azimuth": [1, -1, 0], "azimuth_offset_deg": 0},
 "beam": {"energy_kev": 25, "incidence_deg": 2.0}}
```

Check the answer is your surface: `normal` and `azimuth` at the top level give the
default (001) surface instead (rods at ±128 px on the lab screen). Run it for the
target [uvw] and each other in-plane high-symmetry direction you might land on
(YSZ(111): [1,-1,0] and [1,1,-2]). Use about 2° incidence now; **[hard]** redo it at
the measured incidence once gate D has measured it: which rods are in view, and where,
changes with the incidence.

Use the entries of `kind` `rod` (where the Ewald sphere crosses each rod, on the Laue
circle). The `streak_max` entries are something else: the bulk intensity maxima along a
streak, off the Laue circle. They come and go with the incidence (YSZ(111) ⟨1-10⟩ on
axis: one, on the left, at 2.0°; two, 30 px apart, at 2.1°; none at 2.45°), so they are
never an L−R. Note them separately: on a streaky pattern they can pull the lit spot.

Write down, per direction: the rod offsets from the specular (px) that are in view, the
y of the two first-order rods with `azimuth_offset_deg` 0 (their difference is the
on-axis L−R; for YSZ(111) ⟨1-10⟩ they are level at every incidence, so 0), and how often
the pattern repeats in angle (360° / the surface's rotational symmetry). Use offsets
and differences, never absolute heights: every y moves with the incidence (YSZ(111)
⟨1-10⟩ first-order rods: y 237 at 2.0°, 248 at 2.1°, 281 at 2.45°).

For orientation only (the simulator's answer is the one you use):

| surface | beam along | rods in view on axis (2.0–2.5°) | repeats every |
|---|---|---|---|
| YSZ(111) | ⟨1-10⟩ | ±105 px (±210 only off axis) | 60° |
| YSZ(111) | ⟨11-2⟩ | ±181 px from ~2.3°, near the shadow edge; none at 2.0–2.1° | 60° |
| SrTiO3(001) | ⟨100⟩ | ±84 px | 90° |
| SrTiO3(001) | ⟨110⟩ | ±119 px | 90° |

On ITO-YSZ-02 weak spots at ±181 px were taken for the target; ⟨1-10⟩ was 30° away. What
tells the directions apart is the first-order offset at the measured incidence (±105
against ±181), not whether a pattern shows at all.

**Exit:** a table of predicted offsets and on-axis L−R per direction, from `rheed_spots`.

## Gate B. Gun on, presence box, clips

1. `rheed_on` (SKILL.md §2; if it stops at the filament step, `reference/equipment.md`).
2. Draw a **presence box**: a large one below the shadow edge (e.g. x 100, y 140,
   520 × 300 px, `add_rheed_box`, label `presence`). Its mean in `rheed.integrator.cache`
   says "something is there" without pulling an image at every step.
   **[hard]** Read a box about 2 s after each deflection or rotation move: the first
   sample after it is often from before (a false 51 where the settled value was 152).
   **[hard]** Check the newest sample's `time` is after your move. If it is not, the
   integrator has stalled (it stops ~2 s after a box is drawn while nothing is
   streaming it, e.g. with the Deck closed; fixed by Lumi-Lab PR #50): say so, and judge
   from images instead (sum of the stretched-back counts in the same box, "Measuring
   spots"). A new box does not restart it.
   **[hard]** Check the HV (`chamber_state.rheed`: `hv_on`, `emission_ua`, `last_alert`)
   before every search or scan, about every 5 steps during it, and whenever a signal drops
   to its baseline. With the HV lost the band near the shadow edge still shows, so the
   image alone does not tell. Act on "HV lost", not on "link quiet".
3. **Start at the marker angle**, if the run has one (`procedures/rheed-beam-path-check.md`):
   there the beam runs clear of the clips and roughly along the substrate's cut
   direction. If nothing shows there, try its + 180°, then go on to 4.
4. **A quick look past the clips.** The sample is held by clips, and at some stage
   angles one sits in the beam path (on the lab holder ~0–45° and 180–225°; it depends
   on the mounting). If there is no diffraction (only the band near the top: shadow edge,
   holder), look at three more angles, 90° apart (`rotate_sample_by(90)`). Not a full
   turn yet: a beam deflected off the sample is dark at every angle, and gate C is the
   cheaper search.
   **Snapshot: RHEED `other`** at the first angle where diffraction shows, note = stage
   angle and what is visible.

**Exit:** diffraction visible at a recorded stage angle, or four dark angles recorded
(then gate C).

## Gate C. Deflection search

The beam lands on the sample only inside a narrow window in **both** X and Y (lost at
about ±15 mA in Y, less in X), so a search along one axis at a time finds nothing when
the other is off too. If diffraction already shows, step Y, then X, by 5 mA within
±20 mA of where you are (`set_rheed_deflection`) and keep the brightest. If nothing
shows: a **grid**, X −71 to −51 and Y 213 to 233 mA in 5 mA steps (25 settings, one
image each, ~2 s after each move), at two stage angles 90° apart from gate B (the marker
angle first, if there is one). Keep the setting with the most counts in the
presence box, then refine by 2–3 mA. Once a spot shows, maximise a small box on the
specular instead. ITO-YSZ-01 needed X −61 → −51 (the specular box ~150 → ~2400).

Still dark: work through this list yourself, in order. Each item is a reading or a move
you can make without anyone; go back to the grid after any that changes something.

1. **The beam is really on.** `chamber_state.rheed`: HV on and read back at its setpoint,
   the filament not at its standby current, `emission_ua` as it was at saturation, no HV
   loss in `last_alert` or as a LAB ALERT; focus and deflection read back as set.
2. **The image is live:** the newest image and box sample are from after your last move.
3. **The marked beam line is clear.** Take a `chamber.camera.image` and compare it with the
   beam-line markers (`rheed-beam-start`, `rheed-beam-end`): a clamp bar or screw lying
   across that line blocks the beam, and the gun is not at fault. Turn the stage until the
   line is clear (the marker angle or its + 180° is). `rheed_gun_x` reads 0 mm.
4. **The grid again with the line clear,** at the marker angle and its + 180° (if it was
   not run there already), then wider: 10 mA beyond the first grid on every side.
5. **Clear the clips without markers:** with the best grid setting, `rotate_sample_by`
   about 15° at a time through a full turn.

**[hard]** Asking for a change by hand (gun screws, gun Z, the sample's position) is the
last resort: only when every item above is done and the RHEED is still dark. It costs a
person's time at the chamber, so do not ask to save yourself a search, and do not ask
twice for what one message can settle. Snapshot `other` first, then send **one** message:
what each item gave (readings, angles, deflections), the camera image with the beam line,
and what you suggest: the gun screws back to the marks they made for a well-aligned beam,
and if it stays dark, the direct beam and then the height, as below. Wait for them.

**The direct beam, then the height** (with the person at the chamber):

1. Ask the person to lower the gun's Z by hand until the direct beam shows near the top
   of the frame, above the shadow band.
2. Draw a small box on that spot and maximise its mean over X and Y
   (`set_rheed_deflection`), in 5 mA steps, then 2–3 mA. Higher Y moves the spot up;
   lower Y moves it down into the band. X passes the beam only in a narrow window.
3. Ask the person to lift the gun's Z back up and to align the sample to the beam roughly
   by eye. At the right height the specular shows below the shadow edge. Remind them to
   re-align the heating laser on the sample. Then the exit below, and gate D.

A fine adjustment of the gun's Z for intensity is made once, after a beam-path alignment.
Do not ask for it on every run.

**Exit:** the deflection X/Y in use, and the specular box's mean.

## Gate D. θ against θ+180°

**[hard]** Before any scan, even when a pattern already shows. A sample not quite normal
to the rotation axis tilts the beam's incidence one way at θ and the other at θ+180°.

Estimate the incidence from how far the specular sits below the shadow edge (the top
of the bright band, as seen; in the lab geometry about 224 px ≈ 3°, roughly linear;
~166 px ≈ 2.2° was a good beam). Measure from the same line every time: the comparison
is what counts. `rotate_sample_by(180)`, measure again, and keep the steeper side for
every later gate. The incidence changes smoothly with the angle on a tilted piece, so in
gate E prefer, of the target's equivalent azimuths (one per period), the one with the
steepest incidence, and note its own θ+180°. One side shallow (the specular close under the
edge)? Turn to the other before tuning anything: no deflection makes up for it.
If θ+180° is dark, look at the chamber camera first: a clamp bar or screw may lie across
the marked beam line there (gate C, item 3).
If the specular shows over only part of the turn (Wobble, below), compare θ+180 for the
part that shows. The in-plane rods repeat with the surface's rotational symmetry, so
+180° is an equivalent azimuth for 2-, 4- and 6-fold surfaces (for 3-fold, e.g.
fcc(111), the ±1 rods swap sides; the simulator's prediction still holds).

ITO-YSZ-02 skipped this and parked at ~0.9° incidence with one side lit (156 against 4);
θ+180 gave ~2.4° and both sides lit (184/183).

**Exit:** the specular's px below the edge at θ and at θ+180°, and the side kept.

## Gate E. Coarse scan over a full period

**With a marker angle** (the holder screws on their markers,
`procedures/rheed-beam-path-check.md`): scan ±15° around it on the side kept, in 5° steps
as below; for a target other than the cut direction, around the marker angle plus the
in-plane angle between the two. Rods matching the target's offsets on both sides: that is
the coarse angle, go on to the steepest equivalent below. No match: the piece is mounted
or cut differently; say so and scan from scratch.

**[hard]** Without one, scan from scratch for a new mounting; do not start from a past
run's stage angle (it depends on how that piece was mounted, and on where 0° was set).
Cover at least 120° on the side kept
(two periods for YSZ(111): the clips may hide one), in 5° steps, one image per step
after the move (Pitfalls). At each angle measure the rods' x offsets from
the specular ("Measuring spots", below) and set them beside gate A's table: which
direction, if any, do they match? Redo `rheed_spots` at the measured incidence.

Keep scanning through blank angles (Wobble): scan the full range, do not stop at the
first blank or the first match. **[hard]** When the direction is hard to find, do not
stop to retune the beam or ask for anything (gain included): keep stepping 5° and look
for the target's rod periodicity. The spacing tells you the direction family (on
fcc(111), ⟨1-10⟩ and ⟨11-2⟩ differ by √3 in first-order offset), not whether you are on
axis. Half- or third-order rods between them are a surface or film effect: do not use
them to name the direction. ITO-YSZ-02 scanned 204–254° and found no ±105 rods;
⟨1-10⟩ was at 261.7°, just outside.

If no angle matches the target's offsets (rods at spacings no predicted direction has,
or extra rods between them), stop and show the person the measured and predicted
offsets: the substrate entry, the surface or the beam may not be what you think. Extra
rods at exactly ½ or ⅓ of the spacing can be a reconstruction (`reference/rheed.md`);
say so, and still ask.

**[hard] Then the steepest equivalent, before gate F.** Now that the direction is known,
list its equivalent azimuths: the matched angle + n × the period (60° for fcc(111)
⟨1-10⟩, 90° for a 4-fold surface), and each one's +180°. At each that a clip does not
block, measure the specular's px below the shadow edge (as in gate D), and go on with
the steepest. A dark one: compare the chamber camera with the marked beam line, and write
it down as blocked only if something lies across the line. Doing this after the fine scan costs a second fine scan.

**Exit:** the angle (±5°) where the measured offsets match the target's, both sides;
the px below the edge at each reachable equivalent, and the one kept.

## Gate F. Fine scan, from one side

**[hard] Backlash: approach the final angle from one direction only.** Back off ~2° below
the bracket, then step upward and never reverse. If you overshoot, back off ~2° again and
come up again. Bracket in 2°, then 0.5°, then 0.2° steps. The stage moves in about
0.1–0.2° steps: moves of 0.05° do nothing, and after a reversal the first upward steps
only take up slack (ITO-YSZ-02: 80.8, 81.0 and 81.2° gave identical frames). The same
nominal angle lands differently from different starts (81.1° from 80.0° gave L−R −86,
from 80.5° +37 to +57). So take a new image after every landing, and never use an L−R
carried over from an earlier pass at the same nominal angle.

**Exit:** a one-direction series of (angle from the log, L−R, both peaks).

## Gate G. Symmetry against the simulator

Judge by **rod positions**, not brightness (Asymmetry, below). Off-axis, the lit spot on
each first-order rod slides along its rod (y) as the angle changes, in opposite
directions on the two sides (near the axis, ~100–140 px per degree at 2–2.5°
incidence in the simulator; 40–80 px per degree further out on ITO-YSZ-01). Measure each side's lit-spot
**centroid** ("Measuring spots") and take **L−R** = left centroid y − right centroid y.
Through the azimuth, L−R passes the simulator's on-axis value (gate A; 0 for YSZ(111)
⟨1-10⟩). Read that value with `azimuth_offset_deg` 0: a simulation just off the axis
already splits the spots (YSZ(111) ⟨1-10⟩ at 2.1°: 0.2° off gives y 233 and 260, L−R
≈ +27; 0.4° off ≈ +55; the sign flips with the side). ITO-YSZ-02 took −30 as the
on-axis value from the `streak_max` entries, not the rods.

**With saturated spots** (the gain stays as it is: never ask for a change), judge by
positions only, and require at least two of these to agree: (a) L−R from the lit-spot
centroids (rows above 50% of each column's own peak; stable when saturated); (b) the
Kikuchi lines crossing as an X centred on the specular column; (c) optionally, a mirror
score: the correlation of the background-subtracted frame with its mirror about the
specular column, ±30 px around the specular masked out, which peaks on axis. Brightness
is then only a presence test: each first-order side clearly above the background.

Park at the angle of your one-direction series whose L−R is nearest the simulator's
on-axis value, with **both** first-order spots lit. One spot dim, even at the right
L−R, means slightly off axis or too shallow a beam (back to gate D), unless the simulator
itself makes that side much weaker: compare the two rods' `intensity` in `rheed_spots`. On
some surfaces and directions one side is ten or more times weaker on axis; then go by the
positions, and say so. If the two disagree
on the real chamber (both spots lit only at an L−R well away from the simulator's, e.g.
a tilted sample, or lit spots sitting at the `streak_max` heights rather than the rod
crossings), do not choose yourself: show the person both angles with their L−R and
peaks, and the simulator's rod and `streak_max` heights.

**Exit:** the parked angle, its L−R, the simulator's on-axis L−R, both peaks.

## Gate H. Final check and park

On a fresh image at the parked angle, check all three criteria at the top of this page:
the side kept (gate D, end of gate E), the offsets against `rheed_spots` (each within ~10 px), L−R
against the simulator's on-axis value with both spots lit. Look at
`simulate_rheed_jpeg` for [uvw] beside the camera image: the same rods at the same
spacing, the specular on the mirror line. Do not compare brightness. Check where the
first-order lit spots sit against the specular: on axis the simulator puts them level
with each other and above the specular, by an amount that depends on the incidence.
Refraction pulls real spots a little lower, so expect them about level with the
specular. Right spacing with the lit spots well below the specular means off axis,
possibly by degrees. If a criterion
fails, do not park there: back to gate F (or D), or stop and ask.

**Snapshot: RHEED `other`**, note = stage angle (from the log), the direction, the
incidence (px below the edge) and the side kept, measured vs predicted rod offsets, L−R
and the simulator's on-axis L−R, both peaks, the deflection, anything odd. Read
temperature and pressure back.

**You judge the park.** All three criteria hold: accept it, tell the person what you
accepted and why (the numbers above, with the image), and go on without waiting. They can
still nudge it (±0.25°, from the same side). Ask, and wait, only when the criteria disagree
or one cannot be measured. For a new substrate, ask in the same message whether to
`chamber.pld.zero_sample` here (SKILL.md §3 "Sample zero"; where 0° goes is the person's
call); gate I need not wait for the answer.

**Exit:** the snapshot id, your judgement on each criterion, and zero_sample done, declined
or asked.

## Gate I. Re-tune X/Y, then the filament

Gate C set the deflection before the azimuth was right, so do it once more at the parked
angle. The order for intensity is always X/Y, then the azimuth, then the filament, last.

1. **The gun is up:** in `chamber_state.rheed`, `hv_on` is true, `hv_readback_kv` is at
   its set point, and `emission_ua` is what it was after `rheed_on`.
2. **X/Y:** a small box on the specular. Step Y, then X, 4–5 mA either side of the present
   setting, one read ~2 s after each move, and keep the brightest; then refine by 2 mA. If
   the specular box stays at its maximum, go by the presence box's mean.
3. **Filament, only now:** `chamber.pld.set_rheed_filament`, 50 mA at a time, within the
   rheed limits. The substrate's specular always saturates somewhat: lower the filament
   only if the pattern is overly saturated (the first-order rods washed out too), raise it
   if it is too dim to judge. Never the camera gain.
4. **After every later pressure change**, look again and redo 2–3 if needed: the
   intensity falls as the pressure rises.

**Gun X check, before the first deposition.** The film must grow where the beam looks, and
clear of the clips' shadow. Step gun X (`set_rheed_gun_x`) from −2 to +2 mm in 0.25 mm
steps, one image each, and return to 0 mm (read it back). It is a check, not a search for a
better place, and needs no one's word.
- 0 mm on the bright plateau, with the same pattern as the rest of it: good.
- The whole pattern dimming along X, down to black: the beam is coming up to a clip. The
  area it shadows gets little or no film.
- 0 mm on that slope, or dark, or with another pattern than the plateau: tell the person;
  the beam path needs checking (`procedures/rheed-beam-path-check.md`). **[hard]** Do not
  grow at another gun X to get around it: the markers and the mask centre hold at 0 mm.

Then `rheed_standby` if the first fire is more than ~5 min away.

**Exit:** the final X/Y, filament and emission, the specular box's mean, and the gun X
check's result, in the progress file.

## Pitfalls

- **[hard] One move, then one image or box read, one call after the other.** This goes for
  deflection and filament moves as for rotations. `rotate_sample_to` blocks until the
  move ends, but calls in one parallel batch run at the same time: an image can be taken
  mid-move, and a box read before the move it was meant to follow, even with a wait in
  the batch. Never put two moves in one parallel batch either. A read of several box
  samples just after a move mixes frames from before and after it: use only the samples
  whose `time` is after the move, or read again.
- **A specular that drifts by itself** at a fixed angle and deflection, on an insulating
  substrate, is charging: `reference/rheed.md` "Charging".
- **If the person took control** during the alignment (the GUI): once you have it again,
  read the angle, deflection, focus and filament back before going on; they may have
  changed.
- **Read the log's `Substrate` after every move** and use that angle in notes and
  snapshots. Larger moves sometimes land 1° past the request (15 → 16); small moves land
  right. Give `rotate_sample_to` angles in 0–360: a request for −0.5° landed at 0.4°.
- **Wobble.** On an irregular piece the specular may only show over part of the turn,
  and its height changes with the angle, while the log confirms the stage moved. That is
  the surface not normal to the rotation axis (or the beam walking off the piece), not an
  azimuth effect. Report it; the mounting is the person's call. Check θ+180 (gate D) for
  the part of the turn that does not show.
- **Brightness asymmetry is physics when the beam is not in a mirror plane of the
  surface.** Then the ±1 rods can differ in brightness (YSZ(111) along ⟨1-10⟩, from the
  ABC stacking). Do not chase equal brightness by rotating: it trades away position
  symmetry. But both first-order spots should still be lit on axis; one near zero means
  off axis or a too-shallow beam (ITO-YSZ-02: 156 against 4 at ~0.9°, 184/183 at ~2.4°).
- **The specular can saturate** (4091 on 12 bit), and so can the first-order rods. Fine
  for the centroids; the peak's y (argmax) jumps about on saturated rods, so do not use
  it. Do not ask for a gain change: where spots are saturated, go by positions (rod
  offsets and spacing against `rheed_spots`), not brightness. On an azimuth that is hard
  to read, step the stage in 5° and judge by the rod periodicity.
- Kikuchi-like arcs appear near the axis; they are not rods. Use the predicted x offsets
  to pick the rods out.

## Measuring spots from the frames

`rheed.camera.image` saves each frame as an 8-bit PNG (path in the tool output),
**stretched per frame**: black and white are that frame's own minimum and maximum, given
in the tool's text ("pixel values 7..4095"). **[hard]** Stretch it back to counts before
comparing frames (brightness, deflection, peaks): counts = low + png / 255 × (high −
low). Without it, every frame's brightest pixel reads 255. A short script is enough
(numpy, scipy, PIL; run it with the Lumi-Lab `.venv` python):

1. Signal = the frame blurred lightly (σ ≈ 2 px) minus heavily (σ ≈ 40 px, the
   background).
2. **Rod positions (periodicity, gates E and H).** Sum the signal down each column
   below the shadow edge; the rods are the peaks of that profile. Take the peak nearest
   each predicted x (±25 px) and its offset from the specular's x. Find the specular
   within ±40 px of `rheed_spots`'s `specular_px` x, not as the frame's brightest spot
   (the first-order rods can be brighter); the sample height moves the whole pattern, so
   `specular_px` is only a guide. Use offsets, not absolute x.
3. **Symmetry (gate G).** For each first-order rod column (specular x ± the first-order
   offset, ±8 px wide), take each row's maximum, from below the shadow edge to the
   bottom. The centroid y of the rows above 50% of that column's peak is the lit spot's
   position: stable to a few px across repeated frames, even when the rods saturate.
   L−R = left centroid − right centroid; also note each side's peak. **L−R means
   nothing unless both spots are lit**: each side's peak at least ~20% of the brighter
   side's and well above the background. Otherwise write "one side unlit", not a
   number (the centroid of noise is a number too).

```python
import numpy as np; from PIL import Image; from scipy.ndimage import gaussian_filter
a = np.array(Image.open(path)).astype(float); a = a.mean(2) if a.ndim == 3 else a
a = low + a / 255 * (high - low)          # "pixel values low..high" from the tool's text
sig = gaussian_filter(a, 2) - gaussian_filter(a, 40)
def rod_offset(pred, spec_x, top=150, win=25):          # periodicity
    prof = sig[top:].clip(0).sum(0); x0 = spec_x + pred
    return int(np.argmax(prof[x0 - win:x0 + win])) + x0 - win - spec_x
def centroid(x, top=150):                                # symmetry
    m = sig[top:, x - 8:x + 8].max(1); w = np.clip(m - 0.5 * m.max(), 0, None)
    return (w * np.arange(top, top + len(m))).sum() / w.sum(), m.max()
print("offsets", [rod_offset(o, spec_x) for o in (-105, 105)])  # YSZ(111) <1-10>, on axis
(yl, pl), (yr, pr) = centroid(spec_x - 105), centroid(spec_x + 105)
print(f"L-R {yl - yr:+.1f}  peaks {pl:.0f}/{pr:.0f}")
```

`top` is a row below the shadow edge; ±105 are gate A's predicted offsets (add any other
rods it puts in view, e.g. ±210 off axis), and
`spec_x` is the measured specular column; `low`, `high` from the tool's text. Compare L−R with the simulator's on-axis
value, not with 0.

## Past runs (records, not starting points)

The angle that comes out is specific to how that piece was mounted: never start a new
mounting's scan from these. (The holder-screw markers are the starting point that does
carry over, gate E.)

| run | direction | kept side | parked | L−R (peaks) | deflection |
| --- | --- | --- | --- | --- | --- |
| ITO-YSZ-01 (2026-12-09) | YSZ(111) ⟨1-10⟩ | 240° side (~2.5°; 60° side ~0.65°) | 234.4° | +1.7 (114/117) | X −54, Y 218 |
| ITO-YSZ-02 (2026-12-10) | YSZ(111) ⟨1-10⟩ | 81° side (~2.4°; 261.8° ~0.9°) | 81.48° | −31 (184/183), against −30 from the `streak_max` entries (which the simulator does not give at 2.4°); on the rod crossings (0), ~0.2° off | X −54, Y 218 |
