"""
MakiAI — Mobile WebRTC / WebSocket HD Phone & Video Calling Service
Provides 100% free, low-latency, full-duplex live voice & video calling between mobile phones and MakiAI.
Supports:
  1. Voice Orb (Duplex Audio)
  2. Laptop Screen Share (PC Desktop -> Phone in real time via MJPEG / WebSocket)
  3. Laptop Webcam Feed (Built-in Camera -> Phone in real time via MJPEG / WebSocket)
  4. Phone Camera Vision (Phone Camera -> Gemini Vision multimodal analysis)
"""

import os
import time
import io
import wave
import audioop
import base64
import json
import asyncio
import threading
from pathlib import Path
from typing import Optional, Dict, Any

try:
    import cv2
except ImportError:
    cv2 = None

try:
    from PIL import Image, ImageGrab
except ImportError:
    Image = None
    ImageGrab = None

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from core.orchestrator import Orchestrator
from core.state_manager import StateManager
from services.voice.tts_service import TTSService
from services.voice.stt_service import STTService
from services.settings.settings_service import SettingsService


class PhoneCallService:
    """
    FastAPI + WebSocket Live Mobile Web Phone & Video Calling Service.
    """

    def __init__(
        self,
        settings_service: SettingsService,
        orchestrator: Orchestrator,
        state_manager: StateManager,
        tts_service: TTSService,
        stt_service: Optional[STTService] = None,
        skill_router: Optional[Any] = None,
        port: int = 5050,
    ):
        self.settings = settings_service
        self.orchestrator = orchestrator
        self.state_manager = state_manager
        self.tts_service = tts_service
        self.stt_service = stt_service
        self.skill_router = skill_router
        self.port = self.settings.get_phone_bridge_port() if hasattr(self.settings, "get_phone_bridge_port") else 5050
        self.pin = (self.settings.get_phone_bridge_pin() if hasattr(self.settings, "get_phone_bridge_pin") else "").strip()

        self.active_video_mode = "orb"
        self.latest_phone_camera_bytes: Optional[bytes] = None

        self._server: Optional[uvicorn.Server] = None
        self._thread: Optional[threading.Thread] = None
        self._is_running = False

        # Build FastAPI Application
        self.app = FastAPI(title="MakiAI Mobile Phone Bridge", docs_url=None, redoc_url=None)

        # Allow all origins so Next.js on port 3000 can stream from port 5050
        self.app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

        self._setup_routes()

    def _setup_routes(self) -> None:
        phone_web_dir = Path(__file__).resolve().parent.parent.parent / "gui" / "phone_web"

        # Serve static assets
        if phone_web_dir.exists():
            css_dir = phone_web_dir / "css"
            js_dir = phone_web_dir / "js"
            if css_dir.exists():
                self.app.mount("/call/css", StaticFiles(directory=str(css_dir)), name="phone_css")
            if js_dir.exists():
                self.app.mount("/call/js", StaticFiles(directory=str(js_dir)), name="phone_js")

        @self.app.get("/call", response_class=HTMLResponse)
        @self.app.get("/phone", response_class=HTMLResponse)
        @self.app.get("/", response_class=HTMLResponse)
        async def serve_phone_ui():
            index_path = phone_web_dir / "index.html"
            if index_path.exists():
                return FileResponse(str(index_path))
            return HTMLResponse("<h1>MakiAI Mobile Phone interface online</h1>", status_code=200)

        @self.app.get("/api/phone/info")
        async def get_phone_info():
            configured_pin = (self.settings.get_phone_bridge_pin() if hasattr(self.settings, "get_phone_bridge_pin") else "").strip()
            return {
                "ok": True,
                "bot_name": self.settings.get_app_name() if hasattr(self.settings, "get_app_name") else "MakiAI",
                "pin_required": bool(configured_pin),
                "server_time": time.time(),
            }

        # -------------------------------------------------------------
        # Live MJPEG Stream Endpoints (Direct Mobile Safari/Chrome Video)
        # -------------------------------------------------------------

        @self.app.get("/api/stream/screen")
        def stream_screen():
            """Returns low-latency MJPEG video stream of PC screen."""
            def generate_screen():
                while True:
                    try:
                        if ImageGrab:
                            screen = ImageGrab.grab()
                            w, h = screen.size
                            target_w = 960
                            target_h = int(h * (target_w / w))
                            resized = screen.resize((target_w, target_h), Image.Resampling.BILINEAR)
                            buf = io.BytesIO()
                            resized.save(buf, format="JPEG", quality=65)
                            frame_bytes = buf.getvalue()
                            yield (b'--frame\r\n'
                                   b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')
                        time.sleep(0.08)  # ~12 FPS
                    except Exception as e:
                        time.sleep(0.2)

            return StreamingResponse(generate_screen(), media_type="multipart/x-mixed-replace; boundary=frame")

        @self.app.get("/api/stream/webcam")
        def stream_webcam():
            """Returns live MJPEG video stream of laptop webcam."""
            def generate_webcam():
                cap = None
                try:
                    if cv2:
                        cap = cv2.VideoCapture(0)
                        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
                        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)

                    while cap and cap.isOpened():
                        ret, frame = cap.read()
                        if ret:
                            _, buffer = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 60])
                            frame_bytes = buffer.tobytes()
                            yield (b'--frame\r\n'
                                   b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')
                        time.sleep(0.07)  # ~14 FPS
                finally:
                    if cap:
                        cap.release()

            return StreamingResponse(generate_webcam(), media_type="multipart/x-mixed-replace; boundary=frame")

        @self.app.get("/api/stream/snapshot")
        def get_snapshot():
            """Returns a single high-res screenshot JPEG for AI inspection."""
            try:
                if ImageGrab:
                    screen = ImageGrab.grab()
                    buf = io.BytesIO()
                    screen.save(buf, format="JPEG", quality=85)
                    return StreamingResponse(io.BytesIO(buf.getvalue()), media_type="image/jpeg")
            except Exception as e:
                return JSONResponse({"error": str(e)}, status_code=500)
            return JSONResponse({"error": "ImageGrab unavailable"}, status_code=500)

        # -------------------------------------------------------------
        # Live WebSocket Audio & Command Stream
        # -------------------------------------------------------------

        @self.app.websocket("/ws/phone-stream")
        async def phone_stream_endpoint(websocket: WebSocket, pin: Optional[str] = Query(default="")):
            configured_pin = (self.settings.get_phone_bridge_pin() if hasattr(self.settings, "get_phone_bridge_pin") else "").strip()
            if configured_pin and (pin or "").strip() != configured_pin:
                await websocket.close(code=4001, reason="Invalid PIN")
                return

            await websocket.accept()
            print(f"[PhoneBridge] Mobile connected: {websocket.client.host}")
            await self._handle_live_call_session(websocket)

    async def _handle_live_call_session(self, websocket: WebSocket) -> None:
        """Manages bidirectional audio streaming and AI turn-taking."""
        await websocket.send_text(json.dumps({
            "type": "system_info",
            "bot_name": self.settings.get_app_name() if hasattr(self.settings, "get_app_name") else "MakiAI",
        }))

        pcm_buffer = bytearray()
        speaking = False
        silence_start: Optional[float] = None
        VAD_ENERGY_THRESHOLD = 420
        SILENCE_TIMEOUT_SECS = 0.85
        video_stream_task: Optional[asyncio.Task] = None

        try:
            while True:
                message = await websocket.receive()

                if "bytes" in message and message["bytes"]:
                    chunk = message["bytes"]
                    pcm_buffer.extend(chunk)

                    rms = 0
                    if len(chunk) >= 2:
                        rms = audioop.rms(chunk, 2)

                    if rms > VAD_ENERGY_THRESHOLD:
                        if not speaking:
                            speaking = True
                            await websocket.send_text(json.dumps({"type": "state", "state": "listening"}))
                        silence_start = None
                    else:
                        if speaking:
                            if silence_start is None:
                                silence_start = time.time()
                            elif (time.time() - silence_start) >= SILENCE_TIMEOUT_SECS:
                                spoken_pcm = bytes(pcm_buffer)
                                pcm_buffer.clear()
                                speaking = False
                                silence_start = None
                                asyncio.create_task(self._process_spoken_turn(websocket, spoken_pcm))

                elif "text" in message and message["text"]:
                    try:
                        data = json.loads(message["text"])
                        msg_type = data.get("type", "")

                        if msg_type == "text_command":
                            cmd_text = data.get("text", "").strip()
                            if cmd_text:
                                asyncio.create_task(self._process_text_turn(websocket, cmd_text))

                    except Exception as e:
                        pass

        except WebSocketDisconnect:
            print(f"[PhoneBridge] Mobile disconnected: {websocket.client.host}")
        except Exception:
            pass

    async def _process_text_turn(self, websocket: WebSocket, text: str) -> None:
        """Handle text command turn from phone."""
        try:
            await websocket.send_text(json.dumps({"type": "state", "state": "thinking"}))
            response_text = ""
            if self.orchestrator and hasattr(self.orchestrator, "handle_command"):
                response_text = await asyncio.get_event_loop().run_in_executor(
                    None, lambda: self.orchestrator.handle_command(text)
                )

            await websocket.send_text(json.dumps({
                "type": "text_response",
                "text": response_text,
            }))
            await websocket.send_text(json.dumps({"type": "state", "state": "idle"}))
        except Exception as e:
            print(f"[PhoneBridge] Text turn error: {e}")

    async def _process_spoken_turn(self, websocket: WebSocket, pcm_data: bytes) -> None:
        """Transcribe spoken PCM audio and execute command."""
        try:
            await websocket.send_text(json.dumps({"type": "state", "state": "thinking"}))
            transcribed = ""
            if self.stt_service and hasattr(self.stt_service, "transcribe_pcm"):
                transcribed = await asyncio.get_event_loop().run_in_executor(
                    None, lambda: self.stt_service.transcribe_pcm(pcm_data)
                )

            if transcribed and transcribed.strip():
                await websocket.send_text(json.dumps({"type": "transcript", "text": transcribed}))
                response_text = ""
                if self.orchestrator and hasattr(self.orchestrator, "handle_command"):
                    response_text = await asyncio.get_event_loop().run_in_executor(
                        None, lambda: self.orchestrator.handle_command(transcribed)
                    )

                await websocket.send_text(json.dumps({
                    "type": "text_response",
                    "text": response_text,
                }))

            await websocket.send_text(json.dumps({"type": "state", "state": "idle"}))
        except Exception as e:
            print(f"[PhoneBridge] Spoken turn error: {e}")

    def start(self) -> None:
        """Start the FastAPI HTTP & WebSocket service in background thread."""
        if self._is_running:
            return
        self._is_running = True
        self._thread = threading.Thread(target=self._run_server, daemon=True, name="PhoneCallServiceThread")
        self._thread.start()
        print(f"[PhoneBridge] Live Phone & Video Calling Service started on port {self.port}")

    def _run_server(self) -> None:
        """Run uvicorn server loop."""
        config = uvicorn.Config(
            app=self.app,
            host="0.0.0.0",
            port=self.port,
            log_level="warning",
            access_log=False,
        )
        self._server = uvicorn.Server(config)
        self._server.run()

    def stop(self) -> None:
        """Stop server."""
        if self._server:
            self._server.should_exit = True
        self._is_running = False
