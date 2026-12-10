# Aligning the substrate azimuth to the RHEED beam

Turn the sample in-plane until the beam runs along a chosen crystal direction [uvw] of
the (hkl) surface and the pattern is symmetric. Done on the heating ramp, once the substrate is above 350 °C
(the lab's rule): the gun, deflection, azimuth and fine alignment fit inside a
30 °C/min ramp from 350 to 700 °C (about 6 min for the azimuth on ITO-YSZ-01). Works for any surface: the simulator gives the rod spacing
to expect for each in-plane direction.

## Who does what

- Agent: `rheed_on` (the gun, pld driver), the beam deflection X/Y
  (`chamber.pld.set_rheed_deflection`), `rotate_sample_to` / `rotate_sample_by` (the
  stage's in-plane angle, the log's `Substrate` column), `rheed.camera.image`, integrator
  boxes, the simulator, the decision.
- Person, by hand: the beam screws, incidence angle, camera gain (and the gun itself
  under `--use-legacy-mi-mode`). Stage tilt is not motorised. Call them only when
  nothing shows after the deflection search and a clip-clearing rotation.

## Steps

1. Substrate registered (`register_substrate` / `current_substrate`) **before** heating,
   so the `start` snapshot really is the start.
2. Ask the person: heat in gas or vacuum (SKILL.md §1). `initiate_heating_laser`, then
   `to_temperature` to the growth temperature (or, for an alignment on its own, 420 °C
   unless the person says otherwise; on the current pyrometer setting,
   `reference/temperature.md`) with `wait: false`. Start step 3 once the temperature
   is above 350 °C; do not wait for the setpoint.
3. `rheed_on` (SKILL.md §2; under legacy MI mode ask the person; if it stops at the
   filament step, `reference/equipment.md`).
   **Draw a presence box**: a large one below the shadow edge (e.g. x 100, y 140,
   520 × 300 px, `add_rheed_box`, label `presence`). Its mean in
   `rheed.integrator.cache` says "something is there" without pulling an image at every
   step. **[hard]** Read a box about 2 s after each deflection or rotation move: the
   first sample after it is often from before (a false 51 where the settled value was
   152).
   **First, clear the clips.** The sample is held by clips, and at some stage angles one
   sits in the beam path; on the lab holder they blocked ~0–45° and 180–225° (it depends
   on the mounting). If the presence box and `rheed.camera.image` show no diffraction
   (only the band near the top: shadow edge, holder), rotate the stage
   (`rotate_sample_by`, about 15° steps) until diffraction appears. **Snapshot: RHEED
   `other`** at the first angle where it shows, note = stage angle and what is visible.
   **Then the deflection search.** From the lab values (X −61, Y 223 mA) step Y, then X,
   by 5–10 mA within ±20 mA (`set_rheed_deflection`), and keep the setting with the
   highest presence mean. Once a spot shows, draw a small box on the specular and
   maximise that instead. The Y window is narrow (lost at ±15 mA); X matters too
   (ITO-YSZ-01: X −61 → −51 took the specular box from ~150 to ~2400; best X −54,
   Y 218). Try the deflection at a few angles if the first shows nothing.
   If nothing shows after a full 360° turn and the deflection search, it is not a clip:
   record that (snapshot `other`, the angles and deflections tried) and ask the person to
   set the RHEED gun screws back to the marks they made for a well-aligned beam; wait.
   **[hard] Then compare θ and θ+180° before any scan.** Estimate the incidence from how
   far the specular sits below the shadow edge (in the lab geometry, 3° puts it about
   224 px below, roughly linear in the angle; about 166 px ≈ 2.2° was a good beam). A
   sample not quite normal to the rotation axis tilts the other way at +180°.
   `rotate_sample_by(180)`, compare the specular's distance from the shadow edge at both
   angles, and do the scan from the steeper one (ITO-YSZ-01: ~48 px ≈ 0.65° at 60°,
   ~185 px ≈ 2.5° at 240°; 240° was kept). The in-plane rods repeat with the
   surface's rotational symmetry, so +180° is an equivalent azimuth whenever the surface
   has 2-, 4- or 6-fold symmetry (for 3-fold, e.g. fcc(111), the ±1 rods swap sides).
4. Predict the pattern with the simulator: `rheed_spots` (leave `screen` out) with the
   substrate's structure, `normal` = [hkl], and `azimuth` = each in-plane high-symmetry
   direction [uvw] (perpendicular to [hkl]) you might be looking along. Note each one's
   first- and second-order rod offsets from the specular, in px, and how often it
   repeats in angle (360° / the surface's rotational symmetry). The observed rod spacing
   then tells which direction you are on. Examples on the lab camera at 25 keV:

   | surface | beam along | first-order rods | second-order rods | repeats every |
   |---|---|---|---|---|
   | YSZ(111) | ⟨1-10⟩ | ±105 px | ±210 px | 60° |
   | YSZ(111) | ⟨11-2⟩ | ±181 px | — | 60° |
   | SrTiO3(001) | ⟨100⟩ | ±84 px | — | 90° |
   | SrTiO3(001) | ⟨110⟩ | ±119 px | — | 90° |

5. Coarse scan: `rotate_sample_to` in 10° steps over at least one full repeat period
   (and at least 120°), one image per step. Record per angle: specular present and how
   bright, side spots and their x offset from the specular. **[thumb]** Keep scanning
   through blank angles (see Wobble): scan the full range, do not stop at the first
   blank.
6. Fine scan around the angle whose rod spacing matches the target direction: bracket
   it in 4°, then 2°, then 0.5–0.2° steps. Approach the final angle from the same side
   every time (backlash). The stage moves in about 0.1–0.2° steps; moves of 0.05° do
   nothing, and a 0.2° step sometimes leaves the pattern where it was although the log's
   angle changed (take one more step).
7. Judge symmetry by **rod positions**, not brightness (see Asymmetry). Off-axis, the lit
   spot on each first-order rod slides along the rod (y) as the angle changes, in
   opposite directions on the two sides (about 40–80 px per degree). Measure each side's
   lit-spot **centroid** (below) and take **L−R** = left centroid y − right centroid y:
   it changes sign at the azimuth. Park where it is nearest 0. ITO-YSZ-01 (YSZ(111)
   ⟨1-10⟩, ±105 px rods): 230° +204, 234° +57, 233.8–234.2° +44, 234.4° +1.7 (peaks
   114/117), 234.5° −80, 236° −119, 240° −286; parked at 234.4°. On axis the lit
   first-order spot sits about level with the specular (refraction pulls real spots
   10–30 px below the simulator's).
8. Park there. **Snapshot: RHEED `other`**, note = stage angle (from the log), the
   direction, the L−R values and peaks, the deflection, anything odd. Read temperature and pressure back. Show the
   person and let them accept, nudge (±0.25°) or re-tune the beam.

## Pitfalls

- **[hard] Rotate, then image, one call after the other.** `rotate_sample_to` blocks
  until the move ends, but an image fetched in the same parallel batch can be taken
  mid-move.
- **Read the log's `Substrate` after every move** and use that angle in notes and
  snapshots. Larger moves sometimes land 1° past the request (15 → 16); small moves land
  right. Give `rotate_sample_to` angles in 0–360: a request for −0.5° landed at 0.4°.
- **Wobble.** On an irregular piece the specular may only show over part of the turn,
  while the log confirms the stage moved. That is the surface not normal to the rotation
  axis (or the beam walking off the piece), not an azimuth effect. Report it; the
  mounting is the person's call. The equivalent azimuth one period away may then not be
  checkable.
- **Asymmetry is physics when the beam is not in a mirror plane of the surface.** Then
  the ±1 rods can differ several-fold in brightness (YSZ(111) along ⟨1-10⟩: about 4×,
  from the ABC stacking). Do not chase equal brightness by rotating: it trades away
  position symmetry. Check with the simulator whether the direction you want is
  symmetric in brightness by crystal symmetry. A too-shallow incidence also makes the
  sides unequal: on HZO-YSZ-05 the +180° turn (≈1.5° → 2.0°) made both rods bright.
- **The specular can saturate** (4091 on 12 bit), and so can the first-order rods. Fine
  for the centroids; the peak's y (argmax) jumps about on saturated rods, so do not use
  it. Ask the person to lower the gain if brightness comparisons matter.
- Kikuchi-like arcs appear near the axis; they are not rods. Use the predicted x offsets
  to pick the rods out.

## Measuring spots from the frames

`rheed.camera.image` saves each frame as a PNG (path in the tool output). A short script
is enough (numpy, scipy, PIL; run it with the Lumi-Lab `.venv` python):

1. Signal = the frame blurred lightly (σ ≈ 2 px) minus heavily (σ ≈ 40 px, the
   background).
2. For each first-order rod column (specular x ± the first-order offset, ±8 px wide),
   take each row's maximum, from below the shadow edge to the bottom.
3. The centroid y of the rows above 50% of that column's peak: the lit spot's position.
   Stable to a few px across repeated frames, even when the rods saturate.
4. L−R = left centroid − right centroid; also note each side's peak.

```python
import numpy as np; from PIL import Image; from scipy.ndimage import gaussian_filter
a = np.array(Image.open(path)).astype(float); a = a.mean(2) if a.ndim == 3 else a
sig = gaussian_filter(a, 2) - gaussian_filter(a, 40)
def centroid(x, top=150):
    m = sig[top:, x - 8:x + 8].max(1); w = np.clip(m - 0.5 * m.max(), 0, None)
    return (w * np.arange(top, top + len(m))).sum() / w.sum(), m.max()
(yl, pl), (yr, pr) = centroid(spec_x - 105), centroid(spec_x + 105)   # YSZ(111) <1-10>
print(f"L-R {yl - yr:+.1f}  peaks {pl:.0f}/{pr:.0f}")
```

`top` is a row below the shadow edge, and 105 the first-order offset from step 4.

The stage angle that comes out is specific to how that piece was mounted: redo the scan
for every new mounting.
