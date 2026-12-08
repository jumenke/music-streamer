"""Simulated Chromecast speaker (Cast v2 protocol) for tests without real hardware.

Speaks TLS + protobuf on port 8009 like a real device, answers /setup/eureka_info on port 8008
and really fetches the audio file from the Music Streamer on LOAD (including the duration via ffprobe).
/control/* triggers things that would otherwise happen on the device (button, voice command,
another app takes over, volume, network drop).

Run: python tests/fake_cast.py --host 127.0.0.2 --name "Wohnzimmer"
"""

import argparse
import asyncio
import json
import ssl
import struct
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from aiohttp import ClientSession, web
from pychromecast.generated.cast_channel_pb2 import CastMessage

NS_CONNECTION = "urn:x-cast:com.google.cast.tp.connection"
NS_HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
NS_RECEIVER = "urn:x-cast:com.google.cast.receiver"
NS_MEDIA = "urn:x-cast:com.google.cast.media"
DEFAULT_MEDIA_RECEIVER = "CC1AD845"


class FakeSpeaker:
    def __init__(self, host: str, name: str, model: str):
        self.host = host
        self.name = name
        self.model = model
        self.udn = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"fake-{host}-{name}"))
        self.volume = 0.4
        self.muted = False
        self.app: dict | None = None
        self.session_counter = 0
        self.media_session = 0
        self.media: dict | None = None
        self.player_state = "IDLE"
        self.idle_reason: str | None = None
        self.position = 0.0
        self.position_at = time.time()
        self.writers: set[asyncio.StreamWriter] = set()
        self.messages: list[dict] = []
        self.fetches: list[dict] = []
        self._end_task: asyncio.Task | None = None
        self.http: ClientSession | None = None

    # ----------------------------------------------------------- helpers
    def now_position(self) -> float:
        if self.player_state == "PLAYING":
            return self.position + (time.time() - self.position_at)
        return self.position

    def _send(self, writer, namespace, data, source="receiver-0", dest="sender-0"):
        message = CastMessage()
        message.protocol_version = message.CASTV2_1_0
        message.source_id = source
        message.destination_id = dest
        message.namespace = namespace
        message.payload_type = message.STRING
        message.payload_utf8 = json.dumps(data)
        raw = message.SerializeToString()
        try:
            writer.write(struct.pack(">I", len(raw)) + raw)
        except Exception:
            pass

    def _broadcast(self, namespace, data, source="receiver-0"):
        for writer in list(self.writers):
            self._send(writer, namespace, data, source, "*")

    def transport(self) -> str:
        return self.app["transportId"] if self.app else "receiver-0"

    def receiver_status(self, request_id=0) -> dict:
        status = {
            "volume": {"level": self.volume, "muted": self.muted, "controlType": "attenuation", "stepInterval": 0.05},
            "isActiveInput": False, "isStandBy": False,
        }
        if self.app:
            status["applications"] = [self.app]
        return {"type": "RECEIVER_STATUS", "requestId": request_id, "status": status}

    def media_status(self, request_id=0) -> dict:
        entries = []
        if self.app and self.app["appId"] == DEFAULT_MEDIA_RECEIVER and self.media_session:
            entry = {
                "mediaSessionId": self.media_session, "playbackRate": 1, "playerState": self.player_state,
                "currentTime": round(self.now_position(), 3), "supportedMediaCommands": 274447,
                "volume": {"level": self.volume, "muted": self.muted},
            }
            if self.idle_reason:
                entry["idleReason"] = self.idle_reason
            if self.media and self.player_state != "IDLE":
                entry["media"] = self.media
            entries.append(entry)
        return {"type": "MEDIA_STATUS", "requestId": request_id, "status": entries}

    def _schedule_end(self):
        if self._end_task:
            self._end_task.cancel()
            self._end_task = None
        if self.player_state == "PLAYING" and self.media and self.media.get("duration"):
            remaining = max(0.0, self.media["duration"] - self.now_position())
            self._end_task = asyncio.create_task(self._finish_after(remaining, self.media_session))

    async def _finish_after(self, delay, session):
        await asyncio.sleep(delay)
        if session != self.media_session or self.player_state != "PLAYING":
            return
        self.position = self.media["duration"]
        self.player_state, self.idle_reason = "IDLE", "FINISHED"
        self._broadcast(NS_MEDIA, self.media_status(), self.transport())

    def _set_state(self, state, reason=None):
        self.position = self.now_position()
        self.position_at = time.time()
        self.player_state, self.idle_reason = state, reason
        self._schedule_end()

    async def _fetch(self, url: str) -> tuple[bool, float | None]:
        record = {"url": url, "ts": time.time()}
        try:
            async with self.http.get(url, headers={"Range": "bytes=0-"}) as response:
                body = await response.read()
                record.update(status=response.status, content_type=response.headers.get("Content-Type"),
                              accept_ranges=response.headers.get("Accept-Ranges"), size=len(body))
                if response.status not in (200, 206):
                    self.fetches.append(record)
                    return False, None
        except Exception as exc:
            record["error"] = repr(exc)
            self.fetches.append(record)
            return False, None
        with tempfile.NamedTemporaryFile(suffix=".bin") as handle:
            handle.write(body)
            handle.flush()
            out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                  "default=nw=1:nk=1", handle.name], capture_output=True, text=True)
        try:
            duration = float(out.stdout.strip())
        except ValueError:
            duration = None
        record["duration"] = duration
        self.fetches.append(record)
        return duration is not None, duration

    # ---------------------------------------------------------- protocol
    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.writers.add(writer)
        try:
            while True:
                header = await reader.readexactly(4)
                body = await reader.readexactly(struct.unpack(">I", header)[0])
                message = CastMessage()
                message.ParseFromString(body)
                data = json.loads(message.payload_utf8) if message.payload_utf8 else {}
                await self.on_message(writer, message, data)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            self.writers.discard(writer)
            writer.close()

    async def on_message(self, writer, message, data):
        namespace, kind = message.namespace, data.get("type")
        request_id = data.get("requestId", 0)
        sender = message.source_id
        if namespace != NS_HEARTBEAT:
            self.messages.append({"ns": namespace.rsplit(".", 1)[-1], "type": kind, "data": data, "ts": time.time()})
        if namespace == NS_HEARTBEAT and kind == "PING":
            self._send(writer, NS_HEARTBEAT, {"type": "PONG"}, "receiver-0", sender)
        elif namespace == NS_RECEIVER:
            if kind == "GET_STATUS":
                self._send(writer, NS_RECEIVER, self.receiver_status(request_id), "receiver-0", sender)
            elif kind == "LAUNCH":
                self.session_counter += 1
                self.app = {
                    "appId": data["appId"], "displayName": "Default Media Receiver", "isIdleScreen": False,
                    "namespaces": [{"name": NS_MEDIA}], "sessionId": f"session-{self.session_counter}",
                    "statusText": "Ready To Cast", "transportId": f"web-{self.session_counter}",
                }
                self.media_session, self.media, self.player_state = 0, None, "IDLE"
                self._send(writer, NS_RECEIVER, self.receiver_status(request_id), "receiver-0", sender)
            elif kind == "STOP":
                old_transport = self.transport()
                self.app, self.media, self.media_session, self.player_state = None, None, 0, "IDLE"
                self._schedule_end()
                self._send(writer, NS_RECEIVER, self.receiver_status(request_id), "receiver-0", sender)
                self._broadcast(NS_CONNECTION, {"type": "CLOSE"}, old_transport)
            elif kind == "SET_VOLUME":
                volume = data.get("volume", {})
                self.volume = float(volume.get("level", self.volume))
                self.muted = bool(volume.get("muted", self.muted))
                self._send(writer, NS_RECEIVER, self.receiver_status(request_id), "receiver-0", sender)
        elif namespace == NS_MEDIA:
            await self.on_media(writer, kind, data, request_id, sender)

    async def on_media(self, writer, kind, data, request_id, sender):
        transport = self.transport()
        if kind == "GET_STATUS":
            self._send(writer, NS_MEDIA, self.media_status(request_id), transport, sender)
            return
        if kind == "LOAD":
            if self.media_session and self.player_state != "IDLE":
                self._set_state("IDLE", "INTERRUPTED")
                self._broadcast(NS_MEDIA, self.media_status(), transport)
            media = dict(data.get("media") or {})
            ok, duration = await self._fetch(media.get("contentId", ""))
            if not ok:
                self._send(writer, NS_MEDIA, {"type": "LOAD_FAILED", "requestId": request_id,
                                              "detailedErrorCode": 321}, transport, sender)
                return
            media["duration"] = duration
            self.media = media
            self.media_session += 1
            self.position = float(data.get("currentTime") or 0.0)
            self.position_at = time.time()
            self.player_state = "PLAYING" if data.get("autoplay", True) else "PAUSED"
            self.idle_reason = None
            self._schedule_end()
            self._send(writer, NS_MEDIA, self.media_status(request_id), transport, sender)
            return
        if not self.media_session or data.get("mediaSessionId") != self.media_session:
            self._send(writer, NS_MEDIA, {"type": "INVALID_REQUEST", "requestId": request_id,
                                          "reason": "INVALID_MEDIA_SESSION_ID"}, transport, sender)
            return
        if kind == "PLAY":
            self._set_state("PLAYING")
        elif kind == "PAUSE":
            self._set_state("PAUSED")
        elif kind == "SEEK":
            self.position = float(data.get("currentTime") or 0.0)
            self.position_at = time.time()
            if data.get("resumeState") == "PLAYBACK_START":
                self.player_state = "PLAYING"
            self._schedule_end()
        elif kind == "STOP":
            self._set_state("IDLE", "CANCELLED")
        self._send(writer, NS_MEDIA, self.media_status(request_id), transport, sender)

    # ------------------------------------------------------- control
    def status(self) -> dict:
        return {
            "name": self.name, "app": self.app and self.app["appId"], "player_state": self.player_state,
            "idle_reason": self.idle_reason, "position": self.now_position(), "volume": self.volume,
            "content_id": self.media and self.media.get("contentId"),
            "title": self.media and self.media.get("metadata", {}).get("title"),
            "connections": len(self.writers),
        }

    def control_routes(self, app: web.Application):
        async def eureka(request):
            return web.json_response({"name": self.name, "device_info": {
                "name": self.name, "model_name": self.model, "manufacturer": "Xiaomi", "ssdp_udn": self.udn,
                "capabilities": {"display_supported": False, "multizone_supported": False}}})

        async def log(request):
            return web.json_response({"messages": self.messages, "fetches": self.fetches, "status": self.status()})

        async def action(request):
            what = request.match_info["what"]
            transport = self.transport()
            if what == "pause":
                self._set_state("PAUSED")
                self._broadcast(NS_MEDIA, self.media_status(), transport)
            elif what == "play":
                self._set_state("PLAYING")
                self._broadcast(NS_MEDIA, self.media_status(), transport)
            elif what == "stop":
                self._set_state("IDLE", "CANCELLED")
                self._broadcast(NS_MEDIA, self.media_status(), transport)
            elif what == "takeover":
                self.session_counter += 1
                self.app = {"appId": "CC32E753", "displayName": "Spotify", "isIdleScreen": False,
                            "namespaces": [{"name": "urn:x-cast:com.spotify.chromecast.secure.v1"}],
                            "sessionId": f"session-{self.session_counter}", "statusText": "Spotify",
                            "transportId": f"web-{self.session_counter}"}
                self.media, self.media_session, self.player_state = None, 0, "IDLE"
                self._schedule_end()
                self._broadcast(NS_CONNECTION, {"type": "CLOSE"}, transport)
                self._broadcast(NS_RECEIVER, self.receiver_status())
            elif what == "volume":
                self.volume = float(request.query.get("level", "0.5"))
                self._broadcast(NS_RECEIVER, self.receiver_status())
            elif what == "drop":
                for writer in list(self.writers):
                    writer.close()
            elif what == "clear":
                self.messages.clear()
                self.fetches.clear()
            else:
                raise web.HTTPNotFound()
            return web.json_response(self.status())

        app.router.add_get("/setup/eureka_info", eureka)
        app.router.add_get("/control/log", log)
        app.router.add_post("/control/{what}", action)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.2")
    parser.add_argument("--name", default="Wohnzimmer")
    parser.add_argument("--model", default="Mi Smart Speaker")
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="fakecast-"))
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=fake",
                    "-keyout", str(workdir / "key.pem"), "-out", str(workdir / "cert.pem")],
                   check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(workdir / "cert.pem", workdir / "key.pem")

    speaker = FakeSpeaker(args.host, args.name, args.model)
    speaker.http = ClientSession()
    server = await asyncio.start_server(speaker.handle, args.host, 8009, ssl=context)
    app = web.Application()
    speaker.control_routes(app)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, args.host, 8008).start()
    print(f"Fake speaker \"{args.name}\" on {args.host}:8009 (control :8008)", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
