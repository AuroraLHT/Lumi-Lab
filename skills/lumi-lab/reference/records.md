# Keeping the growth database honest

The database (`growth.db`) is what later optimisation is trained on. A wrong row costs
more than a missing one. Background: [Sample tracking](https://github.com/AuroraLHT/Lumi-Lab/blob/main/docs/SAMPLE_TRACKING.md).

## What is in it

- **sample**: what exists. Substrate → position (→ cleaved piece). Created at
  `register_substrate`, one per position.
- **step**: what happened, recorded automatically by the experiment node, with who
  asked (`actor`). Calls through MCP are credited to `mcp` or `mcp:<user>`. The layer
  stack is *derived* from successful, non-dryrun deposition steps. There is no table to
  edit it.
- **growth**: what was grown, written by the driver as the chamber fires; you do not
  write it. One per sequence run, one per set of depositions on one sample (ended by
  `finish_current_pixel` / `finish_substrate`, a deposition on another sample, a
  sequence, or 12 h with no fire; a recording per layer is still one growth), one per spell of fires made outside Lumi's ops (`manual`). Each has
  **layers** (consecutive fires on one material, bottom-up, with the temperature and
  pressure at the first fire and their range) and **trains** (each fire: pulses asked
  and fired, slot, sample angle, mask at both ends, temperature and pressure at both
  ends). Failed and cancelled runs are on record too (`outcome`). Read it with
  `list_growths` / `get_growth`; correct it with `update_growth` (project, notes) or
  `retire_growth`.
- **experiment**: the older per-layer row, still written by `finish_experiment_record`
  (and for each sequence layer) while clients move over. Each is linked to the growth
  layer it describes (`legacy_experiment_id`).
- **record**: a storage recording (RHEED frames, log), linked to an experiment; a
  growth lists its recordings by name.
- **measurement**: a result attached to a sample: a RHEED growth metric, XRD, AFM, PFM,
  transport, ...
- **maintenance**: the chamber's own history, not a sample's: a gauge re-zeroed, the
  pyrometer recalibrated, a valve re-homed, a target changed, a bake. Each entry is a
  change point: `get_growth` lists those done after the growth in `maintenance_since`.

## Rules

- **[hard]** Never make a row say something that did not happen. To fix a mistake use
  `update_*` (the value was entered wrong) or `retire_*` (the row should not exist:
  a dry run logged as real, a duplicate). Retired rows stay in the database, hidden.
- **[hard]** `finish_experiment_record` gets the **measured** pressure (read back),
  never the requested value, and the laser energy `begin_set_laser_power` set at the
  meter. The driver adds the excimer energy and the day's laser-test ratio it was set
  from, and the pyrometer's emissivity.
- **[hard]** Name the substrate when you register it. If the project has no naming
  convention you know of (from the person, or from earlier substrates in the same
  project via `list_substrates`), **ask the person for the name** before
  `register_substrate`. Do not make one up and do not leave it empty. With a known
  convention, propose the next name (e.g. `HZO-YSZ-03` → `HZO-YSZ-04`) and let them
  confirm. Pass it as `register_substrate(substrate_name=…)`: that names the substrate
  record (what the GUI shows), the root sample and every position sample
  `<name>-p<index>` in one go. Without it the positions fall back to
  `<material>-p<index>` (`YSZ-p0` on every YSZ substrate). Renaming later with
  `update_substrate(substrate_name)` renames the root sample and the `<old>-p<index>`
  position samples too; a sample someone renamed by hand keeps its name.
- **[hard]** Do not `finish_current_pixel` / `finish_substrate` on a position that was
  not really used. If it was done by mistake, `reopen_position`.
- **[thumb]** Attach a measurement to the sample (`add_measurement`) as soon as there is
  one, with `source` saying where it came from, and `record_id` / `step_id` when it
  came from a specific recording or step.
- **[thumb]** Attach the instrument's raw file (`attach_measurement_file`) next to the
  number, so the number can be checked later.
- **[thumb]** Log chamber maintenance and calibrations when they are done (or told
  about them): `add_maintenance` with the equipment, the kind, the before/after values
  in `detail`, and the results (data, plots, a write-up) with `attach_maintenance_file`.
  Use `list_maintenance` to see what is logged before adding a duplicate. When you
  compare readings across a change point (`maintenance_since`), say which calibration
  each was on. After a gauge re-zero, an old recipe's pressure is on the old zero: work out
  the setpoint on the new one, agree it with the person, and write both and the reason in
  the growth's notes.
- **[thumb]** Files for the attach tools: a small text file as `content_text`; a camera
  image as `content_snapshot_id` (`take_snapshot` first); any other image or large file
  with `upload_link: true`, then the `curl` command it answers with. Compare the size and
  sha256 it returns with your file. Never type out an image as base64.
- **[thumb]** There is no fixed naming convention for projects, recordings or
  measurement `kind`s. Ask the user what to call a new project, and before inventing a
  measurement `kind`, check `list_measurements` for one already in use for the same
  thing and reuse it.
- **[hard]** A mistake in a row someone else made: propose the `update_*` / `retire_*`
  and wait for a person to agree. Rows you made in this session you may correct
  yourself; say so in your report.
