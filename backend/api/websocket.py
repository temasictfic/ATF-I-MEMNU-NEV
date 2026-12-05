import asyncio
import json
import logging
import re
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

router = APIRouter()
logger = logging.getLogger("atfi.backend")

_LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "success": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}


# Some verifier errors embed the full request URL, which can carry API keys
# as query parameters (OpenAlex api_key, BASE apikey, PubMed api_key,
# OpenAIRE refreshToken). Never let those reach the log file.
_SECRET_QUERY_RE = re.compile(
    r"((?:api_?key|apikey|refresh_?token|access_?token|token|key)=)[^&\s\"']+",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    return _SECRET_QUERY_RE.sub(r"\1***", text)


_SEND_TIMEOUT_SECONDS = 2.0


class ConnectionManager:
    def __init__(self):
        self.connections: list[WebSocket] = []
        self._locks: dict[WebSocket, asyncio.Lock] = {}

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.connections.append(websocket)
        self._locks[websocket] = asyncio.Lock()

    def disconnect(self, websocket: WebSocket):
        if websocket in self.connections:
            self.connections.remove(websocket)
        self._locks.pop(websocket, None)

    async def _send_one(self, ws: WebSocket, message: str) -> bool:
        lock = self._locks.get(ws)
        if lock is None:
            return False
        try:
            async with lock:
                await asyncio.wait_for(ws.send_text(message), timeout=_SEND_TIMEOUT_SECONDS)
            return True
        except asyncio.CancelledError:
            self.disconnect(ws)
            raise
        except Exception:  # noqa: BLE001
            return False

    async def broadcast(self, event_type: str, data: dict[str, Any]):
        targets = list(self.connections)
        if not targets:
            return
        message = json.dumps({"type": event_type, "data": data})
        results = await asyncio.gather(
            *(self._send_one(ws, message) for ws in targets),
            return_exceptions=True,
        )
        for ws, ok in zip(targets, results):
            if ok is not True:
                self.disconnect(ws)
                try:
                    await asyncio.wait_for(ws.close(), timeout=1.0)
                except Exception:  # noqa: BLE001, S110
                    pass

    async def send_log(self, level: str, message: str, **kwargs):
        """Record a backend progress/log line.

        This used to broadcast a ``log_entry`` WebSocket event to the
        renderer, which never listened for it: about 35 call sites
        serialized and sent every line for nothing. Now it goes to the
        application log file (see ``atfi_app.logging_setup``).
        """
        extra = " ".join(f"{k}={v}" for k, v in kwargs.items())
        line = redact_secrets(f"{message} [{extra}]" if extra else message)
        logger.log(_LOG_LEVELS.get(level, logging.INFO), "%s", line)


manager = ConnectionManager()


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            # The renderer never sends anything; reading just keeps the
            # connection open until the client goes away.
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception as e:  # noqa: BLE001
        logger.warning("WS endpoint error: %s: %s", type(e).__name__, e)
        manager.disconnect(websocket)
