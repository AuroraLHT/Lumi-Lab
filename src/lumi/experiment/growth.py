"""The growth record, written as it happens.

One recorder for every way the chamber grows a film -- perform_deposition, a
sequence run, a fire made on the chamber directly -- so a growth is recorded the same
way whichever path made it, and by the driver, not by an agent remembering to file it
afterwards. The shape (lumi.experiment.db): a growth has layers, a layer has trains.

- A **train** is one fire. It is read off the chamber as it starts and as it ends:
  slot, material, pulses, the sample angle, the mask at both ends, temperature and
  pressure at both ends, the excimer's energy.
- A **layer** is consecutive deposition trains on one material (db.add_train merges).
- A **growth** is a sequence run; or the depositions made on one sample (a bilayer
  grown with two perform_deposition calls is one growth, whatever recordings they were
  under: a growth lists every recording made during it); or, 'manual', fires made on
  the chamber outside any op.

When a deposition growth ends: the sample is finished (finish_current_pixel,
finish_substrate), a deposition goes onto another sample, a sequence starts, or it has
fired nothing for IDLE_CLOSE_S. Recordings do not end it (the user, 2026-12-05: the
sample is what a film is on; the lab records one recording per layer). A failed
deposition does not end it -- what was fired was deposited -- but its outcome says so.

A pre-ablation made before a growth (perform_preablation, or a manual fire with the
shutter in front) is held and becomes the first train of the next growth that fires
on that material, as the old do_preablation columns did per experiment row.

Best effort, like the recording events: a growth-record write that fails is logged,
never raised into the deposition it describes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

#: A deposition growth that has not fired for this long ends before the next fire
#: opens a new one: a sample resumed the next day is a new growth. Long enough for a
#: long pause between layers (an anneal); finishing the sample is what normally ends it.
IDLE_CLOSE_S = 12 * 3600.0
#: How often a manual-fire watcher polls the laser, s.
WATCH_POLL_S = 1.0
#: The outcomes, worst last: a growth keeps the worst any of its ops had.
_OUTCOME_RANK = {"ok": 0, "cancelled": 1, "failed": 2}


@dataclass
class OpenGrowth:
    growth_id: int
    kind: str
    sample_id: int | None
    recording: str | None
    outcome: str = "ok"
    message: str | None = None
    last_fire: float = field(default_factory=time.time)
    request: list = field(default_factory=list)
    materials_fired: set = field(default_factory=set)


class GrowthRecorder:
    """See the module docstring. `manager` is the experiment manager: the recorder
    reads the chamber, the loaded sample and the laser settings through it."""

    def __init__(self, growth_db, manager) -> None:
        self.db = growth_db
        self.m = manager
        self.open: OpenGrowth | None = None
        #: Pre-ablation trains waiting for a growth, by material (None = unknown).
        self._preablations: dict[str | None, list[dict]] = {}
        #: The journal step of the op running now, for the trains it fires.
        self.step_id: int | None = None
        #: Set while an op or a sequence fires, so the watcher leaves those fires alone.
        self.busy = 0
        self._lock = asyncio.Lock()
        self._watch_task: asyncio.Task | None = None

    # --- reading the chamber --------------------------------------------------

    async def conditions(self) -> dict:
        """What a train records at each end. Each reading on its own, so one that
        fails (a gauge not answering) costs that field, not the record."""
        out: dict = {}
        m = self.m
        with contextlib.suppress(Exception):
            out["temperature"] = await m.get_current_temperature()
        with contextlib.suppress(Exception):
            out["pressure"] = (await m.get_current_pressure())[0]
        if m.chamber.driver == "pld":
            with contextlib.suppress(Exception):
                s = await m.chamber.state()
                out.update(sample_angle=s.motion.sample_angle, mask=s.motion.mask_position,
                           target=s.motion.target, shutter_away=s.sample_shutter_away,
                           excimer_mj=s.excimer.energy, sample_zero=s.motion.sample_zero,
                           pulses_fired=s.laser.pulses_fired, laser_status=s.laser.status,
                           heater_goal=s.heater.temperature_goal, ramp=s.heater.ramp_c_per_min)
        else:
            with contextlib.suppress(Exception):
                out["mask"] = await m.get_current_mask_position()
        return out

    async def _sample(self) -> tuple[int | None, int | None, int | None]:
        """(sample_id, substrate_id, pixel_index) of the loaded sample."""
        substrate = self.m.current_substrate
        if substrate is None or substrate.db_id is None:
            return None, None, None
        row = await self.db.find_sample(substrate.db_id, substrate.current_position_id)
        pixel = substrate.current_position_id if len(substrate.positions) > 1 else None
        return (row["sample_id"] if row else None), substrate.db_id, pixel

    # --- growths ---------------------------------------------------------------

    async def _open(self, kind: str, *, request=None, sequence: dict | None = None,
                    no_sample: bool = False, is_dryrun: bool = False, at: dict | None = None,
                    actor: str | None = None) -> OpenGrowth:
        m = self.m
        sample_id, substrate_id, pixel = (None, None, None) if no_sample else await self._sample()
        at = at if at is not None else await self.conditions()
        test = None
        with contextlib.suppress(Exception):
            test = await m.todays_laser_test()
        seq = sequence or {}
        growth_id = await self.db.open_growth(
            kind=kind, sample_id=sample_id, substrate_id=substrate_id, pixel_index=pixel,
            project_id=m.project_id, sequence_id=seq.get("sequence_id"), sequence_name=seq.get("name"),
            sequence_version=seq.get("version"), sequence_hash=seq.get("content_hash"),
            run_id=seq.get("run_id"),
            request={"ops": request or [], "heater": {"goal_c": at.get("heater_goal"),
                                                      "ramp_c_per_min": at.get("ramp")}},
            is_dryrun=is_dryrun, no_sample=no_sample, sample_zero=at.get("sample_zero"),
            pyrometer_emissivity=await m.pyrometer_emissivity(),
            laser_test_id=test["test_id"] if test else None,
            laser_meter_ratio=m._laser_meter_ratio or (test["ratio"] if test else None),
            laser_source_mj=m._laser_source_energy, laser_meter_mj=m._laser_power_real or m._laser_power_set,
            actor=actor)
        growth = OpenGrowth(growth_id, kind, sample_id, m.recording_name, request=list(request or []))
        if m.recording_name:
            await self.db.add_growth_recording(growth_id, m.recording_name, getattr(m, "record_uuid", None))
        log.info("growth %d (%s) opened on sample %s", growth_id, kind, sample_id)
        return growth

    async def close(self, reason: str | None = None) -> None:
        """End the open growth, if any."""
        async with self._lock:
            await self._close(reason)

    async def _close(self, reason: str | None = None) -> None:
        g, self.open = self.open, None
        if g is None:
            return
        try:
            await self.db.close_growth(g.growth_id, g.outcome, g.message or reason)
            log.info("growth %d closed: %s%s", g.growth_id, g.outcome, f" ({reason})" if reason else "")
        except Exception:
            log.exception("could not close growth %d", g.growth_id)

    async def _deposition_growth(self, op: dict, actor: str | None) -> OpenGrowth:
        """The deposition growth an op fires into: the open one if it is still the
        same sample and not idle too long, else a new one."""
        sample_id, _, _ = await self._sample()
        g = self.open
        if g is not None and (g.kind != "deposition" or g.sample_id != sample_id
                              or time.time() - g.last_fire > IDLE_CLOSE_S):
            await self._close("a new growth started")
            g = None
        if g is None:
            g = self.open = await self._open("deposition", request=[op], actor=actor)
        else:
            g.request.append(op)
            await self.db.set_growth_request(g.growth_id, {"ops": g.request})
        return g

    def _worse(self, g: OpenGrowth, outcome: str, message: str | None) -> None:
        if _OUTCOME_RANK.get(outcome, 2) > _OUTCOME_RANK.get(g.outcome, 0):
            g.outcome, g.message = outcome, message

    # --- trains ----------------------------------------------------------------

    def _train(self, *, kind: str, before: dict, after: dict, target_id: str | None,
               material: str | None, pulses_requested: int | None, pulses_fired: int,
               rate_hz: float | None, started_at: float, ended_at: float, ok: bool,
               meter_mj: float | None = None, source_mj: float | None = None,
               step_id: int | None = None) -> dict:
        return {
            "kind": kind, "step_id": step_id, "target_id": target_id, "material": material,
            "pulses_requested": pulses_requested, "pulses_fired": pulses_fired, "rate_hz": rate_hz,
            "shutter_away": kind == "deposition", "started_at": started_at, "ended_at": ended_at,
            "sample_angle": before.get("sample_angle"), "mask_start": before.get("mask"),
            "mask_end": after.get("mask"), "temperature_start": before.get("temperature"),
            "temperature_end": after.get("temperature"), "pressure_start": before.get("pressure"),
            "pressure_end": after.get("pressure"), "excimer_mj": after.get("excimer_mj"),
            "meter_mj": meter_mj, "source_mj": source_mj, "ok": ok,
        }

    async def _write_train(self, g: OpenGrowth, train: dict) -> int | None:
        """Write one train into growth `g`; the held pre-ablation on its material goes
        in first. Returns its layer, if it went into one."""
        material = train.get("material")
        if train["kind"] == "deposition" and train["pulses_fired"] > 0 and material not in g.materials_fired:
            g.materials_fired.add(material)
            for held in self._preablations.pop(material, []):
                await self.db.add_train(g.growth_id, held)
        _, layer_id = await self.db.add_train(g.growth_id, train)
        g.last_fire = train.get("ended_at") or time.time()
        if layer_id is not None and g.sample_id is not None:
            with contextlib.suppress(Exception):
                await self._mark_active()
        return layer_id

    async def _mark_active(self) -> None:
        substrate = self.m.current_substrate
        if substrate is not None and substrate.db_id is not None:
            await self.db.mark_sample_active(substrate.db_id, substrate.current_position_id)

    def _fired(self, before: dict, after: dict, requested: int, ok: bool) -> int:
        """Pulses a waited fire put out: pld-service's count when it has one, else all
        of them if it returned ok and none if not."""
        n = after.get("pulses_fired")
        if n is not None and after.get("laser_status") in ("finished", "stopped", "idle"):
            return int(n)
        return requested if ok else 0

    @contextlib.asynccontextmanager
    async def deposition(self, *, target_id: str, material: str | None, num_pulse: int,
                         rate_hz: float, is_dryrun: bool, actor: str | None = None):
        """Around perform_deposition's fire: opens or continues the growth, and writes
        the train however the fire ends."""
        op = {"op": "perform_deposition", "target_id": target_id, "target_material": material,
              "num_pulse": num_pulse, "laser_repetition_rate": rate_hz, "is_dryrun": is_dryrun}
        self.busy += 1
        try:
            g, before = None, {}
            async with self._lock:
                try:
                    if is_dryrun:
                        # A rehearsal: on record as one, beside (not in) any open growth.
                        dry = await self._open("deposition", request=[op], is_dryrun=True, actor=actor)
                        await self.db.close_growth(dry.growth_id, "ok", "dry run: nothing fired")
                    else:
                        g = await self._deposition_growth(op, actor)
                        before = await self.conditions()
                except Exception:
                    log.exception("growth record: could not open the growth")
                    g, before = None, {}
            started = time.time()
            ok, outcome, message = False, "failed", None
            try:
                yield
                ok, outcome = True, "ok"
            except asyncio.CancelledError:
                outcome, message = "cancelled", "stopped by request"
                raise
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                if g is not None:
                    await asyncio.shield(self._end_fire(
                        g, before, kind="deposition", target_id=target_id, material=material,
                        requested=num_pulse, rate_hz=rate_hz, started=started, ok=ok,
                        outcome=outcome, message=message))
        finally:
            self.busy -= 1

    async def _end_fire(self, g: OpenGrowth, before: dict, *, kind: str, target_id, material,
                        requested: int, rate_hz: float, started: float, ok: bool, outcome: str,
                        message: str | None) -> None:
        async with self._lock:
            try:
                after = await self.conditions()
                m = self.m
                train = self._train(
                    kind=kind, before=before, after=after, target_id=target_id, material=material,
                    pulses_requested=requested, pulses_fired=self._fired(before, after, requested, ok),
                    rate_hz=rate_hz, started_at=started, ended_at=time.time(), ok=ok,
                    meter_mj=m._laser_power_real or m._laser_power_set, source_mj=m._laser_source_energy,
                    step_id=self.step_id)
                await self._write_train(g, train)
                self._worse(g, outcome, message)
            except Exception:
                log.exception("growth record: could not write the train")

    @contextlib.asynccontextmanager
    async def preablation(self, *, target_id: str, material: str | None, num_pulse: int,
                          frequency: float, is_dryrun: bool):
        """Around perform_preablation's fire: the train is held for the next growth on
        `material` (or goes into the growth open now, if one is)."""
        self.busy += 1
        try:
            before = {} if is_dryrun else await self.conditions()
            started = time.time()
            ok = False
            try:
                yield
                ok = True
            finally:
                if not is_dryrun:
                    with contextlib.suppress(Exception):
                        after = await asyncio.shield(self.conditions())
                        await asyncio.shield(self._hold_preablation(self._train(
                            kind="preablation", before=before, after=after, target_id=target_id,
                            material=material, pulses_requested=num_pulse,
                            pulses_fired=self._fired(before, after, num_pulse, ok), rate_hz=frequency,
                            started_at=started, ended_at=time.time(), ok=ok, step_id=self.step_id)))
        finally:
            self.busy -= 1

    async def _hold_preablation(self, train: dict) -> None:
        if train["pulses_fired"] <= 0:
            return
        async with self._lock:
            g = self.open
            if g is not None and g.kind == "deposition" and g.sample_id == (await self._sample())[0]:
                await self.db.add_train(g.growth_id, train)
            else:
                self._preablations.setdefault(train["material"], []).append(train)

    # --- sequences --------------------------------------------------------------

    async def begin_sequence(self, ref: dict, *, no_sample: bool, actor: str | None,
                             request: dict) -> int | None:
        """A sequence run starts: it is a growth of its own."""
        self.busy += 1
        async with self._lock:
            await self._close("a sequence started")
            try:
                self.open = await self._open("sequence", sequence=ref, no_sample=no_sample,
                                             request=[request], actor=actor)
                return self.open.growth_id
            except Exception:
                log.exception("growth record: could not open the sequence's growth")
                return None

    async def sequence_fire(self, *, kind: str, target_id: str | None, material: str | None,
                            requested: int | None, fired: int, rate_hz: float, started_at: float | None,
                            before: dict, meter_mj: float | None, source_mj: float | None,
                            ok: bool) -> int | None:
        """One fire step of the running sequence ended. Returns the layer it went into."""
        async with self._lock:
            g = self.open
            if g is None or g.kind != "sequence":
                return None
            try:
                after = await self.conditions()
                train = self._train(
                    kind=kind, before=before, after=after, target_id=target_id, material=material,
                    pulses_requested=requested, pulses_fired=fired, rate_hz=rate_hz,
                    started_at=started_at or time.time(), ended_at=time.time(), ok=ok,
                    meter_mj=meter_mj, source_mj=source_mj)
                return await self._write_train(g, train)
            except Exception:
                log.exception("growth record: could not write the sequence's train")
                return None

    async def end_sequence(self, outcome: str, message: str | None) -> None:
        async with self._lock:
            g = self.open
            if g is not None and g.kind == "sequence":
                self._worse(g, outcome, message)
                await self._close()
        self.busy = max(0, self.busy - 1)

    @property
    def growth_id(self) -> int | None:
        return self.open.growth_id if self.open else None

    # --- events that end a growth ----------------------------------------------

    async def recording_started(self, name: str, record_uuid: str | None) -> None:
        """A recording started: the open growth (same sample, not yet ended) lists it too."""
        async with self._lock:
            g = self.open
            if g is not None and g.recording != name:
                g.recording = name
                with contextlib.suppress(Exception):
                    await self.db.add_growth_recording(g.growth_id, name, record_uuid)

    async def recording_stopped(self) -> None:
        """A recording stopped: the growth goes on; the next recording joins it."""

    async def sample_changed(self, reason: str = "the sample changed") -> None:
        async with self._lock:
            if self.open is not None and self.open.kind != "sequence":
                await self._close(reason)

    # --- the experiment row, written beside the growth until the Deck moves over ---

    async def link_experiment(self, experiment_id: int, material: str | None, sample_id: int | None) -> None:
        """An experiment row was written for a layer (finish_experiment_record, a
        sequence layer): note its id on the growth layer it describes, the latest one
        on that material on that sample not yet linked."""
        with contextlib.suppress(Exception):
            async with self.db.conn.execute(
                """SELECT l.layer_id FROM growth_layer l JOIN growth g ON g.growth_id = l.growth_id
                   WHERE g.sample_id IS ? AND l.legacy_experiment_id IS NULL AND l.material IS ?
                   AND g.outcome != 'migrated' ORDER BY l.started_at DESC, l.layer_id DESC LIMIT 1""",
                (sample_id, material),
            ) as cursor:
                row = await cursor.fetchone()
            if row is not None:
                await self.db.set_layer_legacy_experiment(row[0], experiment_id)

    # --- fires made outside any op ------------------------------------------------

    def start_watching(self) -> None:
        """Watch pld-service's laser for fires no op made (chamber.pld.fire_laser, the
        REA GUI): they are recorded too, as a 'manual' growth on the loaded sample."""
        if self._watch_task is None and self.m.chamber.driver == "pld":
            self._watch_task = asyncio.create_task(self._watch(), name="growth-fire-watch")

    async def stop_watching(self) -> None:
        task, self._watch_task = self._watch_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _watch(self) -> None:
        firing: dict | None = None
        while True:
            await asyncio.sleep(WATCH_POLL_S)
            try:
                s = await self.m.chamber.state()
            except Exception:
                continue
            status = s.laser.status
            if firing is None and status == "firing":
                if self.busy:
                    continue
                firing = {"before": await self.conditions(), "at": time.time(),
                          "target": s.motion.target, "away": s.sample_shutter_away,
                          "requested": s.laser.pulses_requested, "rate": s.laser.rate_hz}
            elif firing is not None and status != "firing":
                f, firing = firing, None
                with contextlib.suppress(Exception):
                    await self._manual_fire(f, s)

    async def _manual_fire(self, f: dict, s) -> None:
        target = f["target"] or ""
        if target in ("", "Clear"):  # into the meter (a laser test), not onto a sample
            return
        material = None
        with contextlib.suppress(Exception):
            material = await self.m.get_target_name_by_id(target)
        after = await self.conditions()
        kind = "deposition" if f["away"] else "preablation"
        train = self._train(
            kind=kind, before=f["before"], after=after, target_id=target, material=material,
            pulses_requested=f["requested"], pulses_fired=int(s.laser.pulses_fired or 0),
            rate_hz=f["rate"], started_at=f["at"], ended_at=time.time(),
            ok=s.laser.status == "finished")
        if kind == "preablation":
            await self._hold_preablation(train)
            return
        async with self._lock:
            sample_id, _, _ = await self._sample()
            g = self.open
            if g is not None and (g.kind not in ("manual", "deposition") or g.sample_id != sample_id
                                  or time.time() - g.last_fire > IDLE_CLOSE_S):
                await self._close("a new growth started")
                g = None
            if g is None:
                g = self.open = await self._open(
                    "manual", request=[{"op": "fire (outside Lumi's ops)", "target_id": target}],
                    at=f["before"])
            await self._write_train(g, train)
