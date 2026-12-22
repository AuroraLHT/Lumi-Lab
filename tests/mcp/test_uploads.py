"""A file reaches an upload op without passing through the model: from a stored
snapshot, or sent to a one-time link."""

from __future__ import annotations

import re

import httpx
import pytest
from mcp import types
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from lumi.base.mq.client import RemoteError
from lumi.contracts.payloads.experiment import MaintenanceFileInfo, SnapshotInfo
from lumi.mcp import server as server_module
from lumi.mcp import uploads
from lumi.mcp.server import LumiMCPServer, exposed_ops, split_body

ATTACH = "experiment.driver.attach_maintenance_file"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 500  # newlines and NULs, 128 KB
JPEG = b"\xff\xd8\xff snapshot"


class FakeDriver:
    def __init__(self):
        self.calls = []
        self.error = None

    async def call(self, op_name, request=None, payload=None, *, actor=None):
        self.calls.append((op_name, request, payload, actor))
        if self.error is not None:
            raise self.error
        if op_name == "snapshot_jpeg":
            return SnapshotInfo(snapshot_id=request.snapshot_id, camera="rheed", stage="other", width=1,
                                height=1, dtype="uint8", raw_bytes=1, jpeg_bytes=len(JPEG)), JPEG
        return MaintenanceFileInfo(file_id=1, maintenance_id=request.maintenance_id,
                                   file_name=request.file_name, media_type="image/png",
                                   size_bytes=len(payload), sha256="0")


class FakeUsers:
    """Stands in for UserStore, so no test opens cfg/users.db."""

    def __init__(self):
        self.user = {"username": "ada", "role": "operator", "is_active": 1}

    async def connect(self): ...
    async def close(self): ...

    async def get_user_by_username(self, username):
        return self.user if username == self.user["username"] else None


@pytest.fixture
def driver():
    return FakeDriver()


@pytest.fixture
def server(driver):
    server = LumiMCPServer(host="nowhere")
    for contract, cap, op in exposed_ops():
        if contract.name == "experiment":
            server._tools[f"{contract.name}.{cap.name}.{op.name}"] = (contract, cap, op, driver)
    return server


@pytest.fixture
async def http(server, monkeypatch):
    """The real app from build_http_app, called as an operator's agent would."""
    monkeypatch.setattr(server_module, "UserStore", FakeUsers)
    app = await server.build_http_app(public_url="http://lab:8100", oauth=False)
    token = AccessToken(token="t", client_id="ada", scopes=["operator"],
                        claims={"role": "operator", "user": "ada"})
    reset = auth_context_var.set(AuthenticatedUser(token))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://lab:8100") as c:
        yield c
    auth_context_var.reset(reset)


async def attach(server, **source):
    return await server._on_call_tool(None, types.CallToolRequestParams(name=ATTACH, arguments={
        "maintenance_id": 1, "file_name": "plot.png", **source}))


async def link(server) -> str:
    result = await attach(server, upload_link=True)
    assert not result.is_error, result.content[0].text
    return re.search(r'"(http://lab:8100/upload/\S+)"', result.content[0].text).group(1)


async def test_a_file_sent_to_the_link_is_attached_as_the_agent_byte_for_byte(server, driver, http):
    url = await link(server)
    assert driver.calls == []  # nothing until the file arrives

    answer = await http.put(url, content=PNG)

    assert answer.status_code == 200
    assert answer.json()["file"]["size_bytes"] == len(PNG)
    (op_name, request, payload, actor), = driver.calls
    assert (op_name, request.maintenance_id, request.file_name) == ("attach_maintenance_file", 1, "plot.png")
    assert payload == PNG
    assert actor == "mcp:ada"


async def test_a_link_takes_one_file(server, driver, http):
    url = await link(server)
    await http.put(url, content=PNG)
    assert (await http.put(url, content=PNG)).status_code == 404
    assert (await http.put("/upload/guess", content=PNG)).status_code == 404
    assert len(driver.calls) == 1


async def test_a_link_expires(server, driver, http, monkeypatch):
    monkeypatch.setattr(uploads, "TTL_S", 0.0)
    assert (await http.put(await link(server), content=PNG)).status_code == 404
    assert driver.calls == []


async def test_a_refused_body_leaves_the_link_good(server, driver, http, monkeypatch):
    url = await link(server)
    assert (await http.put(url, content=b"")).status_code == 400
    assert (await http.post(url, files={"file": PNG})).status_code == 415  # curl -F
    with monkeypatch.context() as m:
        m.setattr(uploads, "max_request_payload_bytes", lambda: 1000)
        assert (await http.put(url, content=PNG)).status_code == 413
    assert driver.calls == []
    assert (await http.put(url, content=PNG)).status_code == 200


@pytest.mark.parametrize("change", [{"is_active": 0}, {"role": "viewer"}])
async def test_a_link_dies_with_the_accounts_rights(server, driver, http, change):
    url = await link(server)
    server._user_store.user.update(change)
    assert (await http.put(url, content=PNG)).status_code == 403
    assert driver.calls == []


async def test_the_nodes_refusal_and_silence_reach_the_agent(server, driver, http):
    url = await link(server)
    driver.error = RemoteError("experiment.driver", "attach_maintenance_file", "KeyError", "no maintenance 1")
    answer = await http.put(url, content=PNG)
    assert answer.status_code == 422 and "no maintenance 1" in answer.json()["error"]

    url = await link(server)
    driver.error = TimeoutError("did not answer")
    answer = await http.put(url, content=PNG)
    assert answer.status_code == 504 and "read the entry back" in answer.json()["error"]


async def test_the_oldest_link_goes_when_too_many_are_open(server, http, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_OPEN", 2)
    first, *others = [await link(server) for _ in range(3)]
    assert (await http.put(first, content=PNG)).status_code == 404
    for url in others:
        assert (await http.put(url, content=PNG)).status_code == 200


async def test_bad_fields_are_refused_before_a_link_is_made(server, http):
    result = await server._on_call_tool(None, types.CallToolRequestParams(
        name=ATTACH, arguments={"file_name": "plot.png", "upload_link": True}))
    assert result.is_error and "maintenance_id" in result.content[0].text


async def test_stdio_has_no_link_to_give(server):
    result = await attach(server, upload_link=True)
    assert result.is_error and "HTTP" in result.content[0].text


async def test_a_snapshot_is_attached_without_the_agent_seeing_it(server, driver):
    result = await attach(server, content_snapshot_id=252)
    assert not result.is_error
    read, attached = driver.calls
    assert read[0] == "snapshot_jpeg" and read[1].snapshot_id == 252
    assert attached[0] == "attach_maintenance_file" and attached[2] == JPEG


def test_exactly_one_source():
    op = next(op for _, _, op in exposed_ops() if op.name == "attach_maintenance_file")
    base = {"maintenance_id": 1, "file_name": "a"}
    for bad in ({}, {"upload_link": False}, {"upload_link": True, "content_text": "x"},
                {"content_snapshot_id": 1, "content_text": "x"}):
        with pytest.raises(ValueError, match="exactly one"):
            split_body(op, {**base, **bad})
    assert split_body(op, {**base, "content_text": "x", "upload_link": False}) == (base, b"x")
