# Laser pulse energy

What matters for a growth is the pulse energy that reaches the target. The energy meter
reads it at the exit port, and only with the carousel at Clear; the excimer reports its
own (source) energy all the time. The ratio between the two changes slowly (optics,
windows), so it is measured once a day and the excimer is then set from it.

## The daily laser test

Once a day, before the first deposition (`list_laser_tests`: is one marked `today`?):

1. The excimer must be ON (`chamber.pld.laser_on`, with the person's OK, or a person
   switches it on). `begin_laser_test` and `fire_laser_test` are refused while it is off,
   in standby or still switching on, and nothing moves.
2. `begin_laser_test`: the driver closes the sample shutter, turns the carousel to Clear
   and runs the excimer in HV mode at **21 kV**. It raises a `laser_test` confirmation.
3. The person either says yes, and you call `fire_laser_test` (100 pulses at 1 Hz, about
   100 s; wait for its task, whose result carries `source_mj`), or fires the laser
   themselves.
   `fire_laser_test` is refused if the excimer is no longer ON at 21 kV in HV mode, and
   fails if the train fires fewer than 100 pulses (fire it again).
4. The person reads the meter's average, after the train has ended (`confirm_laser_test`
   is refused while it fires). `confirm_laser_test` with `meter_mj`. Pass `source_mj`,
   read off the laser's display, when the task result has a `source_note`, or when the
   person fired by hand and the confirm asks for it. The driver does not take the
   laser's readings as the source energy when they never move or equal its energy
   setpoint: that is the setpoint echoed, not a measurement. A meter reading above 1.1
   times the source is refused as a wrong number.

The driver records the test (source, meter, ratio = meter / source, who fired, who
confirmed) in growth.db, in the step journal and in the recording if one is running.
**[hard]** Do not move the carousel between `begin_laser_test` and `confirm_laser_test`.

**[hard] Remind the person to check the excimer beam path** at every daily test. A primary
mirror of this setup has to be unplugged and plugged back in, which can shift the beam.
The person checks that the laser spot is uniform and, if it is not, re-aligns it with the
two tilt screws on that mirror's holder. Then fire the test again, and confirm it with the
meter reading from after the adjustment.

**Compare the ratio** with the last few tests (`list_laser_tests`) and with the reference in
your own notes: the best ratio at 21 kV with the beam aligned, the window clean and the gas
fresh. A jump either way means the beam path changed. Below the reference, tell the person
and **ask for a laser alignment** before going on; a coated window and old gas are the
other causes (`equipment.md`). Record a re-alignment as maintenance (`equipment` "excimer
beam path (mirror)", `kind` "alignment") with the source and meter readings before and
after, and note a new best ratio as the reference.

## Setting the energy for a deposition

`begin_set_laser_power` with the energy wanted at the meter, mJ. The driver switches the
excimer to energy mode at `wanted / ratio` from today's test; nobody reads the meter. It
is refused when there was no test today, and by pld-service when that source energy is
outside the laser's range (report it; do not pick another energy yourself). Changing the
excimer by hand (`set_laser_energy` / `set_laser_hv`) forgets the setting, so call
`begin_set_laser_power` again before depositing.

**The ratio depends on the HV.** It is measured at 21 kV, but the excimer runs at a
higher HV in energy mode for a deposition energy, and there the ratio is lower. On
2026-12-09 (ITO-YSZ-01):

| HV | source mJ | meter mJ | ratio |
| --- | --- | --- | --- |
| 21.0 kV (daily test) | 152.7 | 64.35 | 0.4215 |
| ~23.1 kV (EGY 208.5) | 209.4 | 84 | 0.401 |
| ~23.7 kV (EGY 219.5) | 220.5 | 89.5 | 0.406 |

So `begin_set_laser_power` from the 21 kV test gives ~4–5% less at the meter than asked
for at 23–24 kV (88 mJ asked → ~84 mJ).

Below 21 kV it goes the other way. On 2026-12-10, right after a gas refill (daily test
at 21 kV: 210.9 mJ source, 85.0 mJ meter, ratio 0.403):

| HV | source mJ | meter mJ | ratio |
| --- | --- | --- | --- |
| 19.23 kV (EGY 109.2) | 109.25 | 48.8 | 0.447 |
| 19.17 kV (EGY 100.0, the floor) | 99.8 | 45.8 | 0.458 |

There `begin_set_laser_power(44)` gave 48.8 mJ at the meter. With fresh gas the laser
sits near its regulation floor (warning 25, "preset energy too low", below ~110 mJ), so
low fluence (~1 J/cm²) is only reachable soon after a refill. The ratio is the meter
energy over the source energy at the HV you will deposit at; when that HV is far from
21 kV, tell the person and use the meter reading they take. Tell the person when the energy matters. That day
the person set EGY 216.5 mJ directly instead ("typical 2 J/cm² ≈ 88 mJ at the exit");
use the excimer energy a person gives you, and record the meter energy it gives. A second
test point near the deposition HV (e.g. 24 kV) would close the gap; there is no tool for
it yet.

**Energy mode settles.** After switching to energy mode or changing its setpoint, the
pulse energy needs about 20–40 pulses to settle. When the exact energy matters, fire
~20 pulses at Clear with the sample shutter closed before the deposition (on 2026-12-09:
219.8 mJ at 23.61 kV after 20).

Every growth record keeps the energy at the meter (`laser_power`), the excimer energy it
was set to (`laser_source_energy`) and the ratio (`laser_meter_ratio`).

Under `--use-legacy-mi-mode` the excimer cannot be reached: the old check applies there
(`begin_set_laser_power` → the person reads the meter → `confirm_laser_power`).
