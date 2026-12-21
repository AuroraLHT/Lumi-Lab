# RHEED beam path and the azimuth markers

The four holder screws are marked on the chamber camera **as they sit when a substrate's
cut direction runs along the RHEED beam**. In a later run, turn the stage until the screws
are back on their markers and a substrate mounted the usual way is roughly aligned
already: the RHEED alignment starts there instead of searching the whole turn. Markers
rather than a stage angle, because the angle is re-zeroed for each substrate and the
picture is not.

They are made once, after the RHEED gun or the sample-holder stage has been touched, with
a substrate that glows under the beam ("Making the reference", below).

Agent: the gun, deflection, stage angle, camera frames, the streak fit, the starting
angle. Person, by hand: gun Z, the holder stage, the chamber light, and **the markers**
(drawn and tagged in the Deck; you can read them, not change them).

## The markers

Look them up by role, never by marker id: `chamber.fiducial.list_roles` gives role →
marker id, `chamber.fiducial.list_markers` the positions, in camera pixels (origin top
left, y down) of a `frame_width` × `frame_height` frame.

| role | marks |
| --- | --- |
| `holder-screw-1` … `holder-screw-4` | the four holder screws with the cut direction along the beam, clockwise from the top of the image |
| `rheed-beam-start`, `rheed-beam-end` | the beam line across the holder |
| `mask-center` | the sample's centre; `auto_align_center_mask` reads it |

They hold only for the gun's physical X at 0 mm (`chamber_state.motion.rheed_gun_x`).

## At the start of a run: the starting angle

1. Read the roles. **[hard]** If any is missing, or points at a marker that is not in
   `list_markers`, remind the person to create and tag it in the Deck. With no screw
   markers there is no starting angle: the alignment scans from scratch (gate E). If the
   reference was never made, say so; whether to make it first is their call.
2. `rheed_gun_x` reads 0 mm. If not, tell the person; **[hard]** never move it
   (`set_rheed_gun_x`) without asking, except for the check in gate I of the alignment,
   which ends back at 0 mm.
3. Chamber light on, carousel at Clear or Monitor, `chamber.camera.image`. Its size must be
   the markers' `frame_width` × `frame_height`; scale the positions if not. Find the four
   screws and compare the direction of the line between two of them with the same line
   between their markers: the difference is how far to turn.
4. **Turn** by that much (`rotate_sample_by`) and take a new image. If the screws went the
   wrong way, the stage turns against the image: turn back through twice as much. Correct
   until the screws sit on their markers as well as you can see (a few degrees is enough).
   The four screws look the same after 180°, so either landing will do.
5. **Write down the angle** (the log's `Substrate`) and that angle + 180° as the starting
   angles for `procedures/rheed-azimuth-alignment.md`: gate B looks there first, gate D
   compares the two, and gate E scans around the one kept.
6. If the screws match in direction but all sit off by the same shift, no rotation will
   fix it: the holder stage itself has moved, and the beam line is no longer where the
   markers say. Tell the person by how many pixels and wait for their answer.

**[hard]** It is a starting angle, not an alignment: a piece can sit a few degrees askew
under the clips, or be cut along another direction. The gates still decide. If the target
direction is not the one along the cut, add the in-plane angle between the two.

## Making the reference (the person asks for it, or agrees there is none)

Substrate: insulating and cathodoluminescent, i.e. it glows where the beam lands (e.g.
sapphire), cut and mounted the way the lab's substrates usually are. Nothing is grown on it. Ramp by its size as for any substrate, in the
atmosphere the person names.

1. **Gun X at 0 mm.** Read it; ask before moving it.
2. **Heat to 350 °C, gun on**, then gates A–C of `procedures/rheed-azimuth-alignment.md`,
   with gate C's direct-beam search if nothing shows.
3. **Charging.** An insulator charges under the beam, and the specular then drifts by
   itself with the stage angle and deflection fixed. Take two images a few minutes apart at
   a steady temperature, nothing touched in between (a gun Z moved by hand shifts the
   specular too: ask). If it drifts, raise the temperature in 50 °C steps until it stops,
   within the substrate's limits, and ask before going past 700 °C. Hotter than needed
   only makes the holder glow on the camera in step 5.
4. **Azimuth, then X/Y:** gates D–I of the same procedure, **parked with the cut direction
   along the beam** (ask the person which direction the piece is cut along). The markers
   record this angle: until they are made, turn the stage only for step 6's recheck.
5. **The beam's footprint, two frames at one stage angle.** Ask the person to switch the
   chamber light off; `chamber.camera.image` shows the beam as a thin bright streak on a
   dark frame. Ask for the light on again and take a second frame. Fit the streak
   (below) and draw it on the lights-on frame for the person.
6. **The person moves the holder stage by hand** until the beam runs where they want it:
   over the middle of the substrate, clear of the clips. Nothing else moves meanwhile.
   Remind them to re-align the heating laser on the sample after the last move.
   Then check the azimuth again (gate G: a hand move can turn or tilt the holder), X/Y
   again (gate I), and a new pair of frames. Repeat until they are satisfied.
7. **The person makes the markers** and tags the roles above, on the last lights-on
   frame. Read `list_roles` and `list_markers` back and check the beam line against the
   fitted streak.
8. **Write it down** in the project's notes: the frames, the streak's centre and angle,
   the substrate and the direction along the beam, the stage angle, gun X, deflection,
   focus, filament, temperature, pressure, and what the person moved, in order.

## Fitting the streak

The whole substrate glows faintly around the streak, so a fit to "the brightest pixels of
the frame" follows the glow (on one frame it gave 41° to 77°, depending on the region cut
out). Fit only the connected patch around the brightest point:

```python
import numpy as np; from PIL import Image; from scipy.ndimage import gaussian_filter, label
a = np.array(Image.open(path)).astype(float); a = a.mean(2) if a.ndim == 3 else a
x0, y0, x1, y1 = sample                      # a box around the substrate, camera pixels
sig = (gaussian_filter(a, 1) - gaussian_filter(a, 20))[y0:y1, x0:x1]
lab, _ = label(sig >= 0.5 * sig.max())
y, x = np.nonzero(lab == lab[np.unravel_index(sig.argmax(), sig.shape)])
w = sig[y, x]; xy = np.c_[x + x0, y + y0]; c = (xy * w[:, None]).sum(0) / w.sum()
_, _, v = np.linalg.svd((xy - c) * np.sqrt(w)[:, None], full_matrices=False)
print("centre", c.round(), "angle", np.degrees(np.arctan2(v[0][1], v[0][0])) % 180)
```

The angle is measured from the image's x axis, downwards. Look at the stretched frame too:
the line must lie on the streak you see. Compare centre and angle between frames, not the
length: that depends on the exposure and the cut.
