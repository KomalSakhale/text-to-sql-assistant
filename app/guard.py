"""Protection that applies to every request."""

import ipaddress

from fastapi import HTTPException, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

UPLOAD_PATH = "/datasets/files"
MAX_JSON_BYTES = 1_000_000


class BodyLimit:
    """Stops reading a request that is too large, whatever its headers claim."""

    def __init__(self, app: ASGIApp, *, max_upload_bytes: int) -> None:
        self._app = app
        self._max_upload_bytes = max_upload_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        limit = self._max_upload_bytes if scope["path"] == UPLOAD_PATH else MAX_JSON_BYTES
        seen = 0

        async def counted() -> Message:
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > limit:
                raise HTTPException(413, "That request is too large.")
            return message

        await self._app(scope, counted, send)


def client_address(request: Request, header: str) -> str:
    """Who is asking. Behind a proxy only a header that the proxy itself sets can tell."""
    text = request.headers.get(header, "") if header else ""
    text = text or (request.client.host if request.client else "")
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return "unknown"
    if address.version == 6:  # one customer usually has a whole /64
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)
