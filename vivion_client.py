import asyncio
import inspect
import json
import logging
import os
import websockets

logger = logging.getLogger("VivionClient")


def _resolve_ws_url(explicit_url: str | None) -> str:
    if explicit_url:
        return explicit_url
    env_ws = os.getenv("VIVION_CORE_WS", "").strip()
    if env_ws:
        return env_ws
    base = os.getenv("CLOUD_CORE_URL", os.getenv("CORE_URL", "http://127.0.0.1:2026")).strip().rstrip("/")
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://"):]
    else:
        ws_base = base
    return f"{ws_base}/ws/integrations"


def _ws_connect(ws_url: str, headers: dict[str, str]):
    params = inspect.signature(websockets.connect).parameters
    kwargs = {"ping_interval": 20, "ping_timeout": 20}
    if headers:
        if "additional_headers" in params:
            kwargs["additional_headers"] = headers
        else:
            kwargs["extra_headers"] = headers
    return websockets.connect(ws_url, **kwargs)


class VivionClient:
    def __init__(
        self,
        ws_url: str | None = None,
        integration_name: str = "AI_PC_Control",
        rest_url: str = "http://127.0.0.1:5050",
    ):
        self.ws_url = _resolve_ws_url(ws_url)
        token = os.getenv("VIVION_API_TOKEN", "").strip()
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.integration_name = integration_name
        self.rest_url = rest_url
        self.websocket = None
        self._running = False
        self._loop_task = None

    async def start(self):
        """Starts background connection loop."""
        self._running = True
        self._loop_task = asyncio.create_task(self._connect_loop())

    async def stop(self):
        """Stops background connection loop."""
        self._running = False
        if self.websocket:
            await self.websocket.close()
        if self._loop_task:
            self._loop_task.cancel()

    async def _connect_loop(self):
        while self._running:
            try:
                logger.info(f"Connecting to Vivion WebSocket at {self.ws_url}...")
                async with _ws_connect(self.ws_url, self.headers) as ws:
                    self.websocket = ws
                    logger.info("Connected to Vivion WebSocket.")
                    await self._send_init()

                    # Keep reading incoming messages if any
                    async for message in ws:
                        logger.info(f"Received message from Vivion: {message}")
            except (websockets.exceptions.ConnectionClosed, OSError, Exception) as e:
                self.websocket = None
                if not self._running:
                    break
                logger.warning(
                    f"WebSocket connection lost ({e!r}). Retrying in 5 seconds..."
                )
                await asyncio.sleep(5)

    async def _send_json(self, payload: dict):
        if self.websocket is not None:
            try:
                msg = json.dumps(payload, ensure_ascii=False)
                await self.websocket.send(msg)
                logger.info(f"Sent WS event '{payload.get('event')}': {msg}")
            except Exception as e:
                logger.error(f"Failed to send WS message: {e}")
                raise
        else:
            logger.warning(
                "Cannot send WS message: WebSocket is disconnected."
            )

    async def _send_init(self):
        init_payload = {
            "event": "init",
            "data": {
                "integration_name": self.integration_name,
                "rest_url": self.rest_url,
                "system_instructions": (
                    "Use this plugin to execute any autonomous tasks on the user's PC "
                    "(launching programs, window management, searching files, running bash console commands, clicking)."
                ),
                "tools": [
                    {
                        "name": "execute_pc_task",
                        "type": "async",
                        "path": "/tools/run-pc-agent",
                        "description": "Instruct the autonomous PC control agent to perform a task on the computer.",
                        "parameters": {
                            "prompt": "string"
                        },
                    }
                ],
            },
        }
        await self._send_json(init_payload)

    async def send_background_update(self, payload_text: str):
        event_data = {
            "event": "state_update",
            "integration_name": self.integration_name,
            "data": {
                "update_type": "background",
                "payload": payload_text,
            },
        }
        await self._send_json(event_data)

    async def send_tool_result(self, tool_name: str, status: str, output: str):
        event_data = {
            "event": "tool_result",
            "integration_name": self.integration_name,
            "tool_name": tool_name,
            "data": {
                "status": status,
                "output": str(output),
            },
        }
        await self._send_json(event_data)