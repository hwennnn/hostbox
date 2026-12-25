"""Mark a refused WebSocket handshake complete after its last response byte."""

from uvicorn.protocols.websockets.websockets_sansio_impl import (
    WebSocketsSansIOProtocol,
)


class Denying(WebSocketsSansIOProtocol):
    """uvicorn's WebSocket protocol, which ends the handshake on its own refusal and
    on a close before the accept, but not on a denial response: after the answer
    went out it would log an ERROR and try a 500 the client never sees."""

    async def send(self, message) -> None:
        await super().send(message)
        last = not message.get("more_body")
        if message["type"] == "websocket.http.response.body" and last:
            self.handshake_complete = True
