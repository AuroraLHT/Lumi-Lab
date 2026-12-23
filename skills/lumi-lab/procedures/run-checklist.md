# Run checklist: your place in a run

**[hard]** At the start of every real or dry run, copy the block below into a progress
file in your project's notes (e.g. `notes/<substrate>-progress.md`), fill in the
procedure, and tick each line as it is done, with the time and the number that proves
it (a task id and `ok`, a read-back, a snapshot id). Tick only what you did and checked;
write "skipped: <why>" for a line the person waived.

After a context compaction, a skill re-sync or any break: re-read SKILL.md and this
run's procedure in full (the files, not your memory of them), then this progress file,
and carry on from the first unticked line. The progress file is where you are; the
procedure is what to do.

**A task line** (`to_temperature`, `cool_down`, `anneal`, `perform_preablation`,
`perform_deposition`, `auto_align_center_mask`, `fire_laser_test`) is done only when:
`current_task` has cleared, `last_task.task.id` is yours, `result.ok` is true, and the
chamber reads back what the step meant (temperature, pressure, position, pulses).

```markdown
# <substrate> progress (<procedure file>, skill re-read at <time>)

## Before heating
- [ ] Lab alive: list_nodes, check_mi_mode (on), check_logging_alive, get_pump_status,
      get_valve_status, is_motor_free
- [ ] Substrate registered or resumed, named; size from the webcam
- [ ] Azimuth markers (procedures/rheed-beam-path-check.md): roles tagged, gun X 0 mm, stage
      turned until the holder screws sit on theirs — starting angles ___ / ___ (+180)
      (missing: person reminded to create them)
- [ ] Snapshot chamber `start` (shutter away) — id
- [ ] Pre-ablation amounts read (list_target_preablation) for every layer's material
- [ ] Laser test today (list_laser_tests / begin → fire → confirm) — ratio ___, against the
      last tests and your reference ___; person reminded to check the excimer beam path
- [ ] Excimer to laser_standby (control ours) / mode read back (control not ours)
- [ ] Gas: the person said ___; pressure control on → setpoint (wait) → read back ___
- [ ] Sample stage moved by hand since the heating laser was last aligned? → person reminded
      to re-align the laser on the sample (procedures/ld-alignment.md)

## Heating and alignment
- [ ] chamber_state.motion.sample_too_low is false (true: ask the person to raise the
      holder to deposition height; never heat low)
- [ ] Heater found off → initiate_heating_laser (found on: told the person); to_temperature ___ °C at ___ °C/min, wait false — task id
- [ ] Above 350 °C: RHEED alignment gates A–I (procedures/rheed-azimuth-alignment.md)
  - [ ] A sim table  - [ ] B gun/clips  - [ ] C deflection  - [ ] D θ vs θ+180
  - [ ] E coarse, then the steepest reachable equivalent of the matched direction
  - [ ] F fine       - [ ] G symmetry    - [ ] H park + snapshot (lit spots vs specular)
  - [ ] rheed_spots redone at the measured incidence (gate D's number) — offsets ___
  - [ ] Park judged on all three criteria, person told why; zero_sample asked (new
        substrate): done / declined
  - [ ] I X/Y again on the specular, then the filament — X ___ Y ___ mA, ___ mA, ___ µA
  - [ ] Gun X check −2…+2 mm: 0 mm on the plateau; back at 0 mm
- [ ] rheed_standby (first fire > 5 min away)
- [ ] At temperature (within 10 °C) — read back; snapshot chamber `heated` — id

## Each layer / pixel (copy per layer)
- [ ] Temperature, pressure read back at this layer's values
- [ ] Laser energy set (begin_set_laser_power, or the person's EGY) — meter mJ ___
- [ ] laser_on; energy setpoint checked; settle pulses at Clear, shutter closed
- [ ] Pre-ablation (stored amount, or skipped for 0) — task ok
- [ ] rheed_resume; boxes (specular, background); start_storage ok
- [ ] perform_deposition — task ok, pulses fired ___
- [ ] Snapshots: depo_start (after the first pulses) — ids; depo_mid; depo_end
- [ ] end_storage; finish_experiment_record (measured pressure, meter energy)
- [ ] Gap before the next layer: laser_standby, rheed_standby, frame interval

## Finish
- [ ] laser_standby; rheed_standby; cool_down — task ok
- [ ] HZO: azimuth scan near 350 °C, −30…+30° in 5° steps — snapshot ids; rheed_standby
- [ ] ≤ 165 °C read back; snapshot chamber `cooled` — id
- [ ] turn_off_heating_laser; heater threshold, start, key all off (chamber_state)
- [ ] rheed_off; finish_substrate
- [ ] laser_off; release_laser
- [ ] Extract ready, if asked; gas as the person says
- [ ] release_control (last)
- [ ] Report: get_sample / list_growths / list_snapshots
```
