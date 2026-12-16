"""One take per call. Times use the server's monotonic clock."""
import json
import math
import secrets
import time
import wave
from array import array
from collections import deque
from pathlib import Path
from zipfile import ZipFile


def bundle(folder):
    target = folder / 'take.zip'
    with ZipFile(folder / "take.tmp", 'w') as archive:
        for f in sorted(folder.iterdir()):
            if f.suffix in ('.wav', '.json'):
                archive.write(f, f.name)
    (folder / "take.tmp").replace(target)
    return target


class Take:
    def __init__(self, root, source, rate, paths):
        self.id = time.strftime('%Y%m%d-%H%M%S-') + source + '-' + secrets.token_hex(3)
        self.folder = Path(root) / self.id
        self.folder.mkdir(parents=True)
        self.rate = rate
        self.start = time.monotonic()
        self.paths = paths
        self.events = []
        self.tracks = {}
        self.lines = {p: [] for p in paths}
        self.stats = {p: dict(speech=0, overlaps=0, clears=0, cancelled=0, responses=0) for p in paths}
        self.pending = deque()
        self.delays = []
        self.end = {p: 0 for p in paths}
        self.play_until = 0
        self.levels = {'raw': 0, 'clean': 0}
        self.last_update = -100
        self.first_input = None
        callers = ['caller-raw']
        if 'clean' in paths:
            callers.append('caller-clean')
        for name in callers + ['agent-' + p for p in paths]:
            w = wave.open(str(self.folder / (name + '.wav')), 'wb')
            w.setparams((1, 2, rate, 0, 'NONE', ''))
            self.tracks[name] = w

    def now(self):
        return round((time.monotonic() - self.start) * 1000)

    def log(self, kind, path=None, **data):
        item = dict(ms=self.now(), kind=kind, path=path, **data)
        self.events.append(item)
        return item

    def caller(self, path, pcm):
        now = self.now()
        n = len(pcm) // 2
        if path == 'raw':
            if self.first_input is None:
                self.first_input = now
            if 'clean' in self.paths:
                self.pending.append((now, n))
        else:
            while n and self.pending:
                sent, size = self.pending.popleft()
                if n < size:
                    self.pending.appendleft((sent, size - n))
                else:
                    self.delays.append(now - sent)
                n = max(0, n - size)
        self.tracks['caller-' + path].writeframesraw(pcm)
        samples = array('h', pcm)
        if samples:
            self.levels[path] = max(self.levels[path], max(map(abs, samples)) / 32768)

    def generated(self, path, pcm, response):
        w = self.tracks['agent-' + path]
        # Queue fast chunks consecutively. Preserve silence between replies.
        gap = max(0, self.now() * self.rate // 1000 - w.tell())
        if gap:
            w.writeframesraw(bytes(gap * 2))
        self.log('generated', path, response=response, sample=w.tell(), samples=len(pcm)//2)
        w.writeframesraw(pcm)
        self.end[path] = w.tell() * 1000 / self.rate

    def sent(self, path, samples):
        self.play_until = max(self.now(), self.play_until) + samples * 1000 / self.rate
        self.log('sent', path, samples=samples)

    def speech(self, path, selected):
        stats = self.stats[path]
        stats['speech'] += 1
        overlap = self.now() < self.end[path]
        stats['overlaps'] += int(overlap)
        self.log('speech_started', path, estimated_overlap=overlap)
        if selected:
            queued = self.now() < self.play_until
            stats['clears'] += int(queued)
            self.log('clear', path, estimated_queued=queued)
            self.play_until = 0

    def text(self, path, role, text, key):
        lines = self.lines[path]
        if role == 'agent' and lines and lines[-1]['key'] == key and lines[-1]['role'] == role:
            lines[-1]['text'] += text
        else:
            lines.append(dict(ms=self.now(), role=role, text=text, key=key))
        return lines[-1]

    def save(self):
        samples = {name: w.tell() for name, w in self.tracks.items()}
        for w in self.tracks.values():
            w.close()
        delays = sorted(self.delays)
        summary = dict(id=self.id, duration=self.now(), rate=self.rate, paths=self.paths,
                       krisp_bypassed="clean" not in self.paths,
                       stats=self.stats, samples=samples, first_input_ms=self.first_input,
                       routes=[e for e in self.events if e['kind']=='route'],
                       errors=[e for e in self.events if e['kind']=='error'],
                       latency_ms={str(p): delays[math.ceil(len(delays)*p/100)-1]
                                   for p in (50,95)} if delays else {})
        files = {'events': self.events, 'summary': summary}
        if 'clean' in self.paths:
            files['krisp-delay-ms'] = self.delays
        files.update({'transcript-'+p: lines for p, lines in self.lines.items()})
        for name, data in files.items():
            (self.folder / (name+'.json')).write_text(json.dumps(data, indent=2))
        return summary
