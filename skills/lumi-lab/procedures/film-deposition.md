# Whole-film deposition: one layer, or a stack

The film covers the whole substrate; the mask is not used to pick a position. Follows
`perform_single_deposition` in `src/lumi/experiment/recipes.py`, and the layer loop in
`notebooks/_single_deposition.py`.

Plan first: the layers bottom-up, each with its target slot, temperature, pressure,
laser power, repetition rate, pulse count and pre-ablation. Resolve each slot's material
with `get_target_name_by_id` now; slots change when targets are swapped.

## Once, before the first layer

1. Check the lab is alive (SKILL.md §3). **Snapshot: chamber `start`.**
2. `current_substrate`: the substrate to grow on. If none, `register_substrate`, or
   `resume_substrate` if it is already in the database. Never register one twice.
   A new substrate needs a name first: ask the person unless the project's convention
   is known, and pass it as `substrate_name` (`reference/records.md`).
3. Ask the person: heat in gas or in vacuum? If gas, set the pressure first (step 8).
   `initiate_heating_laser`, then `to_temperature` to the first layer's temperature at
   the substrate's ramp rate (SKILL.md §1), with `wait: false` (SKILL.md §3). Once it
   is above 350 °C, do step 6 while it ramps. Poll the temperature until it is within
   tolerance. **Snapshot: chamber `heated`.**
4. Laser test, if `list_laser_tests` shows none `today` (once a day, `reference/laser.md`).
   A person sets the excimer to ON first. `begin_laser_test` → the person says yes and
   you `fire_laser_test` (wait for its task), or they fire it themselves →
   `confirm_laser_test` with the meter's average.
5. Pre-ablation amounts: `list_target_preablation`. For any layer's target material not
   listed, ask the person how many pulses (and the rate; 0 = never pre-ablate it) and
   `set_target_preablation`. Do not pick a number yourself.
6. On the ramp, above 350 °C: `rheed_on` and its emission search to `finish_rheed_on`
   (SKILL.md §2), then the deflection search, clip clearing and azimuth
   (`procedures/rheed-azimuth-alignment.md`). Look at `rheed.camera.image`: is it a
   good substrate pattern (`reference/rheed.md`)? If not, stop and say so. Then
   `rheed_standby` until shortly before the first fire if that is more than ~5 min
   away. (Skipped while the RHEED is down for maintenance.)

## Each layer

7. If the temperature changes from the last layer, `to_temperature` (wait, read back).
8. Pressure (SKILL.md §2): `set_pressure_control(on: true)` unless the state is already
   `regulating`, then `set_pressure_setpoint` with `wait: true` (the person sets it on the
   real chamber, then `confirm`); read it back
   with `get_current_pressure` and wait until it
   is within tolerance (SKILL.md §4).
9. `begin_set_laser_power` with this layer's energy at the meter. The driver sets the
   excimer from today's laser test; no one reads the meter. The test is at 21 kV and
   overestimates the energy at the deposition HV by ~4–5% (`reference/laser.md`): say
   so, or use the energy the person gives you for the excimer. `laser_on` only now,
   with the settle pulses (SKILL.md §2).
10. `perform_preablation` with this layer's target, leaving `num_pulse` out (the amount
    set for its material is used; a target set to 0 is refused: skip it). Wait.
11. RHEED boxes, once per substrate: if there is no specular box (yours or the
    operator's), draw one with `add_rheed_box`, and a background box
    (`reference/rheed.md` "Drawing your own boxes"). Then `start_storage`; it must
    return `ok`. One recording per layer. With the RHEED down,
    `save_frame`, `save_ai` and `save_integration` all `false`.
12. `perform_deposition`. **Snapshots: chamber + RHEED `depo_start`, RHEED `depo_mid`,
    chamber + RHEED `depo_end`.** Watch `rheed.integrator.cache`
    while it runs; stop on anything in SKILL.md §4.
13. `end_storage`, then `finish_experiment_record` with the measured pressure, the
    laser energy set in step 9, `is_pixel: false`.

Do **not** `finish_substrate` between layers: every layer goes on the same substrate,
and finishing it after the first leaves nothing to grow the next on.

## After the last layer

14. Excimer to `laser_standby` (a person does it if you do not hold the excimer).
15. `anneal` if the stack calls for it, then `cool_down` at the substrate's ramp rate in
    the right atmosphere (O2 for oxides), with the gun in `rheed_standby` if nothing will
    be watched. Wait until `get_current_temperature` reads 165 °C or less.
    **Snapshot: chamber `cooled`.**
16. `turn_off_heating_laser`, only now (SKILL.md §1). Read `chamber_state.heater` back:
    threshold, start and key all off.
17. `rheed_off`, then `finish_substrate`. Then the end of the session (SKILL.md §2):
    excimer off, `release_laser`, extract ready if asked (SKILL.md §3),
    `release_control` last.
18. Report: `get_sample` (the layer stack should match the plan), `list_growths` for the
    sample (what each growth fired, its outcome), plus what each snapshot showed
    (`list_snapshots` for the sample).
