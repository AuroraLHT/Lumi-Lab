"""The chamber's maintenance history: entries, their files, and the change points they
mark on growths.

T0: a real GrowthDB and file stores in tmp_path, the handler called directly.
"""

from __future__ import annotations

import hashlib
import time

import pytest

from lumi.base.mq.context import current_actor
from lumi.contracts.payloads.experiment import (
    AddMaintenance,
    AttachMaintenanceFile,
    GrowthId,
    ListGrowths,
    ListMaintenance,
    MaintenanceFileId,
    MaintenanceId,
    RetireMaintenance,
    RetireMaintenanceFile,
    UpdateMaintenance,
)
from lumi.experiment.db import GrowthDB
from lumi.experiment.files import MeasurementFileStore
from lumi.experiment.handlers import ExperimentHandler
from lumi.experiment.manager import ExperimentBounds, PLDChamberConfiguration

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
CSV = b"setpoint_torr,mfc1_sccm\n0.01,0.6\n0.05,2.1\n"
DAY = 86400.0


@pytest.fixture
async def handler(tmp_path):
    db = GrowthDB(str(tmp_path / "growth.db"))
    await db.connect()
    await db.create_database()
    h = ExperimentHandler(
        sources={k: None for k in ("chamber_mi", "chamber_log", "chamber_config", "rheed_camera", "storage")},
        growth_db=db,
        pld_config=PLDChamberConfiguration(
            center_mask_pos=100.0, center_rheed_pos=0.0, plumb_center=0.0,
            target_to_mask_distance=60.16, mask_to_sample_distance=0.0,
            rheed_limit=(-3.0, 3.0), mask_block_position=75.0),
        bounds=ExperimentBounds(
            mask_travel_max=160.0, temperature_min=160.0, temperature_max=1000.0,
            temperature_pid_engage_threshold=220.0, warm_up_current=7.8, warm_up_step=0.1,
            warm_up_current_ramp_rate=0.015, warm_up_wait_interval=0.01,
            warm_up_max_waittime=1.0, motor_ready_timeout=0.5),
        target_mapper={},
        file_store=MeasurementFileStore(tmp_path / "files", max_bytes=100_000),
        maintenance_store=MeasurementFileStore(tmp_path / "maintenance", max_bytes=100_000),
    )
    yield h
    await db.close()


async def add(handler, equipment="CDG10", kind="zero", **kw):
    return await handler.add_maintenance(AddMaintenance(equipment=equipment, kind=kind, **kw))


async def test_an_entry_keeps_who_when_and_the_before_after_values(handler):
    token = current_actor.set("mcp:chamber-agent")
    try:
        got = await add(handler, title="re-zeroed at UHV", occurred_at=1_766_000_000.0,
                        detail={"uhv_reading_torr": {"before": 1.72e-3, "after": 0.67e-3}})
    finally:
        current_actor.reset(token)
    again = await handler.get_maintenance(MaintenanceId(maintenance_id=got.maintenance_id))
    assert again.equipment == "CDG10" and again.kind == "zero" and again.actor == "mcp:chamber-agent"
    assert again.occurred_at == 1_766_000_000.0 and again.occurred_at_iso.startswith("2025-12-17")
    assert again.detail["uhv_reading_torr"]["after"] == 0.67e-3
    assert again.created_at > again.occurred_at  # back-filled: logged after it was done


async def test_occurred_at_defaults_to_now(handler):
    before = time.time()
    got = await add(handler)
    assert before <= got.occurred_at <= time.time()


async def test_the_list_filters_by_equipment_kind_and_when_it_was_done(handler):
    now = time.time()
    await add(handler, "CDG10", "zero", occurred_at=now - 10 * DAY)
    await add(handler, "CDG10", "span", occurred_at=now - 2 * DAY)
    await add(handler, "pyrometer", "recalibration", occurred_at=now - 5 * DAY)

    cdg = await handler.list_maintenance(ListMaintenance(equipment="CDG10"))
    assert [e.kind for e in cdg.entries] == ["span", "zero"] and cdg.page.total == 2  # newest first
    zeros = await handler.list_maintenance(ListMaintenance(kind="zero"))
    assert [e.equipment for e in zeros.entries] == ["CDG10"]
    recent = await handler.list_maintenance(ListMaintenance(since=now - 6 * DAY, until=now - DAY))
    assert sorted(e.kind for e in recent.entries) == ["recalibration", "span"]


async def test_equipment_and_kind_match_whatever_the_case(handler):
    await add(handler, "CDG10", "zero")
    await add(handler, "cdg10", "Span")

    cdg = await handler.list_maintenance(ListMaintenance(equipment="Cdg10"))
    assert cdg.page.total == 2
    assert sorted(e.equipment for e in cdg.entries) == ["CDG10", "cdg10"]  # kept as typed
    spans = await handler.list_maintenance(ListMaintenance(equipment="CDG10", kind="span"))
    assert [e.kind for e in spans.entries] == ["Span"]


async def test_a_retired_entry_leaves_the_list_and_comes_back(handler):
    got = await add(handler)
    await handler.retire_maintenance(RetireMaintenance(maintenance_id=got.maintenance_id))
    assert (await handler.list_maintenance(ListMaintenance())).entries == []
    shown = await handler.list_maintenance(ListMaintenance(include_retired=True))
    assert [e.state for e in shown.entries] == ["retired"]
    await handler.retire_maintenance(RetireMaintenance(maintenance_id=got.maintenance_id, retire=False))
    assert len((await handler.list_maintenance(ListMaintenance())).entries) == 1


async def test_update_corrects_notes_detail_and_time_but_not_what_it_is(handler):
    got = await add(handler, notes="first")
    fixed = await handler.update_maintenance(UpdateMaintenance(
        maintenance_id=got.maintenance_id, notes="second", detail={"offset_torr": -1.05e-3},
        occurred_at=1_766_000_000.0))
    assert fixed.notes == "second" and fixed.detail == {"offset_torr": -1.05e-3}
    assert fixed.occurred_at == 1_766_000_000.0 and fixed.equipment == "CDG10"
    assert "equipment" not in UpdateMaintenance.model_fields


async def test_an_attached_file_comes_back_byte_for_byte(handler):
    got = await add(handler)
    info = await handler.attach_maintenance_file(
        AttachMaintenanceFile(maintenance_id=got.maintenance_id, file_name="cdg10-map.csv",
                              description="PID map after the zero"), CSV)
    assert info.sha256 == hashlib.sha256(CSV).hexdigest() and info.size_bytes == len(CSV)
    assert info.role == "data" and info.media_type == "text/csv"
    back, data = await handler.maintenance_file(MaintenanceFileId(file_id=info.file_id))
    assert data == CSV and back.file_name == "cdg10-map.csv"
    entry = await handler.get_maintenance(MaintenanceId(maintenance_id=got.maintenance_id))
    assert [f.file_id for f in entry.files] == [info.file_id]


async def test_retiring_a_file_hides_it_but_keeps_the_bytes(handler):
    got = await add(handler)
    info = await handler.attach_maintenance_file(
        AttachMaintenanceFile(maintenance_id=got.maintenance_id, file_name="map.png", role="image"), PNG)
    await handler.retire_maintenance_file(RetireMaintenanceFile(file_id=info.file_id))
    entry = await handler.get_maintenance(MaintenanceId(maintenance_id=got.maintenance_id))
    assert entry.files == []
    _, data = await handler.maintenance_file(MaintenanceFileId(file_id=info.file_id))
    assert data == PNG


async def test_a_file_needs_an_entry(handler):
    with pytest.raises(ValueError, match="no maintenance_event with id 99"):
        await handler.attach_maintenance_file(AttachMaintenanceFile(maintenance_id=99, file_name="x.csv"), CSV)


async def test_a_growth_names_the_maintenance_done_after_it_started(handler):
    now = time.time()
    db = handler.growth_db
    old = await db.open_growth(kind="deposition", started_at=now - 10 * DAY)
    new = await db.open_growth(kind="deposition", started_at=now - DAY)
    before = await add(handler, "pyrometer", "recalibration", occurred_at=now - 20 * DAY)
    zero = await add(handler, "CDG10", "zero", occurred_at=now - 5 * DAY, title="re-zeroed")
    mistake = await add(handler, "MFC1", "span", occurred_at=now - 3 * DAY)
    await handler.retire_maintenance(RetireMaintenance(maintenance_id=mistake.maintenance_id))

    g = await handler.get_growth(GrowthId(growth_id=old))
    assert [m.maintenance_id for m in g.maintenance_since] == [zero.maintenance_id]
    assert g.maintenance_since[0].equipment == "CDG10" and g.maintenance_since[0].title == "re-zeroed"
    assert (await handler.get_growth(GrowthId(growth_id=new))).maintenance_since == []
    assert before.maintenance_id not in [m.maintenance_id for m in g.maintenance_since]

    listed = {x.growth_id: x for x in (await handler.list_growths(ListGrowths())).growths}
    assert [m.maintenance_id for m in listed[old].maintenance_since] == [zero.maintenance_id]
    assert listed[new].maintenance_since == []


async def test_a_growth_db_from_before_the_history_gains_the_tables(tmp_path):
    db = GrowthDB(str(tmp_path / "growth.db"))
    await db.connect()
    await db.create_database()
    await db.conn.execute("DROP TABLE maintenance_file")
    await db.conn.execute("DROP TABLE maintenance_event")
    await db.conn.commit()
    await db.create_database()  # the next node start
    assert await db.maintenance_after(None) == []
    await db.close()
