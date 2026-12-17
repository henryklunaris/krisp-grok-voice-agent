import asyncio
import base64
import json
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path
from unittest.mock import patch

import server


class Socket:
    def __init__(self):
        self.inbox = asyncio.Queue()
        self.sent = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.inbox.get()

    async def send(self, value):
        self.sent.append(value)

    async def close(self):
        pass

    def event(self, kind, **values):
        self.inbox.put_nowait(json.dumps(dict(type=kind, **values)))


class Studio(unittest.IsolatedAsyncioTestCase):
    async def test_phone(self):
        with tempfile.TemporaryDirectory() as tmp:
            await self.exercise(Path(tmp), True, True)

    async def test_browser_single(self):
        with tempfile.TemporaryDirectory() as tmp:
            await self.exercise(Path(tmp), False, False)

    async def exercise(self, root, phone, dual):
        krisp, sink = Socket(), Socket()
        groks = [Socket() for _ in range(2 if dual else 1)]
        rate = 8000 if phone else 16000
        pcm = bytes(rate*6//100)
        with patch.multiple(server, SHOW_RAW=dual, RECORDINGS=root), \
             patch.object(server, 'connect_grok', side_effect=groks), \
             patch.object(server, 'connect_krisp', return_value=krisp):
            call = server.Call('phone' if phone else 'browser', rate, {}, sink.send, sink.close, sink.close)
            await call.start()
            await call.audio(pcm[:50])
            await call.audio(pcm[50:])
            self.assertEqual(krisp.sent, [pcm])
            krisp.inbox.put_nowait(pcm)
            for i, ws in enumerate(groks):
                data = bytes([i+1])*rate
                ws.event('conversation.item.input_audio_transcription.completed', transcript='hello')
                ws.event('response.created')
                ws.event('response.output_audio.delta', delta=base64.b64encode(data).decode())
                ws.event('response.output_audio_transcript.delta', delta='hi')
                ws.event('input_audio_buffer.speech_started')
                ws.event('response.done', response={'status':'cancelled'})
            await asyncio.sleep(.01)
            await call.close()
            self.assertEqual(sink.sent, [data])
            t = call.take
            self.assertEqual(t.stats['clean']['clears'], 1)
            if dual:
                self.assertEqual(t.stats['raw']['clears'], 0)
            for path in t.paths:
                self.assertEqual(t.stats[path]['cancelled'], 1)
                self.assertEqual(len(t.lines[path]), 2)
                with wave.open(str(t.folder / f'agent-{path}.wav')) as w:
                    self.assertEqual(w.getframerate(), rate)
                    self.assertGreaterEqual(w.getnframes(), rate if phone else rate//2)
            self.assertEqual(len(t.delays), 1)
            with zipfile.ZipFile(t.folder/'take.zip') as z:
                self.assertIsNone(z.testzip())
                for name in z.namelist()+['take.zip']:
                    response=server.recording('/recordings/'+t.id+'/'+name)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.body, (t.folder/name).read_bytes())
            self.assertEqual(server.recording('/recordings/../server.py').status_code, 404)
            self.assertEqual(json.loads(server.recording('/recordings/list').body), [t.id])

    async def test_next_phone_bypasses_krisp_once(self):
        sink, raw, krisp = Socket(), Socket(), Socket()
        with tempfile.TemporaryDirectory() as tmp, \
             patch.multiple(server, RECORDINGS=Path(tmp), SHOW_RAW=True), \
             patch.dict(server.state, krisp=True, bypass_next=True), \
             patch.object(server, 'connect_grok', side_effect=[raw, Socket(), Socket()]) as grok, \
             patch.object(server, 'connect_krisp', return_value=krisp) as connect:
            call = server.Call('phone', 8000, {}, sink.send, sink.close, sink.close)
            await call.start()
            self.assertFalse(server.state['bypass_next'])
            connect.assert_not_called()
            grok.assert_awaited_once()
            self.assertEqual(call.talker(), 'raw')
            pcm = server.mulaw_to_pcm(bytes(range(160)))
            await call.audio(pcm)
            self.assertEqual(base64.b64decode(json.loads(raw.sent[0])['audio']), pcm)
            raw.event('response.output_audio.delta', delta='YQ==')
            await asyncio.sleep(.01)
            await call.close()
            self.assertEqual(sink.sent, [b'a'])
            with zipfile.ZipFile(call.take.folder/'take.zip') as z:
                self.assertTrue(json.loads(z.read('summary.json'))['krisp_bypassed'])
                self.assertFalse(any('clean' in f or 'delay' in f for f in z.namelist()))
                with wave.open(z.open('caller-raw.wav')) as w:
                    self.assertEqual(w.readframes(160), pcm)
            normal = server.Call('phone', 8000, {}, sink.send, sink.close, sink.close)
            await normal.start()
            connect.assert_awaited_once()
            self.assertEqual(normal.talker(), 'clean')
            self.assertEqual(set(normal.groks), {'raw', 'clean'})
            await normal.close()


class Access(unittest.TestCase):
    def request(self, path, **headers):
        from websockets.http11 import Request
        return server.http(None, Request(path, server.Headers({"Host": "demo.example", **headers})))

    def test_dashboard_and_recordings(self):
        with patch.multiple(server, HOST="0.0.0.0", PASSWORD="test-only"):
            self.assertEqual(self.request("/").status_code, 401)
            self.assertEqual(self.request("/recordings/list").status_code, 403)
            login = base64.b64encode(b"user:test-only").decode()
            dashboard = self.request("/", Authorization="Basic " + login)
            self.assertEqual(dashboard.status_code, 200)
            cookie = dashboard.headers["Set-Cookie"].split(";")[0]
            with tempfile.TemporaryDirectory() as tmp, patch.object(server, "RECORDINGS", Path(tmp)):
                self.assertEqual(self.request("/recordings/list", Cookie=cookie).body, b"[]")
            self.assertEqual(self.request("/health").body, b"ok")

    def test_dashboard_origin(self):
        with patch.multiple(server, PASSWORD="test-only", PUBLIC_URL="https://demo.example"):
            cookie = "session=" + server.COOKIE
            self.assertIsNone(self.request("/monitor", Cookie=cookie, Origin=server.PUBLIC_URL))
            self.assertEqual(self.request("/monitor", Cookie=cookie, Origin="https://other.example").status_code, 403)

    def test_phone_instructions(self):
        import hashlib
        import hmac
        import os
        import xml.etree.ElementTree as ET
        with patch.dict(os.environ, TWILIO_AUTH_TOKEN="test-only"), patch.multiple(
            server, PUBLIC_URL="https://demo.example", stream_tokens={}
        ):
            self.assertEqual(self.request("/voice").status_code, 403)
            for path in ("/voice", "/voice?CallSid=CA123&From=%2B15551112222&To=%2B15553334444",
                         "/voice?ErrorCode=11200&ErrorUrl=https%3A%2F%2Fdemo.example%2Fvoice"):
                with self.subTest(path=path):
                    signed_url = (server.PUBLIC_URL + path).encode()
                    digest = hmac.new(b"test-only", signed_url, hashlib.sha1).digest()
                    headers = {"X-Twilio-Signature": base64.b64encode(digest).decode()}
                    self.assertEqual(self.request(path + ("&" if "?" in path else "?") + "Extra=1", **headers).status_code, 403)
                    response = self.request(path, **headers)
                    self.assertEqual(response.status_code, 200)
                    stream = ET.fromstring(response.body).find("Connect/Stream")
                    self.assertEqual(stream.get("url"), "wss://demo.example/twilio")
                    self.assertIn(stream.find("Parameter").get("value"), server.stream_tokens)
