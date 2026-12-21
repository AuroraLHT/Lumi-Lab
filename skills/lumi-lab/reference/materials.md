# Materials

The carousel slot → material map changes when targets are swapped. Always resolve the
material with `get_target_name_by_id` / `show_available_targets`; never assume a slot
holds a given material.

## Laser

- **Energy** is measured at the exit view port (the `laser_power` confirmation, SKILL.md §2).
- **Fluence** is energy ÷ spot area, in J/cm². The spot area is calibrated from the spot
  shape and rarely changes, so fluence is varied through the energy. Ask the operator for
  the current spot size (or the energy and fluence) to know the setting.
- Higher fluence gives the plasma more kinetic energy and also raises the deposition rate.
- **Repetition rate** is limited by the laser source. The deposition rate scales roughly
  with it.

## Substrates

- Single crystals with a known out-of-plane orientation. Usually 5×5, 10×5 or
  10×10 mm, 0.5 mm thick.
- As loaded, the in-plane direction along the beam is usually known:

  | substrate | beam along |
  | --- | --- |
  | SrTiO3 (001) | [100] |
  | YSZ (111) | [1-10] |
  | Al2O3 (0001) | [10-10] |

- A good as-loaded pattern is mostly spots lying on the zeroth Laue circle
  (`rheed.md`).
- Size: read it off the chamber camera against the 10×10 mm holder frame (SKILL.md §3).
- Preparation varies by sample: a high-temperature anneal, or a chemical etch followed by
  one, to improve the surface.

## Growths that worked

Starting points, not rules: confirm each with the person, and check today's slot map.

### ITO on YSZ(111) (ITO-YSZ-01, 2026-12-09, growth 18, sample 58)

The first ITO in Lumi. Project Lumi-ITO; substrates named `ITO-YSZ-NN`.

| | |
| --- | --- |
| substrate | YSZ(111), 5×5×0.5 mm (30 °C/min) |
| target | ITO, no pre-ablation (set to 0) |
| temperature | 700 °C (pyrometer emissivity 0.262), 5 min hold |
| gas | O2 5e-3 Torr for heating, growth and cooling |
| laser | EGY 216.5 mJ at the excimer ≈ 88 mJ at the meter (~2 J/cm²), 3 Hz |
| pulses | 760 → 59 nm by XRR, 0.78 Å/pulse. Do not size ITO from LSMO's rate: it is about half |
| RHEED | streaky throughout; half-order streaks within ~25 pulses (`rheed.md`) |

Raster check afterwards (no sample exposure: shutter closed, mask at 75 mm): 4 × 300
pulses on the ITO target at 3, 3, 10 and 3 Hz, spin and twist AUTO, 0 missed. The person
tuned the raster pattern between trains.

### ITO on YSZ(111) at half the fluence (ITO-YSZ-02, 2026-12-10, sample 60)

To reduce the islands seen on ITO-YSZ-01 (AFM steps 1–1.5 nm, max 2–3 nm; Rs ~440 Ω/sq).
As ITO-YSZ-01 except:

| | |
| --- | --- |
| target | ITO, stored pre-ablation 222 pulses at 1 Hz |
| laser | EGY 100 mJ (the floor) ≈ 45.8 mJ at the meter ≈ 1.04 J/cm², 3 Hz, right after a gas refill |
| pulses | 1200 → 55 nm by XRR, 0.46 Å/pulse: the rate falls less than the fluence does |
| RHEED | sharp streaks within ~1 min at the substrate's ±105/±211 px (epitaxial), faint extra streaks at about ±26/±79 px, no spots or rings |
