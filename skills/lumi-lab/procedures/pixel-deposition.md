# Multi-pixel deposition: one growth per position

The substrate has several positions (pixels); the mask opens one at a time. Follows
`perform_pixel_deposition` in `src/lumi/experiment/recipes.py`, except that the mask is
aligned by `auto_align_center_mask` rather than by a person.

**[hard]** Do the steps in this order, each in full, and tick them in your progress file
(`procedures/run-checklist.md`). "Task ok" means: poll until `current_task` clears, then
`last_task.task.id` is yours and `result.ok` is true, then read the chamber back.

## Before heating

1. **Lab alive:** `system.registry.list_nodes`, `check_mi_mode` (must say `on`),
   `check_logging_alive`, `get_pump_status`, `get_valve_status`, `is_motor_free`. Any
   failure: SKILL.md §3 and `reference/equipment.md`; do not go on.
2. **Substrate:** `current_substrate`: a substrate with a position left. If none,
   `register_substrate`, or `resume_substrate` if it is already in the database. Never
   register one twice: resuming keeps track of which positions are already grown. A new
   substrate needs a name first: ask the person unless the project's convention is known,
   and pass it as `substrate_name` (`reference/records.md`). Read the size off the
   chamber camera (SKILL.md §3). **Snapshot: chamber `start`**, sample shutter away,
   carousel at Clear. With the camera like this, turn the stage until the holder
   screws sit on their markers: the RHEED starting angle
   (`procedures/rheed-beam-path-check.md`).
3. **Pre-ablation amounts:** `list_target_preablation` for the target; not listed → ask
   the person and `set_target_preablation`. Never an amount from memory.
4. **Laser test** if none `today`, as in `film-deposition.md` step 4. Then excimer
   `laser_standby` until step 12 (only if its control is yours; otherwise read it back,
   as in `film-deposition.md` step 4).
5. **Gas:** ask the person (gas or vacuum, which gas, what pressure). For gas:
   `set_pressure_control(on: true)`, `set_pressure_setpoint` with `wait: true`,
   `get_current_pressure` within 10% (SKILL.md §2).

## Heating, RHEED and the mask

6. **Heat:** sample stage moved by hand since the heating laser was last aligned → remind
   the person to re-align it first. Heater already on → as in `film-deposition.md` step 6. Otherwise
   `initiate_heating_laser` (heater key, start, threshold on in
   `chamber_state.heater`). Then `to_temperature` at the substrate's ramp rate,
   `wait: false`. Excimer stays in standby.
7. **RHEED on the ramp:** once above 350 °C, `procedures/rheed-azimuth-alignment.md`,
   gates A–I in order (skipped while the RHEED is down for maintenance). Then
   `rheed_standby` if the first fire is more than ~5 min away.
8. **At temperature:** poll until within 10 °C, task ok. **Snapshot: chamber `heated`.**
9. **Align the mask** (below), now that the holder has expanded.

## Each pixel

10. **Next position:** `current_substrate`. None left → go to step 19.
11. **Mask:** align the mask (below) if this is not the first pixel or the temperature
    changed, then `to_current_pixel` (mask and RHEED to the position).
12. **Laser energy:** `begin_set_laser_power` (skipped by the driver if already set), or
    the excimer energy the person gives you. `laser_on`, check the energy setpoint, ~20
    settle pulses at Clear with the shutter closed when the exact energy matters.
13. **Pre-ablation:** `perform_preablation` with `move_mask_to_block_position: false`
    (the mask is already over the position), `num_pulse` left out. Task ok.
14. **RHEED and recording:** `rheed_resume` if in standby. Look at `rheed.camera.image`:
    a good pattern for this position, with the rod spacing the simulator predicts for
    the aligned direction? If not, stop and say so. Saturated: judge by the rod positions
    and spacing; never ask for a gain change (SKILL.md §2). Boxes if there is no specular box (yours or the
    operator's): `add_rheed_box` for the specular and a background
    (`reference/rheed.md`). Then `start_storage`; it must return `ok`. With the RHEED
    down, `save_frame`, `save_ai` and `save_integration` all `false`.
15. **Deposit:** `perform_deposition`. **Snapshots: chamber + RHEED `depo_start`** about
    5 s after the first pulses, **RHEED `depo_mid`**, **chamber + RHEED `depo_end`**.
    Stop on anything in SKILL.md §4. Task ok, the pulses fired equal the plan.
16. **Record:** `end_storage`, then `finish_experiment_record` with the measured
    pressure, the energy at the meter from step 12, `is_pixel: true` and the
    `pixel_index` from step 10.
17. **Position done:** `finish_current_pixel`, only if the position was really grown on.
    A mistaken one is undone with `reopen_position`.
18. **Gap:** excimer `laser_standby`, `rheed_standby` if the next fire is more than
    ~5 min away. Then step 10.

## Finish

19. **Cool:** excimer `laser_standby`, `rheed_standby`, `cool_down` at the substrate's
    ramp rate in the right atmosphere, task ok. Poll until 165 °C or less.
    **Snapshot: chamber `cooled`.** HZO: the azimuth scan near 350 °C
    (`film-deposition.md`, last section).
20. **Heater off:** `turn_off_heating_laser`, only now (SKILL.md §1); threshold, start
    and key all off in `chamber_state.heater`. Then `rheed_off`.
21. **End of the session** (SKILL.md §2), in order: `laser_off`, `release_laser` if you
    took it, extract ready if asked, gas as the person says, `release_control` last.
22. **Report:** `list_samples` with this substrate's `substrate_id` (every grown position
    should say so; left out, it lists every substrate), what each snapshot showed, and
    any step skipped and why.

## Aligning the mask

**[hard]** Align before the first pixel, before every pixel, and after every
temperature change.

`auto_align_center_mask`, then task ok. If it holds on a `fiducial_role` confirmation,
no marker is tagged yet: tell the person to tag the mask-center marker in the UI, and it
carries on by itself. If the task fails (no slit seen, cancelled), stop: do not grow
through an unaligned mask, and do not guess a position. Ask the person whether to align
by hand (`begin_check_mask_center`).
