# Re-aligning the heating laser (LD)

The LD spot is fixed to the chamber, not to the sample stage, so any hand move of the
stage (height, tilt, the RHEED beam-path alignment) can leave the spot off the sample. A
spot off centre heats the sample unevenly, and the pyrometer may then read another place
than the one being heated. **[hard]** After such a move, remind the person to re-align it,
before heating if possible.

The person does everything that moves: the sample, the holder, the LD X/Y, the LD key.
You do the checks, the snapshot, the measurement and the record.

## Steps

1. **The heater is off** (`chamber_state.heater`: `started` and `pid_on` false). The alignment uses the red pointer, not
   the heating beam.
2. **The person unloads the sample.** The spot is aligned on the empty holder.
3. **The person sets the holder to deposition height.** Check that
   `chamber_state.motion.sample_too_low` is false.
4. **Check that the carousel is at Clear** (`get_current_target`). At any target the
   chamber camera sees the target, not the holder.
5. **The person turns the LD key on**, so that the red pointer shows where the heating
   spot will be.
6. **The person moves the LD X/Y** until the red spot sits on the sample's centre: the
   `mask-center` marker (`chamber.fiducial.list_roles`, then `list_markers`). With no such
   marker, use the middle of the holder, judged from its outer edge.
7. **Snapshot and measure.** `take_snapshot` with `camera: chamber`, `stage: other` and a
   note that it is the LD pointer with no sample. In the image, take the centroid of the
   pixels that are clearly redder than they are green, and compare it with the marker.
   Scale one to the other first if the image and the marker coordinates differ in size.
   Tell the person the offset in pixels; they decide whether to move it again.
8. **Record it** as a maintenance entry: `equipment` "LD heating laser", `kind`
   "alignment", the snapshot attached by `content_snapshot_id`, and in `detail` the spot's
   centroid, the marker and the offset.
9. **At the next growth**, compare the LD current at temperature with growths before the
   alignment, at the same emissivity and substrate size. A spot that is off the sample
   needs more current for the same reading.

Keep the measured positions and currents in your own notes, to compare with next time.
