"""MCP server: the lab's contract ops as tools for an LLM agent.

Generic, not hand-written per op: one Tool per (contract, capability, op), with the
op's own Pydantic request model supplying the tool's input schema directly
(`op.request.model_json_schema()`) -- a new op added to an exposed capability shows
up as a tool with no code change here, the same guarantee `lumi-codegen --check`
already enforces for the Python/TS clients. This mirrors `lumi.api.bridge.BusProxy`'s
"resolve target + call by name" dispatch, just MCP-framed instead of websocket-framed.

Three jobs, and the tools for each:

  drive a growth    every `experiment` op, plus the live RHEED camera and its
                    integration boxes, the chamber log and webcam, the chamber
                    driver's own operations (chamber.pld: pld-service, which
                    enforces the chamber's safety rules itself -- the excimer is
                    only reachable here), and who is on the bus (system.registry)
  read the history  growth.db through the experiment node's list_*/get_* ops, and
                    the recordings themselves through `storage.archive` -- frames,
                    RHEED oscillation traces, the chamber log each file carries
  simulate          `simulation.rheed_sim`: structures, spot positions, patterns

Deliberately narrower than the browser bridge's fully generic REGISTRY iteration.
Beyond `experiment`, each capability -- and on some, each op -- is named in
EXPOSED, so adding an op to, say, chamber.mi_mode does NOT silently hand the agent
raw script execution, and system.supervisor's spawn/kill are never reachable. An LLM
agent operating real lab equipment is a more dangerous surface than a browser
viewer behind a role check.

The chamber driver: pld-service by default. `--use-legacy-mi-mode` (for a lab whose
chamber and experiment nodes run the same flag) leaves chamber.pld out, since every op
on it is refused then; the experiment ops drive MI mode instead. Raw MI scripts are not
exposed either way.

Note `chamber.camera` and `rheed.camera` are not read-only -- they include
`update_camera_config`. Every tool carries a read-only hint from
`lumi.contracts.policy`, the same classification the broker enforces, so an MCP
host can auto-approve the reads and ask before anything else.
"""

from __future__ import annotations

import base64
import binascii
import copy
import difflib
import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from aio_pika import ExchangeType, connect_robust
from aio_pika.abc import AbstractChannel, AbstractConnection
from mcp import types
from mcp.server import Server
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.routing import Route

from lumi.api.db import UserStore
from lumi.base.mq.client import CapabilityClient, RemoteError
from lumi.config import settings
from lumi.contracts import Codec, policy
from lumi.contracts.chamber import CHAMBER
from lumi.contracts.experiment import EXPERIMENT
from lumi.contracts.payloads.experiment import SnapshotId
from lumi.contracts.rheed import RHEED
from lumi.contracts.simulation import SIMULATION
from lumi.contracts.spec import Capability, EquipmentContract, Op
from lumi.contracts.storage import STORAGE_NODE
from lumi.contracts.system import SYSTEM
from lumi.mcp.alerts import LabAlerts
from lumi.mcp.auth import REQUIRED_SCOPE, ROLE_SCOPES, LumiTokenVerifier
from lumi.mcp.frames import binary_content
from lumi.mcp.oauth import LOGIN_PATH, LumiAuthorizationServer
from lumi.mcp.store import OAuthStore
from lumi.mcp.uploads import TTL_S, UPLOAD_PATH, UploadLinks

log = logging.getLogger(__name__)

#: (contract, {capability: ops to expose, None = all of them}) -- a None in place of
#: the dict means every capability on that contract. Only EXPERIMENT gets that.
EXPOSED: tuple[tuple[EquipmentContract, dict[str, frozenset[str] | None] | None], ...] = (
    (EXPERIMENT, None),
    # The recordings, read back. Not `storage.storage`: the experiment node's
    # start_storage/end_storage already start and stop a recording, and tie it to
    # the growth record, which a bare start_recording would not.
    (STORAGE_NODE, {"archive": None}),
    (SIMULATION, {"rheed_sim": None}),
    # The boxes and their live intensity -- the oscillations a deposition is watched
    # by. Read-only here: an agent draws its own boxes with experiment.driver's
    # add_rheed_box / remove_rheed_box, which give them ids of their own (never the
    # operator's) and refuse a removal mid-recording.
    (RHEED, {"camera": None, "integrator": frozenset({"bboxes", "cache"})}),
    # The driver's operations are whole actions the service vets itself (interlocks,
    # limits, read-only hardware), unlike an MI script. Control ownership only without
    # force (see REFUSED_ARGUMENTS): taking it from the REA GUI would lock the operator
    # out, but the agent must be able to hand it back at the end of a session, or the GUI
    # needs a forced takeover (ITO-YSZ-01, 2026-12-09). Not set_motor_free (releasing the holding lock leaves every axis back-driveable),
    # not the growth log, which experiment.start_mi_logging already drives, and not
    # the load lock or the pumps (auto_vent, auto_vac, cancel_load_lock, set_pump):
    # venting and pumping down are a person's, with the hatch and GV1 in front of them.
    # The fiducial markers read-only: they are the reference the holder and the beam are
    # checked against, so drawing, moving and tagging them stays a person's, in the Deck.
    (CHAMBER, {"log": None, "camera": None, "fiducial": frozenset({
        "list_markers", "marker_stats", "marker_history", "list_roles",
    }), "pld": frozenset({
        "chamber_state", "get_settings", "recent_events", "recent_activity",
        "acquire_control", "release_control", "set_valve", "select_target",
        "set_mask_position", "set_sample_position", "zero_sample", "set_rheed_gun_x", "home_axis",
        "set_target_spin", "set_target_twist", "set_target_auto_motion",
        # The master motor stop, as stop_fire: anyone may stop. Not reset_motors: a stop
        # is a person's (or the agent's own) alarm, and undoing it is the person's call.
        "stop_motors",
        # The bypass-valve stepper: only its stop. Moving it changes the chamber's pumping,
        # and no one has run it on hardware yet (REA 98af5c6, 2026-11-19).
        "bypass_stop",
        "set_heater_key", "set_heater_start", "set_heater_threshold",
        "set_heating_current", "set_heater_current_limits", "set_temperature",
        "set_temperature_control", "set_sample_shutter", "fire_laser", "stop_fire", "set_mfc_flow",
        "set_pressure_setpoint", "set_pressure_control", "set_pressure_flow_limits",
        "tune_pressure", "set_ion_gauge", "tune_heater", "take_laser_control", "laser_on",
        "laser_standby", "laser_off", "set_laser_mode", "set_laser_hv", "set_laser_energy",
        "release_laser",
        # The RHEED gun: every on, set point and off ramps (see chamber.pld); focus and
        # X/Y deflection for aligning the beam.
        "rheed_filament_on", "rheed_filament_off", "rheed_hv_on", "rheed_hv_off",
        "set_rheed_filament", "set_rheed_hv", "set_rheed_focus", "set_rheed_deflection",
        "rheed_all_off_gentle", "rheed_all_off",
    })}),
    # Which nodes are up, so "the call timed out" can become "the storage node is
    # not running". Not wait_for: it blocks for its own timeout, longer than a call's.
    (SYSTEM, {"registry": frozenset({"list_nodes", "get_node"})}),
)

#: Argument values an agent may not send, by (contract, capability, op): {field: value}.
#: The op is open to the agent, the value is a person's.
REFUSED_ARGUMENTS: dict[tuple[str, str, str], dict[str, Any]] = {
    # Only when nobody holds control: a forced takeover is a person's, from the Deck.
    ("chamber", "pld", "acquire_control"): {"force": True},
}

#: Seconds to wait for an answer, where the default 10 s is too short: a simulated
#: pattern on a large screen, or a frame out of a multi-gigabyte recording.
CALL_TIMEOUT_S: dict[str, float] = {"simulation": 60.0, "storage": 30.0}

#: The largest JSON answer sent as it is, in characters. Hosts cap what one tool
#: result may put in the context (Claude Code's default is 25k tokens), and a
#: recording's frame_times or a 4000-point trace is well past that. Over it, long
#: lists are shortened and the reply says so -- see `_compact`.
MAX_TEXT_CHARS = 40_000

#: What a tool for an upload op (a Codec.RAW request, e.g. attach_measurement_file)
#: takes for the body, beside the op's own fields. Exactly one is required.
_BODY_FIELDS = {
    "content_text": {"type": "string", "description": "The file's contents as UTF-8 text, "
                     "for a small text file (CSV, a write-up)."},
    "content_snapshot_id": {"type": "integer", "description": "A stored snapshot's JPEG "
                            "(take_snapshot, list_snapshots): a camera image, copied on the "
                            "server. Name the file .jpg."},
    "upload_link": {"type": "boolean", "description": "true: nothing is attached yet; the answer "
                    "is a one-time URL to send a local file to with curl. For any image or "
                    "other binary file, and any text over ~10 KB."},
    "content_base64": {"type": "string", "description": "The file's bytes, base64-encoded. Only for "
                       "a few KB: use upload_link for anything larger."},
}


#: Capabilities left out under --use-legacy-mi-mode: the chamber node refuses every op.
LEGACY_MI_MODE_HIDDEN = frozenset({"chamber.pld"})


def exposed_ops(*, use_legacy_mi_mode: bool = False) -> Iterator[tuple[EquipmentContract, Capability, Op]]:
    """Every op in EXPOSED that a tool can carry."""
    for contract, caps in EXPOSED:
        for cap in contract.capabilities:
            if caps is not None and cap.name not in caps:
                continue
            if use_legacy_mi_mode and f"{contract.name}.{cap.name}" in LEGACY_MI_MODE_HIDDEN:
                continue
            ops = None if caps is None else caps[cap.name]
            for op in cap.ops:
                if ops is None or op.name in ops:
                    yield contract, cap, op


def _tool_name(contract: str, cap: str, op: str) -> str:
    return f"{contract}.{cap}.{op}"


def tool_schema(op: Op) -> dict[str, Any]:
    """The op's request schema; for an upload, with the body fields added."""
    schema = op.request.model_json_schema()
    if op.request_codec is Codec.JSON:
        return schema
    schema = copy.deepcopy(schema)
    schema.setdefault("properties", {}).update(_BODY_FIELDS)
    return schema


def tool_for(contract: EquipmentContract, cap: Capability, op: Op) -> types.Tool:
    read_only = policy.effect(op) is policy.Effect.READ
    # Many experiment ops carry no doc of their own; the capability's first
    # sentence at least says what they belong to.
    description = op.doc or f"{op.name} ({contract.name}.{cap.name}: {cap.doc.split('. ')[0]})"
    return types.Tool(
        name=_tool_name(contract.name, cap.name, op.name),
        description=description,
        input_schema=tool_schema(op),
        annotations=types.ToolAnnotations(read_only_hint=read_only),
    )


@dataclass(frozen=True)
class SnapshotBody:
    """The upload body is this snapshot's JPEG."""

    snapshot_id: int


class LinkBody:
    """The upload body comes later, to a one-time link (lumi.mcp.uploads)."""


def split_body(
    op: Op, arguments: dict[str, Any]
) -> tuple[dict[str, Any], bytes | SnapshotBody | LinkBody | None]:
    """`(the op's own fields, the upload body or where it comes from)` from a tool
    call's arguments."""
    if op.request_codec is Codec.JSON:
        return arguments, None
    fields = dict(arguments)
    b64, text = fields.pop("content_base64", None), fields.pop("content_text", None)
    snapshot_id, link = fields.pop("content_snapshot_id", None), fields.pop("upload_link", None) or None
    if sum(x is not None for x in (b64, text, snapshot_id, link)) != 1:
        raise ValueError(f"give exactly one of {', '.join(_BODY_FIELDS)}")
    if link is not None:
        return fields, LinkBody()
    if snapshot_id is not None:
        return fields, SnapshotBody(SnapshotId(snapshot_id=snapshot_id).snapshot_id)
    if text is not None:
        return fields, text.encode("utf-8")
    try:
        return fields, base64.b64decode(b64, validate=True)
    except binascii.Error as exc:
        raise ValueError(f"content_base64 is not valid base64: {exc}") from None


def render_json(model: BaseModel, *, budget: int = MAX_TEXT_CHARS) -> str:
    """The model as JSON, whole if it fits in `budget` characters, else compacted."""
    text = model.model_dump_json()
    if len(text) <= budget:
        return text
    data = model.model_dump(mode="json")
    for keep in (200, 50, 12, 4):
        compact = json.dumps(_compact(data, keep), separators=(",", ":"))
        if len(compact) <= budget:
            break
    note = (
        f"[This answer was {len(text):,} characters, over the {budget:,} a tool result "
        f"may use, so every list longer than {keep} items is shown as "
        f'{{"elided_list": {{"length", "first", "last"}}}}. Ask for less to get it whole: '
        "max_points, since/until, limit/offset, or naming the ids you want.]\n"
    )
    if len(compact) > budget:
        note += f"[Still over at {keep} items per list, so cut at {budget:,} characters.]\n"
    return note + compact[:budget]


def _compact(value: Any, keep: int) -> Any:
    if isinstance(value, dict):
        return {k: _compact(v, keep) for k, v in value.items()}
    if isinstance(value, list):
        if len(value) <= keep:
            return [_compact(v, keep) for v in value]
        head = max(1, keep // 2)
        tail = max(1, keep - head - 1) if keep > 2 else 1
        return {"elided_list": {
            "length": len(value),
            "first": [_compact(v, keep) for v in value[:head]],
            "last": [_compact(v, keep) for v in value[-tail:]],
        }}
    return value


class LumiMCPServer:
    """Owns the AMQP connection and the `mcp.server.Server` instance. `connect()`
    must run before `server` can answer anything -- tools are only known once the
    capability clients exist."""

    def __init__(self, *, host: str | None = None, user: str = "guest", password: str = "guest",
                 use_legacy_mi_mode: bool = False) -> None:
        self.host = host or settings.rabbitmq.host
        self.use_legacy_mi_mode = use_legacy_mi_mode
        self.user = user
        self.password = password

        self._connection: AbstractConnection | None = None
        self._channel: AbstractChannel | None = None
        self._clients: dict[str, CapabilityClient] = {}
        # tool name -> (contract, capability, op, the client that serves it)
        self._tools: dict[str, tuple[EquipmentContract, Capability, Op, CapabilityClient]] = {}
        # Only created for the HTTP transport (build_http_app) -- stdio needs no auth.
        self._user_store: UserStore | None = None
        self._oauth_store: OAuthStore | None = None
        # Only under the HTTP transport too: a link needs a server to send the file to.
        self._uploads: UploadLinks | None = None
        # Faults put in front of every result (see lumi.mcp.alerts); None without chamber.pld.
        self._alerts: LabAlerts | None = None

        self.server: Server = Server(
            "lumi",
            version="1.1",
            instructions=INSTRUCTIONS,
            on_list_tools=self._on_list_tools,
            on_call_tool=self._on_call_tool,
        )

    async def connect(self) -> None:
        self._connection = await connect_robust(f"amqp://{self.user}:{self.password}@{self.host}/")
        self._channel = await self._connection.channel()

        exchanges: dict[str, Any] = {}
        for contract, cap, op in exposed_ops(use_legacy_mi_mode=self.use_legacy_mi_mode):
            key = f"{contract.name}.{cap.name}"
            client = self._clients.get(key)
            if client is None:
                if contract.exchange not in exchanges:
                    exchanges[contract.exchange] = await self._channel.declare_exchange(
                        contract.exchange, ExchangeType(contract.exchange_type), durable=True
                    )
                client = CapabilityClient(
                    cap, contract.name, channel=self._channel, exchange=exchanges[contract.exchange],
                    timeout=CALL_TIMEOUT_S.get(contract.name, 10.0),
                )
                await client.start()
                self._clients[key] = client
            self._tools[_tool_name(contract.name, cap.name, op.name)] = (contract, cap, op, client)
        if "chamber.pld" in self._clients:
            self._alerts = LabAlerts(self._clients["chamber.pld"])

        log.info("mcp server connected; %d tools from %s", len(self._tools), ", ".join(self._clients))

    async def build_http_app(
        self, *, bind_host: str = "127.0.0.1", public_url: str | None = None, oauth: bool = True
    ) -> Starlette:
        """The Starlette app for the streamable-HTTP transport, with bearer-token
        auth wired to the same JWT/user store the browser bridge uses. Always
        requires a valid operator-or-admin token -- unlike the browser side, this
        is not gated by settings.auth.enabled, since the whole point of this
        transport is letting a remote agent reach real equipment control. TLS is
        not this app's job: the uvicorn serving it terminates it (lumi.tls).

        With `oauth` on (the default) it is also its own authorization server: an
        unauthenticated client is told where to log in and walks the browser flow
        in `lumi.mcp.oauth`, instead of needing a token minted out of band. Both
        routes end at the same JWT, so `LumiTokenVerifier` below is unchanged and
        a hand-minted token keeps working.

        `public_url` is the address clients reach this server on, and it has to be
        the *external* one -- it is published as the OAuth issuer and baked into
        every URL a client is redirected to, so behind a TLS proxy it is the
        proxy's https:// address, not this process's bind address.
        """
        self._user_store = UserStore()
        await self._user_store.connect()
        verifier = LumiTokenVerifier(self._user_store)
        base = (public_url or f"http://{bind_host}:8100").rstrip("/")
        self._uploads = UploadLinks(base, self._user_store)
        # Outside the bearer-token check, as the login page is: the link is the credential.
        upload_route = Route(f"{UPLOAD_PATH}/{{token}}", endpoint=self._uploads.handle,
                             methods=["PUT", "POST"])

        if not oauth:
            auth_settings = AuthSettings(
                # Not a real OAuth issuer -- we verify pre-issued JWTs from lumi's own
                # login (POST /auth/login), and there is no authorization server here to
                # name. This is only required by AuthSettings' schema; with no
                # auth_server_provider and no resource_server_url, nothing advertises it.
                issuer_url="https://lumi.internal/",
                resource_server_url=None,
                required_scopes=[REQUIRED_SCOPE],
            )
            return self.server.streamable_http_app(
                host=bind_host, auth=auth_settings, token_verifier=verifier,
                custom_starlette_routes=[upload_route],
            )

        self._oauth_store = OAuthStore()
        await self._oauth_store.connect()
        provider = LumiAuthorizationServer(user_store=self._user_store, store=self._oauth_store)

        auth_settings = AuthSettings(
            # This server is both the resource server and the authorization server,
            # so both URLs are its own. The issuer is compared as an exact string by
            # RFC 8414 clients -- if a client reports an issuer mismatch, --public-url
            # does not match the address it actually used.
            issuer_url=base,
            resource_server_url=f"{base}/mcp",
            required_scopes=[REQUIRED_SCOPE],
            client_registration_options=ClientRegistrationOptions(
                # MCP hosts register themselves; there is no console here to hand out
                # client ids in advance. Registration alone grants nothing -- a token
                # still requires somebody to log in, and carries their role, not the
                # client's.
                enabled=True,
                valid_scopes=list(ROLE_SCOPES["admin"]),
                default_scopes=[REQUIRED_SCOPE],
            ),
            # Revoking drops the refresh token, which stops silent renewal. The access
            # token is a stateless JWT and expires on its own; see oauth.revoke_token.
            revocation_options=RevocationOptions(enabled=True),
        )
        return self.server.streamable_http_app(
            host=bind_host,
            auth=auth_settings,
            token_verifier=verifier,
            auth_server_provider=provider,
            custom_starlette_routes=[
                Route(LOGIN_PATH, endpoint=provider.handle_login, methods=["GET", "POST"]),
                upload_route,
            ],
        )

    async def close(self) -> None:
        for client in self._clients.values():
            await client.stop()
        if self._channel is not None and not self._channel.is_closed:
            await self._channel.close()
        if self._connection is not None and not self._connection.is_closed:
            await self._connection.close()
        if self._user_store is not None:
            await self._user_store.close()
        if self._oauth_store is not None:
            await self._oauth_store.close()

    # --- MCP handlers --------------------------------------------------------

    async def _on_list_tools(self, ctx, params) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[tool_for(contract, cap, op) for contract, cap, op, _ in self._tools.values()]
        )

    async def _on_call_tool(self, ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
        result = await self._call_tool(params)
        if self._alerts is not None and (notices := await self._alerts.notices()):
            result.content = [types.TextContent(type="text", text=n) for n in notices] + result.content
        return result

    async def _call_tool(self, params: types.CallToolRequestParams) -> types.CallToolResult:
        entry = self._tools.get(params.name)
        if entry is None:
            near = difflib.get_close_matches(params.name, self._tools, n=5, cutoff=0.5)
            return _error(f"unknown tool {params.name!r}" + (f"; did you mean {near}?" if near else ""))
        contract, cap, op, client = entry

        # Populated only under the HTTP transport (see build_http_app); stdio is a
        # local subprocess only you can spawn, same trust level as today's no-auth
        # server. RequireAuthMiddleware already demands REQUIRED_SCOPE before a
        # request reaches here, so this is defense-in-depth consistency with how
        # the browser bridge enforces the same predicate, not the only gate.
        access_token = get_access_token()
        actor, user, role = "mcp", None, None
        if access_token is not None:
            claims = access_token.claims or {}
            role = claims.get("role")
            routing_key = cap.keys(contract.name).request(op.name)
            if role is None or not policy.permits(role, contract.exchange, routing_key):
                return _error(f"role {role!r} may not call {params.name!r}")
            # From the verified token, never from the arguments: the step journal
            # credits whoever this is with what the agent does.
            user = claims.get("user") or access_token.client_id
            actor = f"mcp:{user}"

        try:
            fields, body = split_body(op, params.arguments or {})
            req = op.request.model_validate(fields)
            for field, value in REFUSED_ARGUMENTS.get((contract.name, cap.name, op.name), {}).items():
                if getattr(req, field, None) == value:
                    return _error(f"{params.name}: {field}={value!r} is a person's call, not the "
                                  "agent's; ask the person (the Deck can do it)")
            if isinstance(body, LinkBody):
                if self._uploads is None:
                    return _error("upload_link needs the HTTP transport; over stdio use content_text, "
                                  "content_snapshot_id or content_base64")
                url = self._uploads.issue(tool=params.name, op_name=op.name, request=req, client=client,
                                          actor=actor, user=user, role=role)
                return _text(f"Nothing is attached yet. Send the file within {TTL_S / 60:.0f} minutes, once:\n"
                             f'curl -sS -T "FILE" "{url}"\n'
                             "Use -T, not -F or -d (they change the bytes). The answer is JSON: ok, and "
                             "the stored file with its size_bytes and sha256, to compare with your file.")
            if isinstance(body, SnapshotBody):
                body = await self._snapshot_jpeg(body.snapshot_id, actor)
            result = await client.call(op.name, req, body, actor=actor)
        except RemoteError as exc:
            return _error(str(exc))
        except Exception as exc:
            log.exception("tool %s failed", params.name)
            return _error(f"{type(exc).__name__}: {exc}")

        # A binary-codec op answers `(headers, body)`: the model describes the frame
        # and the pixels are the body. Returning only `result[0]` -- which is what this
        # did -- meant `rheed.camera.image` handed the agent a shape and a dtype and
        # threw the image away, and nothing in the reply said a body had existed.
        if isinstance(result, tuple):
            model, payload = result
            content, note = binary_content(payload, str(op.response_codec), text_budget=MAX_TEXT_CHARS)
            return types.CallToolResult(
                content=[*content, types.TextContent(type="text", text=f"{note}\n{render_json(model)}")]
            )
        return _text(render_json(result))

    async def _snapshot_jpeg(self, snapshot_id: int, actor: str) -> bytes:
        *_, client = self._tools["experiment.driver.snapshot_jpeg"]
        _, jpeg = await client.call("snapshot_jpeg", SnapshotId(snapshot_id=snapshot_id), actor=actor)
        return bytes(jpeg)


def _text(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)])


def _error(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=True)


INSTRUCTIONS = """\
Tools for a PLD/RHEED lab, named contract.capability.op. Three jobs:

Driving a growth -- experiment.driver.*. Long-running ops (to_temperature, cool_down,
perform_preablation, perform_deposition, anneal, auto_align_center_mask) return at once
with a task_id; poll experiment.driver.get_current_log (or the driver's state) until
current_task clears before assuming the step finished, and then check it succeeded --
read the temperature or pressure back rather than trusting that it cleared. Ops that need
a human to act or read something physical (laser pulse energy, mask alignment, RHEED gain, a
per-pixel visual check) return with pending_confirmation set; resolve it with the matching
confirm_*/resolve_* tool (or the generic `confirm` for a plain proceed-gate) before
continuing.
Laser pulse energy: once a day, before the first deposition, run the laser test
(begin_laser_test: the excimer at 21 kV into the meter at Clear; the person says yes and
you fire_laser_test, or they fire it themselves; then confirm_laser_test with the meter's
average). begin_set_laser_power then sets the excimer from that day's meter/source ratio
with no meter reading; it is refused when there was no test today.
Pre-ablation is set per target material: list_target_preablation. For a material with
none set, ask the person how many pulses (0 = never) and set_target_preablation before
perform_preablation; then leave num_pulse out and the set amount is used. Give num_pulse
only when the person asks for a different amount.
Sequences: a step list pld-service runs by itself (a wedge, a combinatorial routine):
save_sequence, then a person reviews that exact version once and approves it in the Deck
(you cannot approve: show them get_sequence's steps and ask). An approved version then
runs without anyone: run_sequence(name, version, content_hash), followed through `sequence`
in the driver state; pause/resume/cancel_sequence; stop_deposition cancels it. Give it
record={project_name} so a recording covers the run. It needs the substrate and project
loaded (no_sample=true only for a rehearsal) and records the layers it grows itself (one
growth record per layer, linked to the version): no finish_experiment_record. Energy steps
are meter_energy {mj} (set from today's laser test). Never edit an approved list to change
what it does without telling the person: the edit is a new version that needs approval again.
Temperatures are the back pyrometer's, and only comparable at the same emissivity:
each growth records it (pyrometer_emissivity; 0.65 before experiment 23, 0.262 since, when
the old scale read far low -- 650 then was about 794 now). Say so when comparing across it.
rheed.camera.image and chamber.camera.image show the live pictures;
rheed.integrator.cache is the live intensity of each box (the growth oscillations; max_points
or since for less than its 1000 frames): the
operator's, drawn in the Deck, and yours, drawn with experiment.driver.add_rheed_box (ids
from 1000; draw them before start_storage); chamber.log.log the latest chamber readings. chamber.pld.* is the chamber
driver itself (pld-service): chamber_state for everything it reads (read_only=true means
the service was started on hardware without operations allowed, and every operation will
be refused), and one tool per operation -- valves, motion, heater, gas, the excimer laser.
Valves are locked in pairs: open a turbo's fore valve (FV) before its main valve (MV) and
close the MV before the FV; on the load lock close MV3 and FV3 before opening RV3, and RV3
before opening FV3. A refused valve says which valve to move first.
The excimer takes settings only from the port its CM names: chamber_state's
excimer.control true means this PC has it, false means the second PC does and every laser
op (laser_off included) is refused. take_laser_control and release_laser are the only
calls that move it -- ask the person before either, since the second PC may be using the
laser. Chamber control (chamber_state.controller) is taken by any operation when nobody
holds it, as 'lumi-pascal'; acquire_control takes it the same way (never by force: that is
the person's, from the Deck). release_control hands it back: call it, and release_laser if
you took the laser, at the end of a session so the REA GUI can drive without a forced
takeover. A release lasts only until your next operation takes control again.
fire_laser does not check the excimer (it is still run by hand). To stop a deposition
when something goes wrong, call experiment.driver.stop_deposition: it ends the
perform_deposition/perform_preablation task as aborted and stops the laser.
experiment.driver.cancel_task ends any running task the same way; a ramp or anneal it ends
switches the PID off, leaving the heating LD at its present current.
The RHEED gun is chamber.pld's rheed_* ops, its state chamber_state's `rheed`. Every on,
set point and off ramps; check rheed.interlock, filament_open and link_ok before and after.
rheed_filament_on and rheed_hv_on with no value switch on at the 507 mA floor / 0 kV and
hold there: raise them with set_rheed_filament and set_rheed_hv. Switch the gun off with
rheed_all_off_gentle, which ramps HV and filament down and off and leaves focus and X/Y on
(the beam optics stay powered); rheed_all_off cuts everything, focus and X/Y too, at once and
is only for a fault. To align the beam, change set_rheed_focus or
set_rheed_deflection a few mA at a time within the rheed limits and look at the RHEED image
between steps.
A tool result that starts with "LAB ALERT" is a fault the chamber handled by itself (the
RHEED HV switched off, say): it comes first on every result while the fault lasts, whatever
tool you called. Stop work it affects, tell the person, and do not undo it on your own.
chamber.pld.recent_activity lists the chamber operations made through Lumi and who made
each one (your own calls show as mcp:<user>, the person's in the Deck under their name):
look there before assuming who changed something. Your chamber operations are shown to the
operator as you make them.
chamber.pld.stop_motors halts every axis at once (and the pulse train, and a running sequence)
for a move going wrong; it latches until a person resets it (reset_motors is theirs), and
the axes that were moving then need homing (state.motion.homing_needed). While
state.motion.motors_stopped is true, moves and fires are refused: tell the person, do not
work around it.
The bypass-valve stepper (state.bypass) is new and untested on hardware: you may only stop it
(chamber.pld.bypass_stop); leave moving it to the person.
chamber.pld.stop_fire stops only the pulse train, for a fire_laser of your own. A fire or
deposition cut short fails with "stopped by request" -- that is a person's or your own
abort: stop the run, do not fire again. Prefer the experiment.driver ops where one exists: they add
the growth bookkeeping and Lumi's own checks. A pld operation answers {ok, message};
ok=false is the service refusing, with the reason -- report it, do not retry around it.
system.registry.list_nodes
says which nodes are up -- a call that times out usually means its node is not.

Reading the history -- the growth database through experiment.driver: list_projects,
list_substrates, list_samples, get_sample, sample_history (every step a sample went
through), list_records, list_measurements (measurements joined to the growth conditions).
The chamber's maintenance history (list_maintenance; add_maintenance and
attach_maintenance_file to log a calibration or repair with its results) is a series of
change points: get_growth's maintenance_since names what was done after a growth, so its
readings from that equipment are on the calibration before.
Attaching a file (attach_maintenance_file, attach_measurement_file): content_text for a small
text file; content_snapshot_id for a camera image (take_snapshot first); upload_link=true
for any other image or large file, which answers with a one-time URL to curl it to. Do not
type out an image as base64.
A record's record_name is the name of its recording: storage.archive.recording_info
gives its frames and log columns, recording_frame_jpeg a frame to look at,
recording_integration the RHEED oscillation traces, recording_log the chamber log
during it; for recordings in format 2, recording_info also carries `meta` (the camera,
chamber, detector and experiment as they were at the start), recording_events what
happened during it (tasks, chamber events, setting changes), recording_detections the
detector's class scores over time and recording_detection one detection's boxes. The
recording in progress can be read too. chamber.log.list_log_files / log_window reach the chamber log outside any
recording.

Simulating RHEED -- simulation.rheed_sim.*. list_structures for what is built in or saved;
rheed_spots for where rods and spots land (fast, labelled, no image);
simulate_rheed_jpeg for the pattern to look at. Leave `screen` out to get the lab
camera's own geometry, so a simulation compares directly with rheed.camera.image or a
recorded frame; compare using the spot list, not the rendering's brightness.

Answers over the size limit come back with long lists shortened and a note saying so;
narrow the query (max_points, since/until, limit) to get them whole.
"""
