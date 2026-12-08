"""The growth record (lumi.experiment.growth): written by the driver as the chamber
fires -- a growth per sequence run or per sample, layers of merged
deposition fires, a train per fire -- and the one-time rebuild from experiment rows.

T0: no broker; the fakes of test_pld_chamber and test_sequence.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from lumi.base.mq.context import current_actor
from lumi.contracts.payloads.experiment import (
    AddMeasurement,
    FinishExperimentRecord,
    GrowthId,
    ListGrowths,
    PerformDeposition,
    PerformPreablation,
    RegisterProject,
    RegisterSubstrate,
    RetireGrowth,
    RunSequence,
    SampleId,
    SequenceRecording,
    SequenceRef,
    StartStorage,
    EndStorage,
    UpdateGrowth,
)
from lumi.contracts.payloads.common import Empty
from lumi.contracts.payloads.pld import PldLaser
from lumi.experiment import growth as growth_module
from lumi.experiment.db import GrowthDB, to_epoch
from lumi.experiment.journal import StepJournal

from test_pld_chamber import fake, wait_task  # noqa: F401 -- fixtures
from test_sequence import SUPERLATTICE, finished, loaded, save, seq, superlattice_events  # noqa: F401


async def load_single(handler, client):
    client.target_names = {"A": "SRO", "B": "STO"}
    handler.manager.target_mapper["B"] = "TG2name"
    await handler.register_project(RegisterProject(project_name="bilayer"))
    await handler.register_substrate(RegisterSubstrate(
        materials="SrTiO3", orientation="(001)", width=5, positions=[0.0], substrate_name="STO-BL-01"))
    handler.journal = StepJournal(handler.growth_db, sample_resolver=handler.current_sample_id)


async def deposit(handler, target, pulses, *, dry=False):
    await handler.perform_deposition(PerformDeposition(
        num_pulse=pulses, laser_repetition_rate=5.0, target_id=target, is_dryrun=dry))
    return await wait_task(handler)


async def growths(handler, **query):
    return (await handler.list_growths(ListGrowths(**query))).growths


async def test_a_bilayer_from_two_depositions_is_one_growth_with_two_layers(fake):
    handler, client = fake
    await load_single(handler, client)
    await handler.start_storage(StartStorage(project_name="bilayer"))
    assert (await deposit(handler, "A", 100))["ok"]
    assert (await deposit(handler, "A", 50))["ok"]  # same material: the same layer
    client.state.motion.sample_angle = 10.0
    assert (await deposit(handler, "B", 30))["ok"]

    [g] = await growths(handler)
    assert (g.kind, g.outcome, g.total_pulses) == ("deposition", "running", 180)
    assert [(l.seq, l.material, l.num_pulse) for l in g.layers] == [(0, "SRO", 150), (1, "STO", 30)]
    assert g.recordings == [handler.manager.recording_name] and g.sample_id is not None
    assert g.layers[0].temperature == 300.0 and g.layers[0].pressure is not None
    assert [op["target_id"] for op in g.request["ops"]] == ["A", "A", "B"]
    assert (g.n_trains, g.trains) == (3, [])  # a listing counts the trains; get_growth lists them

    full = await handler.get_growth(GrowthId(growth_id=g.growth_id))
    assert [(t.kind, t.material, t.pulses_fired, t.sample_angle) for t in full.trains] == [
        ("deposition", "SRO", 100, 350.0), ("deposition", "SRO", 50, 350.0), ("deposition", "STO", 30, 10.0)]
    assert all(t.step_id is not None and t.mask_start == 100.0 for t in full.trains)

    # The sample's layer list names the growth: both SRO steps point at layer 0.
    sample = await handler.get_sample(SampleId(sample_id=g.sample_id))
    assert [(l.material, l.growth_id, l.layer_seq) for l in sample.layers] == [
        ("SRO", g.growth_id, 0), ("SRO", g.growth_id, 0), ("STO", g.growth_id, 1)]

    await handler.end_storage(EndStorage())  # the recording ending does not end the film
    [g] = await growths(handler)
    assert g.outcome == "running"
    await handler.finish_substrate(Empty())
    [g] = await growths(handler)
    assert g.outcome == "ok" and g.ended_at is not None
    assert g.message == "finish_substrate"  # DRY-FULL-04: it read "the sample changed"


async def test_a_recording_per_layer_is_still_one_growth_per_sample(fake, monkeypatch):
    # The user, 2026-12-05: a growth is the film on a sample, whatever recordings it was
    # under; the lab records one recording per layer.
    handler, client = fake
    await load_single(handler, client)
    await handler.start_storage(StartStorage(project_name="bilayer"))
    first = handler.manager.recording_name
    await deposit(handler, "A", 10)
    await handler.end_storage(EndStorage())
    await handler.start_storage(StartStorage(project_name="bilayer"))
    second = handler.manager.recording_name
    await deposit(handler, "B", 20)
    [g] = await growths(handler)
    assert (g.total_pulses, g.outcome) == (30, "running")
    assert [l.material for l in g.layers] == ["SRO", "STO"]
    assert sorted(g.recordings) == sorted([first, second]) and first != second

    # Idle past IDLE_CLOSE_S: the next fire is a new growth.
    monkeypatch.setattr(growth_module, "IDLE_CLOSE_S", 0.0)
    await asyncio.sleep(0.01)
    await deposit(handler, "B", 5)
    newest, oldest = await growths(handler)
    assert (oldest.total_pulses, oldest.outcome) == (30, "ok")
    assert (newest.total_pulses, newest.outcome, newest.recordings) == (5, "running", [second])


async def test_a_held_preablation_is_the_first_train_of_the_next_growth_on_it(fake):
    handler, client = fake
    await load_single(handler, client)
    await handler.perform_preablation(PerformPreablation(target_id="A", num_pulse=50, frequency=10.0))
    assert (await wait_task(handler))["ok"]
    assert await growths(handler) == []  # held, not a growth of its own
    await deposit(handler, "B", 30)  # another material: not this one's
    await deposit(handler, "A", 100)
    [g] = await growths(handler)
    full = await handler.get_growth(GrowthId(growth_id=g.growth_id))
    assert [(t.kind, t.material, t.pulses_fired, t.layer_id is None) for t in full.trains] == [
        ("deposition", "STO", 30, False), ("preablation", "SRO", 50, True), ("deposition", "SRO", 100, False)]
    assert [l.material for l in full.layers] == ["STO", "SRO"]


async def test_a_growth_starts_with_the_preablation_it_took_in(fake):
    # DRY-FULL-04: the held pre-ablation fired before the growth opened, so it read as
    # starting before its own growth.
    handler, client = fake
    await load_single(handler, client)
    await handler.perform_preablation(PerformPreablation(target_id="A", num_pulse=50, frequency=10.0))
    assert (await wait_task(handler))["ok"]
    await asyncio.sleep(0.05)
    await deposit(handler, "A", 100)
    [g] = await growths(handler)
    full = await handler.get_growth(GrowthId(growth_id=g.growth_id))
    assert full.trains[0].kind == "preablation"
    assert full.started_at == full.trains[0].started_at <= full.trains[1].started_at
    assert full.n_trains == 2


async def test_a_dry_run_is_a_growth_of_its_own_and_leaves_the_open_one(fake):
    handler, client = fake
    await load_single(handler, client)
    await deposit(handler, "A", 10)
    await deposit(handler, "B", 99, dry=True)
    await deposit(handler, "A", 10)
    rows = await growths(handler)
    dry = [g for g in rows if g.is_dryrun]
    real = [g for g in rows if not g.is_dryrun]
    assert len(dry) == 1 and dry[0].layers == [] and dry[0].outcome == "ok"
    assert len(real) == 1 and [(l.material, l.num_pulse) for l in real[0].layers] == [("SRO", 20)]


async def test_a_stopped_deposition_keeps_what_it_fired_and_says_so(fake):
    handler, client = fake
    await load_single(handler, client)
    client.state.laser = PldLaser(status="stopped", pulses_fired=27)
    client.refuse["fire_laser"] = "stopped by request: fired 27 of 1000 pulses"
    assert not (await deposit(handler, "A", 1000))["ok"]
    [g] = await growths(handler)
    assert [(l.material, l.num_pulse) for l in g.layers] == [("SRO", 27)]
    full = await handler.get_growth(GrowthId(growth_id=g.growth_id))
    assert [(t.pulses_requested, t.pulses_fired, t.ok) for t in full.trains] == [(1000, 27, False)]
    await handler.manager.growth.close()
    [g] = await growths(handler)
    assert g.outcome == "failed" and "stopped by request" in g.message


async def test_finish_experiment_record_links_its_row_to_the_layer(fake):
    handler, client = fake
    await load_single(handler, client)
    await deposit(handler, "A", 100)
    m = handler.manager
    rid = (await handler.finish_experiment_record(FinishExperimentRecord(
        substrate_id=m.current_substrate.db_id, project_id=m.project_id, experiment_uuid="x",
        temperature=300, pressure=0.1, laser_power=120, laser_repetition_rate=5,
        target_material="SRO", num_pulse=100))).experiment_id
    [g] = await growths(handler)
    assert g.layers[0].legacy_experiment_id == rid


async def test_a_measurement_files_under_the_samples_latest_growth(fake):
    handler, client = fake
    await load_single(handler, client)
    await deposit(handler, "A", 100)
    [g] = await growths(handler)
    mid = (await handler.add_measurement(AddMeasurement(sample_id=g.sample_id, kind="xrd", value=1.0))).measurement_id
    from lumi.contracts.payloads.experiment import MeasurementId
    info = await handler.get_measurement(MeasurementId(measurement_id=mid))
    assert (info.growth_id, info.layer_id) == (g.growth_id, None)
    mid = (await handler.add_measurement(AddMeasurement(
        sample_id=g.sample_id, kind="afm", layer_id=g.layers[0].layer_id))).measurement_id
    info = await handler.get_measurement(MeasurementId(measurement_id=mid))
    assert (info.growth_id, info.layer_id) == (g.growth_id, g.layers[0].layer_id)


async def test_update_and_retire_a_growth(fake):
    handler, client = fake
    await load_single(handler, client)
    await deposit(handler, "A", 100)
    [g] = await growths(handler)
    g = await handler.update_growth(UpdateGrowth(growth_id=g.growth_id, notes="cracked corner"))
    assert g.notes == "cracked corner" and g.layers[0].num_pulse == 100
    assert 0 in await handler.growth_db.get_used_pixel_indices(g.substrate_id)
    await handler.retire_growth(RetireGrowth(growth_id=g.growth_id))
    assert await growths(handler) == []
    assert 0 not in await handler.growth_db.get_used_pixel_indices(g.substrate_id)
    assert len(await growths(handler, include_retired=True)) == 1


async def test_a_sequence_run_is_one_growth_with_a_train_per_fire(loaded):
    handler, client = loaded
    handler.journal = StepJournal(handler.growth_db, sample_resolver=handler.current_sample_id)
    await save(handler, SUPERLATTICE, name="SL")
    await handler.approve_sequence(SequenceRef(name="SL", version=1))
    client.script = [(finished("SL v1", 11, 15), superlattice_events())]
    await handler.run_sequence(RunSequence(name="SL", version=1,
                                           record=SequenceRecording(project_name="superlattice")))
    result = await wait_task(handler)
    assert result["ok"], result
    run = handler.readout().sequence
    [g] = await growths(handler)
    assert (g.growth_id, g.kind, g.outcome, g.run_id, g.sequence_name) == (
        run.growth_id, "sequence", "ok", run.run_id, "SL")
    assert [(l.material, l.num_pulse) for l in g.layers] == [("SRO", 120), ("STO", 30), ("SRO", 120), ("STO", 30)]
    assert g.recordings == [run.recording_name]
    full = await handler.get_growth(GrowthId(growth_id=g.growth_id))
    assert [(t.kind, t.target_id, t.pulses_fired) for t in full.trains] == [
        ("preablation", "B", 50),
        ("deposition", "A", 100), ("deposition", "A", 20), ("deposition", "B", 30),
        ("deposition", "A", 100), ("deposition", "A", 20), ("deposition", "B", 30)]
    # Each layer, each experiment row and each sequence_layer step point at one another.
    assert [(l.growth_id, l.layer_seq) for l in run.layers] == [(g.growth_id, i) for i in range(4)]
    assert all(l.legacy_experiment_id == s.experiment_id for l, s in zip(full.layers, run.layers))
    steps = await handler.growth_db.get_steps()
    layer_steps = [s for s in steps if s["kind"] == "sequence_layer"]
    assert [json.loads(s["params"])["layer_seq"] for s in layer_steps] == [0, 1, 2, 3]
    assert [l.step_id for l in full.layers] == [s["step_id"] for s in layer_steps]
    sample = await handler.get_sample(SampleId(sample_id=g.sample_id))
    assert [(l.growth_id, l.layer_seq) for l in sample.layers] == [(g.growth_id, i) for i in range(4)]


async def test_a_failed_sequence_is_a_failed_growth(loaded):
    from lumi.contracts.payloads.pld import PldSequenceStatus
    from test_sequence import ended

    handler, client = loaded
    steps = [{"select_target": {"target": "A", "wait": True}}, {"sample_shutter": {"in_front": False}},
             {"fire_laser": {"pulses": 1000, "rate_hz": 10, "wait": True}}]
    await save(handler, steps, name="cut")
    await handler.approve_sequence(SequenceRef(name="cut", version=1))
    client.script = [(PldSequenceStatus(name="cut v1", state="failed", started=1000.0, step=3, steps=3,
                                        message="step 3: stopped by request: fired 27 of 1000 pulses"),
                      [ended(1001, 1), ended(1002, 2),
                       ended(1003, 3, "FAILED", "stopped by request: fired 27 of 1000 pulses, 0 missed")])]
    await handler.run_sequence(RunSequence(name="cut", version=1))
    assert not (await wait_task(handler))["ok"]
    [g] = await growths(handler)
    assert g.outcome == "failed" and [(l.material, l.num_pulse) for l in g.layers] == [("SRO", 27)]


async def test_a_fire_made_outside_lumis_ops_is_a_manual_growth(fake, monkeypatch):
    monkeypatch.setattr(growth_module, "WATCH_POLL_S", 0.01)
    handler, client = fake
    await load_single(handler, client)
    rec = handler.manager.growth
    rec.start_watching()
    try:
        client.state.sample_shutter_away = True
        client.state.laser = PldLaser(status="firing", pulses_requested=40, rate_hz=5.0)
        await asyncio.sleep(0.1)
        client.state.laser = PldLaser(status="finished", pulses_fired=40, pulses_requested=40, rate_hz=5.0)
        for _ in range(100):
            if await growths(handler):
                break
            await asyncio.sleep(0.02)
        [g] = await growths(handler)
        assert g.kind == "manual" and [(l.material, l.num_pulse) for l in g.layers] == [("SRO", 40)]
        # Into the meter (Clear) is not a growth.
        client.state.motion.target = "Clear"
        client.state.laser = PldLaser(status="firing")
        await asyncio.sleep(0.05)
        client.state.laser = PldLaser(status="finished", pulses_fired=10)
        await asyncio.sleep(0.05)
        [g] = await growths(handler)
        assert g.total_pulses == 40
    finally:
        await rec.stop_watching()


async def test_a_growth_left_running_by_a_stopped_node_reads_interrupted(fake):
    handler, client = fake
    await load_single(handler, client)
    await deposit(handler, "A", 10)
    assert await handler.growth_db.interrupt_running_growths() == 1
    [g] = await growths(handler)
    assert g.outcome == "interrupted"


async def old_database(path: Path) -> GrowthDB:
    """A growth.db as the experiment-row schema left it: two single depositions, a
    two-layer sequence run, records and a measurement."""
    db = GrowthDB(str(path))
    await db.connect()
    await db.create_database()
    await db.conn.execute("DELETE FROM schema_migration")
    project = await db.add_project("p")
    substrate = await db.add_substrate(materials="STO", orientation="(001)", width=5, height=5,
                                       thickness=0.5, pixel_spacing=None, positions=None)
    sample = await db.add_sample(substrate, kind="position", pixel_index=0)
    e1 = await db.add_experiment(substrate, project_id=project, target_material="SRO", num_pulse=300,
                                 temperature=650, pressure=0.1, laser_power=120,
                                 do_preablation=True, preablation_pulse=50, preablation_frequency=10)
    e2 = await db.add_experiment(substrate, project_id=project, target_material="HZO", num_pulse=200)
    seq = {"name": "SL", "version": 1, "content_hash": "h", "run_id": "run1"}
    e3 = await db.add_experiment(substrate, project_id=project, target_material="SRO", num_pulse=10, sequence=seq)
    e4 = await db.add_experiment(substrate, project_id=project, target_material="STO", num_pulse=20, sequence=seq)
    step = await db.add_step("sequence_layer", step_uuid="u", started_at=1234.0, sample_id=sample,
                             params=json.dumps({"target_material": "STO", "num_pulse": 20}))
    await db.finish_step(step, ok=True, ended_at=1240.0, result=json.dumps({"experiment_id": e4}))
    await db.add_recording(e1, "rec-1", "uuid-1")
    await db.add_recording(e3, "rec-SL", "uuid-2")
    await db.add_recording(e4, "rec-SL", "uuid-2")
    await db.add_measurement(sample, "xrd", value=1.0, experiment_id=e2)
    await db.close()
    return (e1, e2, e3, e4, sample, step)


async def test_experiment_rows_become_growths_once_with_their_ids_kept(tmp_path):
    path = tmp_path / "growth.db"
    e1, e2, e3, e4, sample, step = await old_database(path)
    db = GrowthDB(str(path))
    await db.connect()
    await db.create_database()  # migrates
    try:
        assert list(tmp_path.glob("growth.before-growths-*.db")), "a copy is kept first"
        rows = await db.list_rows("growth", order="asc")
        # e1 and e2: the same sample, minutes apart, no finish between: one film.
        assert [(r["kind"], r["outcome"], r["run_id"]) for r in rows] == [
            ("deposition", "migrated", None), ("sequence", "migrated", "run1")]
        first, run = [await db.get_growth(r["growth_id"]) for r in rows]
        assert [(l["legacy_experiment_id"], l["material"], l["num_pulse"]) for l in first["layers"]] == [
            (e1, "SRO", 300), (e2, "HZO", 200)]
        assert first["layers"][0]["temperature"] == 650 and first["sample_id"] == sample
        assert [(t["kind"], t["pulses_fired"]) for t in first["trains"]] == [("preablation", 50)]
        assert [r["record_name"] for r in first["recordings"]] == ["rec-1"]
        assert [l["legacy_experiment_id"] for l in run["layers"]] == [e3, e4]
        assert run["layers"][1]["step_id"] == step and run["layers"][1]["started_at"] == 1234.0
        assert [r["record_name"] for r in run["recordings"]] == ["rec-SL"]
        async with db.conn.execute("SELECT growth_id FROM measurement") as cursor:
            assert (await cursor.fetchone())[0] == first["growth_id"]
        # Migrated growths do not count positions twice, and the experiment rows stay.
        assert await db.get_used_pixel_indices(first["substrate_id"]) == {0}
        assert len(await db.get_experiments()) == 4
    finally:
        await db.close()
    db = GrowthDB(str(path))
    await db.connect()
    await db.create_database()  # once only
    try:
        assert len(await db.list_rows("growth")) == 2
    finally:
        await db.close()


@pytest.mark.parametrize("between", ["finish", "idle", "retired"])
async def test_old_rows_on_one_sample_split_where_the_sample_was_finished_or_left(tmp_path, between):
    path = tmp_path / "growth.db"
    e1, e2, *_ = await old_database(path)
    db = GrowthDB(str(path))
    await db.connect()
    t1, t2 = "2026-10-01 10:00:00", "2026-10-01 10:20:00"
    if between == "idle":
        t2 = "2026-10-02 10:00:00"  # the next day
    await db.conn.execute("UPDATE experiment SET experiment_created_at = ? WHERE experiment_id = ?", (t1, e1))
    await db.conn.execute("UPDATE experiment SET experiment_created_at = ? WHERE experiment_id = ?", (t2, e2))
    if between == "finish":
        step = await db.add_step("finish_current_pixel", step_uuid="f",
                                 started_at=to_epoch("2026-10-01 10:10:00"))
        await db.finish_step(step, ok=True, ended_at=to_epoch("2026-10-01 10:10:01"))
    if between == "retired":
        await db.conn.execute("UPDATE experiment SET state = 'retired' WHERE experiment_id = ?", (e2,))
    await db.conn.commit()
    await db.close()

    db = GrowthDB(str(path))
    await db.connect()
    await db.create_database()  # migrates
    try:
        rows = await db.list_rows("growth", order="asc", include_retired=True)
        first, second = [await db.get_growth(r["growth_id"]) for r in rows[:2]]
        assert [l["legacy_experiment_id"] for l in first["layers"]] == [e1]
        assert [l["legacy_experiment_id"] for l in second["layers"]] == [e2]
    finally:
        await db.close()


async def test_a_new_database_has_nothing_to_migrate(tmp_path):
    db = GrowthDB(str(tmp_path / "growth.db"))
    await db.connect()
    await db.create_database()
    try:
        assert await db._migration_done("experiments_to_growths")
        assert not list(tmp_path.glob("growth.before-*"))
    finally:
        await db.close()
