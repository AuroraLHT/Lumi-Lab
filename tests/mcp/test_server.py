"""What the MCP server hands an agent, and how a call reaches the bus.

Tier T0: no broker. The tool list is computed from the contracts, and a call is
checked against a stand-in client, so these pin the surface -- which ops are tools,
which are not -- and the plumbing between a tool call and `CapabilityClient.call`.
"""

from __future__ import annotations

import base64
import json
import time

import numpy as np
import pytest
from mcp import types

from lumi.contracts.simulation import SIMULATION
from lumi.contracts.storage import STORAGE_NODE
from lumi.mcp.frames import binary_content
from lumi.mcp.server import (
    MAX_TEXT_CHARS,
    LumiMCPServer,
    exposed_ops,
    render_json,
    split_body,
    tool_for,
)


def tools() -> dict[str, types.Tool]:
    return {t.name: t for t in (tool_for(c, cap, op) for c, cap, op in exposed_ops())}


def test_the_three_jobs_each_have_their_tools():
    names = set(tools())
    # Driving a growth.
    for name in ("experiment.driver.perform_deposition", "experiment.driver.to_temperature",
                 "rheed.camera.image", "rheed.integrator.cache", "chamber.log.log",
                 "system.registry.list_nodes"):
        assert name in names
    # The history: growth.db, and every archive op.
    for name in ("experiment.driver.list_samples", "experiment.driver.sample_history"):
        assert name in names
    archive = next(cap for cap in STORAGE_NODE.capabilities if cap.name == "archive")
    assert {f"storage.archive.{op.name}" for op in archive.ops} <= names
    # The simulation, all of it.
    sim = SIMULATION.capabilities[0]
    assert {f"simulation.rheed_sim.{op.name}" for op in sim.ops} <= names


@pytest.mark.parametrize("name", [
    "system.supervisor.spawn",           # starting processes on the lab machines
    "system.supervisor.kill",
    "system.registry.wait_for",          # blocks longer than a call may
    "chamber.mi_mode.register_commands",  # raw script execution on the chamber
    "storage.storage.start_recording",   # use experiment.driver.start_storage
    "rheed.integrator.register",         # the operator's box layout
    "rheed.integrator.remove",
])
def test_what_an_agent_is_not_given(name):
    assert name not in tools()


def test_every_experiment_op_is_a_tool_including_the_upload():
    from lumi.contracts.experiment import EXPERIMENT

    names = set(tools())
    for op in EXPERIMENT.capabilities[0].ops:
        assert f"experiment.driver.{op.name}" in names


def test_reads_are_marked_read_only_and_nothing_else_is():
    t = tools()
    for name in ("simulation.rheed_sim.simulate_rheed_jpeg", "storage.archive.recording_log",
                 "rheed.camera.image", "system.registry.list_nodes"):
        assert t[name].annotations.read_only_hint is True, name
    for name in ("experiment.driver.perform_deposition", "simulation.rheed_sim.save_structure",
                 "simulation.rheed_sim.delete_structure", "rheed.camera.update_camera_config"):
        assert t[name].annotations.read_only_hint is False, name


def test_an_op_without_a_doc_still_says_what_it_belongs_to():
    description = tools()["experiment.driver.get_current_pressure"].description
    assert description.startswith("get_current_pressure (experiment.driver:")


def test_an_upload_takes_its_body_as_text_or_base64():
    schema = tools()["experiment.driver.attach_measurement_file"].input_schema
    assert {"measurement_id", "file_name", "content_base64", "content_text"} <= set(schema["properties"])

    from lumi.contracts.experiment import EXPERIMENT
    op = EXPERIMENT.capabilities[0].op("attach_measurement_file")
    fields, body = split_body(op, {"measurement_id": 3, "file_name": "a.csv", "content_text": "t,R\n1,2\n"})
    assert fields == {"measurement_id": 3, "file_name": "a.csv"}
    assert body == b"t,R\n1,2\n"

    raw = bytes(range(256))
    _, body = split_body(op, {"measurement_id": 3, "file_name": "a.bin",
                              "content_base64": base64.b64encode(raw).decode()})
    assert body == raw

    for bad in ({}, {"content_text": "x", "content_base64": "eA=="}, {"content_base64": "not base64!"}):
        with pytest.raises(ValueError):
            split_body(op, {"measurement_id": 3, "file_name": "a", **bad})


def test_a_small_answer_is_sent_whole():
    from lumi.contracts.payloads.storage import RecordingInfo

    info = RecordingInfo(name="r", size_bytes=1, modified=0.0, frame_times=[0.0, 1.0])
    assert json.loads(render_json(info)) == info.model_dump(mode="json")


def test_an_answer_over_the_limit_shortens_its_lists_and_says_so():
    from lumi.contracts.payloads.storage import RecordingInfo

    times = [float(i) for i in range(20_000)]
    info = RecordingInfo(name="r", size_bytes=1, modified=0.0, frame_times=times, log_columns=["T", "P"])

    text = render_json(info)

    assert len(text) < MAX_TEXT_CHARS + 1000
    note, body = text.split("\n", 1)
    assert "20,000" not in note and "over the" in note and "max_points" in note
    data = json.loads(body)
    assert data["name"] == "r"
    assert data["log_columns"] == ["T", "P"]  # short lists untouched
    elided = data["frame_times"]["elided_list"]
    assert elided["length"] == 20_000
    assert elided["first"][0] == 0.0 and elided["last"][-1] == 19_999.0


def test_a_text_file_comes_back_as_text():
    content, note = binary_content(b"t,R\n1,2\n", "raw")
    assert content[0].type == "text" and content[0].text == "t,R\n1,2\n"
    assert "8 bytes of text" in note

    content, note = binary_content(b"x" * 100, "raw", text_budget=10)
    assert content[0].text == "x" * 10
    assert "cut" in note


class FakeClient:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def call(self, op_name, request=None, payload=None, *, actor=None):
        self.calls.append((op_name, request, payload, actor))
        return self.reply


def serve(name, reply) -> tuple[LumiMCPServer, FakeClient]:
    server = LumiMCPServer(host="nowhere")
    client = FakeClient(reply)
    for contract, cap, op in exposed_ops():
        if f"{contract.name}.{cap.name}.{op.name}" == name:
            server._tools[name] = (contract, cap, op, client)
    return server, client


async def test_a_call_is_credited_to_the_agent_and_carries_its_body():
    from lumi.contracts.payloads.experiment import MeasurementFileInfo

    reply = MeasurementFileInfo(file_id=1, measurement_id=3, file_name="a.csv",
                                media_type="text/csv", size_bytes=8, sha256="0")
    server, client = serve("experiment.driver.attach_measurement_file", reply)

    result = await server._on_call_tool(None, types.CallToolRequestParams(
        name="experiment.driver.attach_measurement_file",
        arguments={"measurement_id": 3, "file_name": "a.csv", "content_text": "t,R\n1,2\n"},
    ))

    assert not result.is_error
    (op_name, request, payload, actor), = client.calls
    assert op_name == "attach_measurement_file"
    assert request.measurement_id == 3
    assert payload == b"t,R\n1,2\n"
    # stdio: no token, so the journal says an agent did it rather than nobody.
    assert actor == "mcp"


async def test_a_simulated_pattern_comes_back_as_a_picture():
    from lumi.contracts.payloads.simulation import RheedSimMeta

    meta = RheedSimMeta.model_construct(energy_kev=25.0, spots=[])
    server, _ = serve("simulation.rheed_sim.simulate_rheed", (meta, np.eye(64, dtype=np.float32)))

    result = await server._on_call_tool(None, types.CallToolRequestParams(
        name="simulation.rheed_sim.simulate_rheed", arguments={"structure": {"name": "SrTiO3"}},
    ))

    assert not result.is_error
    assert [c.type for c in result.content] == ["image", "text"]
    assert "float32" in result.content[1].text


async def test_a_snapshot_comes_back_as_a_picture():
    from lumi.contracts.payloads.experiment import SnapshotInfo

    info = SnapshotInfo(snapshot_id=1, camera="rheed", stage="depo_end", width=8, height=8,
                        dtype="uint16", raw_bytes=10, jpeg_bytes=4)
    server, _ = serve("experiment.driver.snapshot_jpeg", (info, b"\xff\xd8\xff\xe0jpeg"))

    result = await server._on_call_tool(None, types.CallToolRequestParams(
        name="experiment.driver.snapshot_jpeg", arguments={"snapshot_id": 1},
    ))

    assert not result.is_error
    assert result.content[0].type == "image"
    assert tools()["experiment.driver.snapshot_jpeg"].annotations.read_only_hint is True
    assert tools()["experiment.driver.take_snapshot"].annotations.read_only_hint is False


def test_the_chamber_driver_is_exposed_by_default_and_hidden_under_legacy_mi_mode():
    default = {f"{c.name}.{cap.name}.{op.name}" for c, cap, op in exposed_ops()}
    legacy = {f"{c.name}.{cap.name}.{op.name}" for c, cap, op in exposed_ops(use_legacy_mi_mode=True)}
    assert {"chamber.pld.chamber_state", "chamber.pld.select_target", "chamber.pld.laser_on"} <= default
    assert not {t for t in legacy if t.startswith("chamber.pld.")}
    assert default - legacy == {t for t in default if t.startswith("chamber.pld.")}
    # Control can be taken (never by force, see below) and handed back; not the motor
    # lock or raw MI scripts.
    assert {"chamber.pld.acquire_control", "chamber.pld.release_control"} <= default
    for hidden in ("set_motor_free", "start_logging"):
        assert f"chamber.pld.{hidden}" not in default
    assert not {t for t in default | legacy if t.startswith("chamber.mi_mode.")}


def test_the_fiducial_markers_can_be_read_but_not_changed():
    fiducial = {n.rpartition(".")[2]: t for n, t in tools().items() if n.startswith("chamber.fiducial.")}
    assert set(fiducial) == {"list_markers", "marker_stats", "marker_history", "list_roles"}
    assert all(t.annotations.read_only_hint is True for t in fiducial.values())


def test_chamber_state_is_read_only_and_operations_are_not():
    available = tools()
    assert available["chamber.pld.chamber_state"].annotations.read_only_hint is True
    assert available["chamber.pld.fire_laser"].annotations.read_only_hint is False


async def test_the_agent_takes_chamber_control_only_when_nobody_holds_it():
    """Taking control from the REA GUI by force is a person's; the agent may take it
    when free and must be able to hand it back (ITO-YSZ-01, 2026-12-09)."""
    from lumi.contracts.payloads.pld import PldControlReply

    reply = PldControlReply(granted=True, controller="lumi-pascal", message="")
    server, client = serve("chamber.pld.acquire_control", reply)
    name = "chamber.pld.acquire_control"

    refused = await server._on_call_tool(None, types.CallToolRequestParams(
        name=name, arguments={"force": True}))
    assert refused.is_error and "force=True is a person's call" in refused.content[0].text
    assert client.calls == []  # never sent

    taken = await server._on_call_tool(None, types.CallToolRequestParams(name=name, arguments={}))
    assert not taken.is_error
    (op_name, request, _, _), = client.calls
    assert op_name == "acquire_control" and request.force is False

    server, client = serve("chamber.pld.release_control", reply)
    released = await server._on_call_tool(None, types.CallToolRequestParams(
        name="chamber.pld.release_control", arguments={}))
    assert not released.is_error and client.calls[0][0] == "release_control"


class FakePld:
    """chamber.pld for LabAlerts: a RHEED state, MFC1 and an event list."""

    def __init__(self, events=(), mfc1=(None, None), **rheed):
        from lumi.contracts.payloads.pld import PldEvent, PldGas

        self.gas = PldGas(mfc1_setpoint=mfc1[0], mfc1_flow=mfc1[1])

        base = dict(present=True, link_ok=True, filament_on=True, filament_readback_ma=1850.0,
                    hv_on=True, hv_set_kv=25.0, hv_readback_kv=25.0, emission_ua=12.0, last_alert="")
        self.rheed = {**base, **rheed}
        self.events = [PldEvent(time=t, kind=k, message=m) for t, k, m in events]
        self.calls = 0

    async def call(self, op_name, request=None, payload=None, *, actor=None):
        from lumi.contracts.payloads.pld import PldChamberState, PldEventList, PldRheed

        self.calls += 1
        if op_name == "recent_events":
            return PldEventList(events=self.events)
        return PldChamberState.model_construct(rheed=PldRheed(**self.rheed), gas=self.gas)


LOST = "13:01:51 HV lost (read-back 3.00 kV, set 25.00 kV)"


async def alerted(pld, name="chamber.pld.set_sample_position", reply=None, arguments=None):
    from lumi.contracts.payloads.pld import PldReply
    from lumi.mcp.alerts import LabAlerts

    server, _ = serve(name, reply or PldReply(ok=True, message="Sample move done"))
    server._alerts = LabAlerts(pld)
    return await server._on_call_tool(None, types.CallToolRequestParams(
        name=name, arguments=arguments or {"position": 300.0}))


async def test_every_result_leads_with_a_lost_rheed_hv_until_it_is_dealt_with():
    """2026-12-21: the HV dropped at 13:01:51 and ten minutes of ok results said nothing."""
    result = await alerted(FakePld(hv_on=False, hv_set_kv=0.0, hv_readback_kv=0.0, last_alert=LOST))
    assert not result.is_error
    assert result.content[0].text.startswith("LAB ALERT: RHEED HV lost (13:01:51")
    assert "Sample move done" in result.content[1].text

    # The camera too: the dark picture is the missing beam, not the sample.
    from lumi.contracts.payloads.pld import PldReply
    refused = await alerted(FakePld(hv_on=False, last_alert=LOST), name="chamber.pld.set_rheed_deflection",
                            reply=PldReply(ok=False, message="no"),
                            arguments={"x_ma": -51.0, "y_ma": 228.0})
    assert refused.content[0].text.startswith("LAB ALERT")

    # Switched off since (the person's rheed_all_off_gentle), or back on: no notice.
    off = await alerted(FakePld(hv_on=False, filament_on=False, last_alert=LOST))
    back = await alerted(FakePld(last_alert=LOST))
    assert [c.text[:9] for c in off.content + back.content] == ["{\"ok\":tru"] * 2


async def test_a_lost_hv_is_still_seen_after_a_later_alert_overwrites_last_alert():
    events = [(1.0, "rheed", "RHEED HV on, to 25.00 kV"),
              (2.0, "warning", "RHEED HV lost: read-back 3.00 kV with 25.00 kV set for 1 s"),
              (3.0, "rheed", "RHEED HV off")]
    quiet = "13:02:30 RHEED link quiet for 900 ms"
    result = await alerted(FakePld(events, hv_on=False, last_alert=quiet))
    text = result.content[0].text
    assert "read-back 3.00 kV with 25.00 kV" in text
    # When it was lost, so the agent can tell which of its readings to throw away.
    assert time.strftime("%H:%M:%S", time.localtime(2.0)) in text and "Discard" in text

    # The HV went on again after it (and off by hand since): that fault is over.
    later = [*events, (4.0, "rheed", "RHEED HV on, to 25.00 kV"), (5.0, "rheed", "RHEED HV off")]
    result = await alerted(FakePld(later, hv_on=False, last_alert=quiet))
    assert not result.content[0].text.startswith("LAB ALERT")
    joined = [*events, (4.0, "rheed", "RHEED filament on, to 1850 mA; HV on, to 25.00 kV"),
              (5.0, "rheed", "RHEED HV off")]
    # Nor when last_alert was never overwritten: pld-service does not clear it.
    for last_alert in (quiet, LOST):
        result = await alerted(FakePld(joined, hv_on=False, last_alert=last_alert))
        assert not result.content[0].text.startswith("LAB ALERT")


async def test_the_hv_reading_low_while_on_is_a_notice_before_the_watchdog_trips():
    result = await alerted(FakePld(hv_readback_kv=0.0))
    assert result.content[0].text.startswith("LAB ALERT: RHEED HV lost (HV read-back 0 kV")


NO_GAS = (2.0, "warning", "MFC1 flow is 0.02 sccm with 5.00 sccm set, for 10 s: check the gas supply "
                          "(cylinder, regulator, hand valves)")
GAS_BACK = (3.0, "pressure", "MFC1 flow follows its set point again: 4.98 of 5.00 sccm, after 63 s")


async def test_every_result_leads_with_mfc1_having_no_gas_until_it_flows():
    """2026-12-23: 18 minutes without gas, then a burst that tripped TCG1."""
    result = await alerted(FakePld([NO_GAS], mfc1=(5.0, 0.02)))
    text = result.content[0].text
    assert text.startswith("LAB ALERT: MFC1 has no gas") and "now 0.02 of 5.00 sccm" in text
    assert time.strftime("%H:%M:%S", time.localtime(2.0)) in text
    assert "Sample move done" in result.content[1].text

    for quiet in (
        FakePld([NO_GAS, GAS_BACK], mfc1=(5.0, 4.98)),  # it came back
        FakePld([NO_GAS, GAS_BACK], mfc1=(9.0, 2.0)),   # back, and a new set point on its way
        FakePld([NO_GAS], mfc1=(0.0, 0.0)),             # switched off: the service says nothing
        FakePld([], mfc1=(5.0, 0.02)),                  # low, but not for the service's 10 s
        FakePld([NO_GAS]),                              # MFC1 not read
    ):
        assert not (await alerted(quiet)).content[0].text.startswith("LAB ALERT")

    # Gone again after it came back, and the gun's fault beside it.
    again = [NO_GAS, GAS_BACK, (4.0, *NO_GAS[1:])]
    both = await alerted(FakePld(again, mfc1=(5.0, 0.0), hv_on=False, last_alert=LOST))
    assert [c.text[:21] for c in both.content[:2]] == ["LAB ALERT: RHEED HV l", "LAB ALERT: MFC1 has n"]


async def test_a_quiet_or_absent_chamber_never_holds_up_a_call():
    import lumi.mcp.alerts as alerts

    class Dead:
        async def call(self, *a, **k):
            raise TimeoutError("chamber.pld did not answer")

    assert not (await alerted(Dead())).content[0].text.startswith("LAB ALERT")

    pld = FakePld(present=False, hv_on=False, last_alert=LOST)
    assert not (await alerted(pld)).content[0].text.startswith("LAB ALERT")

    # One look serves the calls within TTL_S.
    pld = FakePld()
    lab = alerts.LabAlerts(pld)
    await lab.notices(), await lab.notices()
    assert pld.calls == 1
