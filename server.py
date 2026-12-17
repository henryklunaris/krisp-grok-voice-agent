import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from capture import Take, bundle
from array import array
from pathlib import Path
from xml.sax.saxutils import quoteattr

import requests
import websockets
from dotenv import load_dotenv
from websockets.datastructures import Headers
from websockets.http11 import Response

HERE = Path(__file__).parent
RECORDINGS = HERE / "recordings"
load_dotenv(HERE / ".env")

PORT = int(os.getenv("PORT", "8765"))
HOST = "0.0.0.0" if os.getenv("RENDER") else "localhost"
# The public https address Twilio calls (Render sets RENDER_EXTERNAL_URL for you)
PUBLIC_URL = (os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
AGENT_ID = os.getenv("XAI_AGENT_ID", "")
# Set SHOW_RAW=0 to drop the comparison session and halve the Grok cost
SHOW_RAW = os.getenv("SHOW_RAW", "1") != "0"
KRISP_TOKEN_URL = "https://api.developers.krisp.ai/v2/sdk/tokens/session"
KRISP_WS = "wss://streaming.krisp.ai/voice-isolation"
GROK_WS = "wss://api.x.ai/v1/realtime"
COOKIE = secrets.token_urlsafe(32)

state = {"krisp": True, "bypass_next": False}
dashboards = set()
active = set()
stream_tokens = {}


def mulaw_sample(byte):
    b = ~byte & 0xFF
    value = (((b & 0x0F) << 3) + 0x84 << ((b >> 4) & 0x07)) - 0x84
    return -value if b & 0x80 else value


MULAW = [mulaw_sample(i) for i in range(256)]


def mulaw_to_pcm(data):
    return array("h", (MULAW[b] for b in data)).tobytes()


async def publish(**msg):
    for ws in list(dashboards):
        try:
            await ws.send(json.dumps(msg))
        except websockets.ConnectionClosed:
            dashboards.discard(ws)


def krisp_token():
    r = requests.post(
        KRISP_TOKEN_URL,
        headers={"Authorization": f"api-key {os.environ['KRISP_API_KEY']}"},
        json={"usage_type": "viva", "expiration_ttl": 30},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()["data"]["session_key"]


async def connect_krisp(rate):
    token = await asyncio.to_thread(krisp_token)
    ws = await websockets.connect(KRISP_WS, additional_headers={"Authorization": f"api-key {token}"})
    await ws.send(json.dumps({
        "model": os.getenv("KRISP_MODEL", "VIVA-tel"), "sample_rate": rate, "suppression_level": 100,
    }))
    reply = json.loads(await ws.recv())
    if reply.get("type") != "ready":
        raise RuntimeError(f"Krisp said: {reply}")
    return ws


async def connect_grok(rate, output):
    url = f"{GROK_WS}?agent_id={AGENT_ID}" if AGENT_ID else f"{GROK_WS}?model=grok-voice-latest"
    ws = await websockets.connect(url, additional_headers={"Authorization": f"Bearer {os.environ['XAI_API_KEY']}"})
    session = {"audio": {
        "input": {"format": {"type": "audio/pcm", "rate": rate}, "transcription": {"language_hint": "en"}},
        "output": {"format": output},
    }}
    # A console agent brings its own prompt and voice
    if not AGENT_ID:
        session["instructions"] = (HERE / "prompt.txt").read_text()
        session["voice"] = os.getenv("GROK_VOICE", "eve")
        session["turn_detection"] = {"type": "server_vad"}
    await ws.send(json.dumps({"type": "session.update", "session": session}))
    await ws.send(json.dumps({"type": "response.create"}))
    return ws


class Call:
    """Caller audio goes to Krisp, then to Grok. Grok's reply goes back through play()."""

    def __init__(self, source, rate, output, play, interrupt, hang_up):
        self.source, self.rate, self.output = source, rate, output
        self.play, self.interrupt, self.hang_up = play, interrupt, hang_up
        self.frame = rate * 2 * 30 // 1000  # Krisp needs exactly 30 ms per message
        self.buf = b""
        self.bypass = False
        self.krisp = None
        self.groks = {}
        self.take = None
        self.tasks = []

    def talker(self):
        if self.bypass:
            return "raw"
        return "clean" if state["krisp"] or not SHOW_RAW else "raw"

    async def start(self):
        paths = ("raw", "clean") if SHOW_RAW else ("clean",)
        # Consume the one-shot setting before yielding to another socket.
        self.bypass = self.source == "phone" and state["bypass_next"]
        if self.bypass:
            state["bypass_next"] = False
            paths = ("raw",)
        self.take = Take(RECORDINGS, self.source, self.rate, paths)
        active.add(self)
        self.take.log("route", self.talker())
        await publish(type="call", id=self.take.id, source=self.source, paths=paths)
        if self.bypass:
            await publish(type="bypass", armed=False)
        else:
            self.krisp = await connect_krisp(self.rate)
        for path in paths:
            self.groks[path] = await connect_grok(self.rate, self.output)
        if not self.bypass:
            self.tasks.append(asyncio.create_task(self.from_krisp()))
        self.tasks += [asyncio.create_task(self.from_grok(p)) for p in paths]

    async def to_grok(self, path, pcm):
        if path in self.groks:
            await self.groks[path].send(json.dumps({
                "type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode(),
            }))

    async def audio(self, pcm):
        if self.bypass:
            self.take.caller("raw", pcm)
            await self.to_grok("raw", pcm)
            await self.meter()
            return
        self.buf += pcm
        while len(self.buf) >= self.frame:
            frame, self.buf = self.buf[:self.frame], self.buf[self.frame:]
            self.take.caller("raw", frame)
            await self.krisp.send(frame)
            await self.to_grok("raw", frame)

    async def from_krisp(self):
        async for msg in self.krisp:
            if isinstance(msg, str):
                print("Krisp sent a status message")
                continue
            self.take.caller("clean", msg)
            await self.to_grok("clean", msg)
            await self.meter()

    async def meter(self):
        t = self.take
        if t.now() - t.last_update >= 75:
            t.last_update = t.now()
            levels, t.levels = t.levels, dict(raw=0, clean=0)
            await publish(type="meter", id=t.id, ms=t.now(), levels=levels,
                          stats=t.stats, delay=t.delays[-1] if t.delays else None)

    async def from_grok(self, path):
        async for msg in self.groks[path]:
            ev = json.loads(msg)
            kind = ev.get("type", "")
            t = self.take
            selected = path == self.talker()
            rid = ev.get("response_id") or ev.get("response", {}).get("id")
            if kind == "conversation.item.input_audio_transcription.completed":
                line = t.text(path, "caller", ev.get("transcript") or "(empty)", ev.get("item_id"))
                await publish(type="line", id=t.id, path=path, line=line)
            elif kind in ("response.output_audio.delta", "response.audio.delta"):
                data = base64.b64decode(ev["delta"])
                pcm = mulaw_to_pcm(data) if self.source == "phone" else data
                t.generated(path, pcm, rid)
                if selected:
                    await self.play(data)
                    t.sent(path, len(pcm)//2)
            elif kind == "input_audio_buffer.speech_started":
                if selected:
                    await self.interrupt()
                t.speech(path, selected)
            elif kind in ("response.output_audio_transcript.delta", "response.audio_transcript.delta"):
                line = t.text(path, "agent", ev["delta"], rid)
                await publish(type="line", id=t.id, path=path, line=line)
            elif kind == "response.done":
                status = ev["response"].get("status")
                t.stats[path]["responses"] += 1
                t.stats[path]["cancelled"] += int(status in ("cancelled", "canceled"))
                t.log(kind, path, response=rid, status=status)
            elif kind == "error":
                message = ev.get("error", {}).get("message", "Grok error")
                t.log(kind, path, text=message)
                await publish(type="error", text=message)
            else:
                t.log(kind, path, response=rid)
                if selected and kind == "response.function_call_arguments.done" and ev.get("name", "").startswith("end_call"):
                    await self.hang_up()

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        active.discard(self)
        closing = asyncio.gather(*(ws.close() for ws in (self.krisp, *self.groks.values()) if ws),
                             return_exceptions=True)
        if self.take:
            if self.buf:
                self.take.caller("raw", self.buf)
            summary = self.take.save()
            await asyncio.to_thread(bundle, self.take.folder)
            await publish(type="saved", id=self.take.id, summary=summary)
        await closing



async def run(call, socket, read):
    # Ends the call as soon as any side of it closes
    try:
        await call.start()
        tasks = [asyncio.create_task(read()), *call.tasks]
        call.tasks = tasks
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            t.result()
    except websockets.ConnectionClosed as e:
        print("Call closed")
    except Exception as e:
        print("Call error:", type(e).__name__)
        if call.take:
            call.take.log("error", text=type(e).__name__)
        await publish(type="error", text=type(e).__name__ + " during call")
    finally:
        try:
            await call.close()
        finally:
            await socket.close()


async def browser_call(ws):
    async def read():
        async for msg in ws:
            if isinstance(msg, bytes):
                await call.audio(msg)

    async def interrupt():
        await ws.send(json.dumps({"type": "stop_audio"}))

    async def hang_up():
        await ws.send(json.dumps({"type": "hang_up"}))

    call = Call("browser", 16000, {"type": "audio/pcm", "rate": 16000}, ws.send, interrupt, hang_up)
    dashboards.add(ws)
    try:
        await ws.send(json.dumps({"type": "ready"}))
        await run(call, ws, read)
    finally:
        dashboards.discard(ws)


async def phone_call(ws):
    sid = None
    async for msg in ws:
        event = json.loads(msg)
        if event["event"] == "start":
            token = event["start"].get("customParameters", {}).get("token")
            if not isinstance(token, str) or stream_tokens.pop(token, 0) <= time.monotonic():
                return
            sid = event["start"]["streamSid"]
            break
    if not sid:
        return

    async def send(kind, **extra):
        await ws.send(json.dumps({"event": kind, "streamSid": sid, **extra}))

    async def play(audio):
        await send("media", media={"payload": base64.b64encode(audio).decode()})

    async def interrupt():
        await send("clear")

    async def hang_up():
        # Twilio echoes the mark once the goodbye has finished playing
        await send("mark", mark={"name": "bye"})

    async def read():
        async for msg in ws:
            event = json.loads(msg)
            if event["event"] == "media":
                await call.audio(mulaw_to_pcm(base64.b64decode(event["media"]["payload"])))
            elif event["event"] == "stop" or (event["event"] == "mark" and event["mark"]["name"] == "bye"):
                return

    call = Call("phone", 8000, {"type": "audio/pcmu"}, play, interrupt, hang_up)
    await run(call, ws, read)


async def monitor(ws):
    dashboards.add(ws)
    try:
        await ws.send(json.dumps(dict(type="toggle", krisp=state["krisp"] or not SHOW_RAW, dual=SHOW_RAW)))
        await ws.send(json.dumps(dict(type="bypass", armed=state["bypass_next"])))
        for call in list(active):
            t = call.take
            await ws.send(json.dumps(dict(type="call", id=t.id, source=call.source, paths=t.paths, lines=t.lines)))
        async for msg in ws:
            change = json.loads(msg)
            if "bypass_next" in change:
                state["bypass_next"] = change["bypass_next"] is True
                await publish(type="bypass", armed=state["bypass_next"])
                continue
            state["krisp"] = bool(change["krisp"]) or not SHOW_RAW
            for call in active:
                if not call.bypass:
                    call.take.log("route", call.talker())
            await publish(type="toggle", krisp=state["krisp"], dual=SHOW_RAW)
    finally:
        dashboards.discard(ws)


async def handler(ws):
    route = {"/ws": browser_call, "/monitor": monitor, "/twilio": phone_call}[ws.request.path]
    await route(ws)


def reply(status, reason, body=b"", kind="text/plain", **extra):
    headers = Headers({"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Content-Type": f"{kind}; charset=utf-8", "Connection": "close", "Content-Length": str(len(body)), **extra})
    return Response(status, reason, headers, body)


def from_twilio(request):
    token = os.getenv("TWILIO_AUTH_TOKEN", "")
    digest = hmac.new(token.encode(), (PUBLIC_URL + request.path).encode(), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode()
    return bool(token) and hmac.compare_digest(request.headers.get("X-Twilio-Signature", ""), expected)


def is_local(request):
    host = request.headers.get("Host", "").split(":")[0]
    return HOST == "localhost" and host == "localhost"


def logged_in(request):
    return bool(PASSWORD) and any(
        hmac.compare_digest(part.strip().encode(), f"session={COOKIE}".encode())
        for part in request.headers.get("Cookie", "").split(";")
    )


def password_ok(request):
    kind, _, value = request.headers.get("Authorization", "").partition(" ")
    if kind != "Basic" or not PASSWORD:
        return False
    try:
        given = base64.b64decode(value, validate=True).decode().partition(":")[2]
    except ValueError:
        return False
    return hmac.compare_digest(given.encode(), PASSWORD.encode())


def recording(path):
    # /recordings lists the files, /recordings/<name> downloads one
    name = path.removeprefix("/recordings").strip("/")
    if name == "list":
        ids = sorted((p.parent.name for p in RECORDINGS.glob("*/take.zip")), reverse=True)
        return reply(200, "OK", json.dumps(ids).encode(), "application/json")
    if re.fullmatch(r"[0-9]{8}-[0-9]{6}-(phone|browser)-[a-f0-9]{6}/((caller|agent)-(raw|clean)\.wav|[a-z-]+\.json|take\.zip)", name):
        file = RECORDINGS / name
        if file.is_file():
            if file.suffix == ".zip":
                return reply(200, "OK", file.read_bytes(), "application/zip",
                             **{"Content-Disposition": f'attachment; filename="{file.parent.name}.zip"'})
            return reply(200, "OK", file.read_bytes(), "audio/wav" if name.endswith(".wav") else "application/json")
    if not name:
        files = sorted(RECORDINGS.glob("*.wav"), key=lambda f: f.stat().st_mtime, reverse=True)
        links = "".join(f'<p><a href="/recordings/{p.parent.name}/take.zip">{p.parent.name}.zip</a></p>'
                        for p in sorted(RECORDINGS.glob("*/take.zip"), reverse=True))
        links += "".join(f'<p><a href="/recordings/{f.name}">{f.name}</a></p>' for f in files)
        return reply(200, "OK", f"<h2>Recordings</h2>{links or 'None yet'}".encode(), "text/html")
    file = RECORDINGS / name
    if not re.fullmatch(r"[\w-]+\.wav", name) or not file.is_file():
        return reply(404, "Not Found", b"Not found")
    return reply(200, "OK", file.read_bytes(), "audio/wav",
                 **{"Content-Disposition": f'attachment; filename="{name}"'})


def http(connection, request):
    path = request.path.split("?")[0]
    if path == "/health":
        return reply(200, "OK", b"ok")
    if path == "/voice":
        # Twilio appends GET parameters. Verify the signature over the full, unmodified request path.
        if not PUBLIC_URL.startswith("https://"):
            return reply(403, "Forbidden", b"Check the public URL")
        # Twilio's webhook (set it to HTTP GET)
        if not from_twilio(request):
            return reply(403, "Forbidden", b"Not Twilio")
        token = secrets.token_urlsafe(16)
        now = time.monotonic()
        for old in [k for k, expiry in stream_tokens.items() if expiry <= now]:
            del stream_tokens[old]
        stream_tokens[token] = now + 60
        url = PUBLIC_URL.replace("https://", "wss://") + "/twilio"
        xml = (f"<Response><Connect><Stream url={quoteattr(url)}>"
               f"<Parameter name=\"token\" value={quoteattr(token)}/></Stream></Connect></Response>")
        return reply(200, "OK", xml.encode(), "text/xml")
    if path == "/twilio":
        return None if request.path == path else reply(404, "Not Found", b"Not found")
    if path in ("/ws", "/monitor"):
        origin = request.headers.get("Origin", "")
        expected = "http://" + request.headers["Host"] if is_local(request) else PUBLIC_URL
        if not expected or origin != expected or request.path != path:
            return reply(403, "Forbidden", b"Open the dashboard on this server")
        return None if logged_in(request) else reply(403, "Forbidden", b"Log in first")
    if path == "/recordings" or path.startswith("/recordings/"):
        return recording(path) if logged_in(request) else reply(403, "Forbidden", b"Log in first")
    if path == "/dashboard.js" and logged_in(request):
        return reply(200, "OK", (HERE / "dashboard.js").read_bytes(), "text/javascript")
    if path != "/":
        return reply(404, "Not Found", b"Not found")
    if not (logged_in(request) or password_ok(request)):
        return reply(401, "Unauthorized", b"Password needed", **{"WWW-Authenticate": 'Basic realm="demo"'})
    secure = "" if is_local(request) else "; Secure"
    return reply(200, "OK", (HERE / "index.html").read_bytes(), "text/html",
                 **{"Set-Cookie": f"session={COOKIE}; HttpOnly; SameSite=Strict; Path=/{secure}"})


async def main():
    missing = [k for k in ("KRISP_API_KEY", "XAI_API_KEY", "DASHBOARD_PASSWORD") if not os.getenv(k)]
    if HOST != "localhost" and not os.getenv("TWILIO_AUTH_TOKEN"):
        missing.append("TWILIO_AUTH_TOKEN")
    if missing:
        raise SystemExit(f"Add these to your .env: {', '.join(missing)}")
    async with websockets.serve(handler, HOST, PORT, process_request=http):
        print(f"Open http://localhost:{PORT}", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
