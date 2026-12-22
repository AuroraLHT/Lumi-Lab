"""One-time links an agent sends a file to, so its bytes never pass through the model.

An upload op's body as a tool argument has to be typed out by the agent. That works for
a small text file and not for an image: a 118 KB plot is 158,000 base64 characters, so
it never reached the lab record (the CDG10 re-zero, 2026-12-22). Instead the agent calls
the attach tool with `upload_link: true` and gets a URL to `curl -T` the file to.

The link stands for the call it was made by: the op, its fields and who made it are fixed
when it is issued, after the same role check as any tool call. Whoever holds the URL can
only supply that one file, once, within `TTL_S`. The server never opens a path an agent
names; that would hand out any file on this machine.
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass

from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from lumi.api.bridge import max_request_payload_bytes
from lumi.api.db import UserStore
from lumi.base.mq.client import CapabilityClient, RemoteError

log = logging.getLogger(__name__)

UPLOAD_PATH = "/upload"
#: How long a link can be used, in seconds.
TTL_S = 600.0
#: How many unused links are kept; past it the oldest goes.
MAX_OPEN = 100


@dataclass
class _Upload:
    tool: str
    op_name: str
    request: BaseModel
    client: CapabilityClient
    actor: str
    user: str | None
    role: str | None
    expires: float


class UploadLinks:
    def __init__(self, base_url: str, user_store: UserStore) -> None:
        self.base_url = base_url.rstrip("/")
        self.user_store = user_store
        self._open: dict[str, _Upload] = {}

    def issue(self, *, tool: str, op_name: str, request: BaseModel, client: CapabilityClient,
              actor: str, user: str | None, role: str | None) -> str:
        """The URL that takes this call's file."""
        now = time.monotonic()
        self._open = {t: u for t, u in self._open.items() if u.expires > now}
        while len(self._open) >= MAX_OPEN:
            del self._open[next(iter(self._open))]
        token = secrets.token_urlsafe(32)
        self._open[token] = _Upload(tool, op_name, request, client, actor, user, role, now + TTL_S)
        return f"{self.base_url}{UPLOAD_PATH}/{token}"

    def _get(self, token: str) -> _Upload | None:
        upload = self._open.get(token)
        return upload if upload is not None and upload.expires > time.monotonic() else None

    async def _still_allowed(self, upload: _Upload) -> bool:
        """The account is active and has the role the link was issued under."""
        if upload.user is None:
            return False
        user = await self.user_store.get_user_by_username(upload.user)
        return user is not None and bool(user["is_active"]) and user["role"] == upload.role

    async def handle(self, request: Request) -> Response:
        token = request.path_params["token"]
        if self._get(token) is None:
            return _refuse(404, "this upload link is unknown, used or expired; call the attach tool "
                                "again for a new one")
        # `curl -F` wraps the file in a form, and the wrapping would be stored with it.
        if request.headers.get("content-type", "").startswith("multipart/"):
            return _refuse(415, "send the file itself, not a form: curl -T FILE URL")

        limit = max_request_payload_bytes()
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > limit:
                return _refuse(413, f"the file is over the {limit} bytes one upload may carry")
        if not data:
            return _refuse(400, "the upload is empty; the link is still good")

        # Used up only now, by the first complete file: a dropped connection can try again.
        upload = self._get(token)
        if upload is None:
            return _refuse(404, "this upload link was used or expired meanwhile")
        del self._open[token]
        if not await self._still_allowed(upload):
            return _refuse(403, "the account this link was made for may no longer do this")

        try:
            info = await upload.client.call(upload.op_name, upload.request, bytes(data), actor=upload.actor)
        except RemoteError as exc:
            return _refuse(422, f"{exc}; the link is used up")
        except TimeoutError as exc:
            return _refuse(504, f"{exc}; the file may still have been attached: read the entry back "
                                "before trying again")
        except Exception as exc:
            log.exception("upload for %s failed", upload.tool)
            return _refuse(500, f"{type(exc).__name__}: {exc}; read the entry back before trying again")
        log.info("%s: %d bytes by link for %s", upload.tool, len(data), upload.actor)
        return JSONResponse({"ok": True, "file": info.model_dump(mode="json")})


def _refuse(status: int, error: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error}, status_code=status)
