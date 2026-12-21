# Whole-film deposition: one layer, or a stack

The film covers the whole substrate; the mask is not used to pick a position. Follows
`perform_single_deposition` in `src/lumi/experiment/recipes.py`, and the layer loop in
`notebooks/_single_deposition.py`.

**[hard]** Do the steps in this order, each in full, and tick them in your progress file
(`procedures/run-checklist.md`). Each step names its own checks, snapshot and standby
state; SKILL.md says why. "Task ok" means: poll until `current_task` clears, then
`last_task.task.id` is yours and `result.ok` is true, then read the chamber back.

Plan first: the layers bottom-up, each with its target slot, temperature, pressure,
laser power, repetition rate, pulse count and pre-ablation. Resolve each slot's material
with `get_target_name_by_id` now; slots change when targets are swapped.

## Before heating

1. **Lab alive:** `system.registry.list_nodes`, `check_mi_mode` (must say `on`),
   `check_logging_alive`, `get_pump_status`, `get_valve_status`, `is_motor_free`. Any
   failure: SKILL.md §3 and `reference/equipment.md`; do not go on.
2. **Substrate:** `current_substrate`. If none, `register_substrate`, or
   `resume_substrate` if it is already in the database; never register one twice. A new
   substrate needs a name: ask the person unless the project's convention is known, and
   pass it as `substrate_name` (`reference/records.md`). Read the size off the chamber
   camera first (SKILL.md §3); the size sets the ramp limit (until the new one is
   registered, the driver still uses the last substrate's).
   **Snapshot: chamber `start`**, with the sample shutter away and the carousel at Clear.
   With the camera like this, turn the stage until the holder screws sit on their
   markers: the RHEED starting angle (`procedures/rheed-beam-path-check.md`).
3. **Pre-ablation amounts:** `list_target_preablation`, now, for every layer's material.
   One not listed: ask the person how many pulses and at what rate (0 = never) and
   `set_target_preablation`. Use the stored amount; never one from memory or a past run.
4. **Laser test**, if `list_laser_tests` shows none `today` (`reference/laser.md`): the
   excimer ON (with the person's OK), `begin_laser_test` → the person says yes and you
   `fire_laser_test` (task ok), or they fire it themselves → `confirm_laser_test` with the
   meter's average. Then **excimer `laser_standby`** until step 11, if
   `chamber_state.excimer.control` is yours; if it is not, read the excimer's mode back,
   write it down, and leave it (moving control is the person's call, SKILL.md §2).
5. **Gas:** ask the person: heat in gas or in vacuum, which gas, what pressure. For gas:
   `set_pressure_control(on: true)`, then `set_pressure_setpoint` with `wait: true`, then
   `get_current_pressure` within 10% (SKILL.md §2). Before heating, not after.

## Heating and alignment

6. **Heat:** if the sample stage was moved by hand since the heating laser was last
   aligned (height, tilt, a beam-path alignment), remind the person to re-align the laser
   on the sample first. If the heater is already on when you get here (key, start and threshold
   on in `chamber_state.heater`), do not initiate it again: write down the temperature
   and atmosphere you found and tell the person before going on (step 5 should have come
   first). Otherwise `initiate_heating_laser` (read `chamber_state.heater` back: key,
   start and threshold on). Then `to_temperature` to the first layer's temperature at the
   substrate's ramp rate (SKILL.md §1), `wait: false`. Excimer stays in standby.
7. **RHEED alignment on the ramp:** once the temperature is above 350 °C,
   `procedures/rheed-azimuth-alignment.md`, gates A–I in order. If the setpoint is
   reached before gate I, or the chamber was already at it, do the gates at
   temperature (no need to hold or redo the ramp). Call `to_temperature` in step 6
   anyway, also at the present temperature: step 8 checks its task. Then `rheed_standby` if
   the first fire is more than ~5 min away. (Skipped while the RHEED is down for
   maintenance: say so in the report.)
8. **At temperature:** poll `get_current_temperature` until within 10 °C of the
   setpoint, and the task ok. **Snapshot: chamber `heated`.**

## Each layer

9. **Temperature:** if it changes from the last layer, `to_temperature` (task ok, read
   back). Excimer in standby and the gun in `rheed_standby` while it ramps.
10. **Pressure:** if it changes, as in step 5. Read it back either way.
11. **Laser energy:** `begin_set_laser_power` with this layer's energy at the meter, or
    the excimer energy the person gives you (`reference/laser.md`: the 21 kV test is off
    by several percent at other HV). Then `laser_on`, check the energy setpoint in
    `chamber_state.excimer`, and fire ~20 settle pulses at Clear with the sample shutter
    closed when the exact energy matters.
12. **Pre-ablation:** `perform_preablation` with this layer's target, `num_pulse` left
    out (the stored amount; a target set to 0 is refused: skip it). Task ok.
13. **RHEED and recording:** `rheed_resume` if in standby. Boxes, once per substrate: no
    specular box (yours or the operator's) → `add_rheed_box` for the specular and a
    background box (`reference/rheed.md` "Drawing your own boxes"). Then `start_storage`;
    it must return `ok`. One recording per layer. With the RHEED down, `save_frame`,
    `save_ai` and `save_integration` all `false`.
14. **Deposit:** `perform_deposition`. **Snapshots: chamber + RHEED `depo_start`** about
    5 s after the first pulses (not before the fire), **RHEED `depo_mid`** (half the
    pulses ÷ rate after the start), **chamber + RHEED `depo_end`**. Watch
    `rheed.integrator.cache` while it runs; stop on anything in SKILL.md §4. Task ok, and
    the pulses fired equal the plan.
15. **Record:** `end_storage`, then `finish_experiment_record` with the measured
    pressure, the energy at the meter from step 11, `is_pixel: false`.
16. **Between layers:** close the shutter, excimer `laser_standby`, `rheed_standby` if
    the next fire is more than ~5 min away (SKILL.md §3 "Long gaps"), then the next
    layer from step 9.

Do **not** `finish_substrate` between layers: every layer goes on the same substrate,
and finishing it after the first leaves nothing to grow the next on.

## Finish

17. **Cool:** excimer `laser_standby`, `rheed_standby` (unless the person wants to
    watch). `anneal` if the stack calls for it, then `cool_down` at the substrate's ramp
    rate in the right atmosphere (O2 for oxides), task ok. Poll until
    `get_current_temperature` reads 165 °C or less. **Snapshot: chamber `cooled`**
    (carousel at Clear). **HZO:** the azimuth scan below, on the way down.
18. **Heater off:** `turn_off_heating_laser`, only now (SKILL.md §1). Read
    `chamber_state.heater` back: threshold, start and key all off.
19. **Gun off and substrate done:** `rheed_off`, then `finish_substrate`.
20. **End of the session** (SKILL.md §2), in order: `laser_off`, `release_laser` if you
    took it, extract ready if asked (SKILL.md §3), gas as the person says,
    `chamber.pld.release_control` last.
21. **Report:** `get_sample` (the layer stack should match the plan), `list_growths` for
    the sample (what each growth fired, its outcome), what each snapshot showed
    (`list_snapshots` for the sample), and any step skipped and why.

## HZO: the azimuth scan on the cool-down

After every HZO growth, near 350 °C on the way down. HZO can grow turned 15° in-plane on
SrTiO3(001), and a frame at the growth angle alone cannot show it. Skip it only if the
cool-down pressure is too high for the gun, or the RHEED is down; say so in the report.

1. Poll the temperature every 1–2 min from ~420 °C: the chamber passes 350 °C quickly.
2. `rheed_resume` by ~360–375 °C. HV on (`chamber_state.rheed`)?
3. `rotate_sample_to` −35° from the aligned direction (0° after `zero_sample`; give the
   angle in 0–360). Re-tune Y on the specular first, then X: the beam may have moved.
4. Step up from −30° to +30° by 5°, always from the same side: move, then **snapshot:
   RHEED `other`** with the angle in the note, one after the other (13 frames).
5. `rheed_standby`, and carry on with the cool-down.
6. Report the rod offsets at each angle against `rheed_spots` for the film and the
   substrate: is there a second symmetric pattern near ±15°?
