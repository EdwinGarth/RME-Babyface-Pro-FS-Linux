#!/usr/bin/env python3
# Copyright (C) 2026 Edwin Garth
# SPDX-License-Identifier: GPL-3.0-or-later
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version.  It is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; see the LICENSE file for details.
"""Babyface Pro FS control panel and recorder.

Serves a local web interface that:
  * reads and changes the device's ALSA mixer controls (gain, 48V, pad,
    line sensitivity, clock, S/PDIF, the routing mixer),
  * captures audio continuously for live level meters,
  * records selected inputs to 24-bit WAV with instant re-takes.

Standard library only.  Run:  ./babyface.py        (real device)
                              ./babyface.py --demo (simulated device)
"""
import argparse
import array
import json
import collections
import fcntl
import math
import operator
import os
import queue
import re
import shutil
import struct
import subprocess
import threading
import time
import wave
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

APP = Path(__file__).resolve().parent
STATE_FILE = APP / "state.json"
BPS = {"S32_LE": 4, "S24_3LE": 3, "S16_LE": 2}
# Audio is read from the device in 10 ms pieces (so listening can be prompt) and
# handled for meters and recording in blocks of five pieces, i.e. 50 ms.
PIECE_HZ = 100
PIECES = 5
STD_RATES = [44100, 48000, 88200, 96000, 176400, 192000]
INPUTS = ["AN1", "AN2", "IN3", "IN4", "AS1", "AS2",
          "ADAT3", "ADAT4", "ADAT5", "ADAT6", "ADAT7", "ADAT8"]
OUTPUTS = ["AN1", "AN2", "PH3", "PH4", "AS1", "AS2",
           "ADAT3", "ADAT4", "ADAT5", "ADAT6", "ADAT7", "ADAT8"]


def channel_names(nch):
    if nch in (12, 8, 6, 4, 2):
        return INPUTS[:nch]
    return [f"Ch {i + 1}" for i in range(nch)]


# ---------------------------------------------------------------- settings

class Store:
    """Settings, take metadata and presets, persisted to state.json."""

    def __init__(self, path=STATE_FILE):
        self.path = path
        self.lock = threading.RLock()
        self.d = {
            "config": {
                "outdir": str(Path.home() / "Music" / "Recordings"),
                "prefix": "recording",
                "rate": 48000,
                "channels": [0, 1],
                "monitor": True,
                "preroll": 0,
                "autosend": False,
            },
            "meta": {},
            "presets": {},
            "desired": {},   # every device setting made from this panel, by control name
            "ui": {},        # interface-side mixer state (mutes, dim, ...)
        }
        self.dirty = False
        try:
            saved = json.loads(self.path.read_text())
            for k in self.d:
                if isinstance(saved.get(k), dict):
                    self.d[k].update(saved[k])
        except (OSError, ValueError):
            pass

    def save(self):
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.d, indent=1))
            tmp.replace(self.path)

    def touch(self):
        """Mark for saving soon (used for rapid changes such as fader drags)."""
        self.dirty = True

    def autosave(self):
        while True:
            time.sleep(1)
            if self.dirty:
                self.dirty = False
                try:
                    self.save()
                except OSError:
                    pass

    @property
    def cfg(self):
        return self.d["config"]

    def outdir(self):
        return Path(self.cfg["outdir"]).expanduser()


# ---------------------------------------------------------------- backends

def parse_amixer(txt):
    """Parse `amixer contents` into a list of control dicts."""
    ctls, cur = [], None
    for line in txt.splitlines():
        if line.startswith("numid="):
            m = re.match(r"numid=(\d+),iface=(\w+),name=(['\"])(.*)\3(?:,index=(\d+))?", line)
            if not m:
                cur = None
                continue
            cur = {"numid": int(m[1]), "iface": m[2], "name": m[4],
                   "index": int(m[5] or 0), "type": "", "rw": False,
                   "items": [], "values": []}
            ctls.append(cur)
        elif cur is None:
            continue
        elif line.startswith("  ; type="):
            kv = dict(p.split("=", 1) for p in line[4:].split(",") if "=" in p)
            cur["type"] = kv.get("type", "")
            cur["rw"] = "w" in kv.get("access", "")[:2]
            for k in ("min", "max", "step"):
                if k in kv:
                    try:
                        cur[k] = int(kv[k])
                    except ValueError:
                        pass
        elif line.startswith("  ; Item #"):
            m = re.match(r"  ; Item #\d+ '(.*)'", line)
            cur["items"].append(m[1] if m else line[4:])
        elif line.startswith("  : values="):
            vals = []
            for v in line[11:].split(","):
                if v in ("on", "off"):
                    vals.append(v == "on")
                else:
                    try:
                        vals.append(int(v))
                    except ValueError:
                        vals.append(v)
            cur["values"] = vals
    return ctls


def ckey(c):
    return f"{c['name']}#{c['index']}"


def is_level(c):
    return c["type"] == "INTEGER" and c.get("max", 0) > 1000


# A bug in the kernel driver (seen in 7.0; snd_bbfpro_vol_put): each mixer level
# control keeps "cell number | value << 9" in one word but reads the cell number
# back with a 10-bit mask, so the lowest bit of the last value written becomes
# part of the cell number.  After an ODD value has been written to a routing
# control, every later write to that control goes to cell+512, i.e. nowhere
# useful, until the device is plugged in again.  The control still reads back
# as if it had worked (with its lowest bit set).  Output levels ("Main-Out")
# live at cells where that bit is set anyway, so they are unaffected apart from
# always reading back odd.
# So: only ever write even values to level controls (half of 1/32768th of full
# scale is inaudible), and treat a routing control that reads odd as stuck.

def is_route(c):
    return is_level(c) and c["name"].endswith(" Playback Volume")


def stuck(c):
    """A routing control the driver bug has already broken: writes no longer
    reach the device until it is unplugged and plugged back in."""
    return is_route(c) and any(int(v) & 1 for v in c["values"])


def safe(c, vals):
    """The values as they may be written: level controls only get even ones."""
    return [int(v) & ~1 for v in vals] if is_level(c) else list(vals)


def same(c, want):
    """Does the driver's remembered value match what we want?  (Level controls
    can read back with the lowest bit set; see the note above.)"""
    have = c["values"]
    if len(have) != len(want):
        return False
    if is_level(c):
        return [int(v) | 1 for v in have] == [int(v) | 1 for v in want]
    return [int(v) for v in have] == [int(v) for v in want]


def nudged(c, want):
    """Two writes that guarantee the value really reaches the device: the
    driver skips a write that equals its remembered value."""
    if is_level(c):
        v = int(want[0]) & ~1
        return [(c["numid"], [v - 2 if v >= 2 else 2]), (c["numid"], [v])]
    v = int(want[0])
    return [(c["numid"], [v - 1 if v > 0 else 1]), (c["numid"], [v])]


def send_all(backend, dev, desired):
    """Send every remembered setting to the device.  Gains go first and the
    output levels last, because changing a gain disturbs the output levels
    until they are written again (a known quirk of the device)."""
    def order(c):
        return 0 if c["name"].endswith(" Gain") else 2 if c["name"].startswith("Main-Out ") else 1
    sets, n = [], 0
    for c in sorted(backend.controls(dev), key=order):
        want = desired.get(ckey(c))
        if want is None or not c["rw"] or c["iface"] != "MIXER" or len(want) != len(c["values"]):
            continue
        if stuck(c):
            continue    # would not reach the device; see the driver note above
        n += 1
        if c["type"] == "INTEGER":
            sets += nudged(c, want)
        else:
            sets.append((c["numid"], want))
    if sets:
        backend.set(dev, sets)
    return n


class AlsaBackend:
    demo = False

    def detect(self):
        try:
            txt = Path("/proc/asound/cards").read_text()
        except OSError:
            return None
        for m in re.finditer(r"^\s*(\d+) \[(\S+)\s*\]: (.*)\n\s+(.*)$", txt, re.M):
            card = int(m[1])
            usbid = ""
            try:
                usbid = Path(f"/proc/asound/card{card}/usbid").read_text().strip()
            except OSError:
                pass
            if "babyface" in m[0].lower() or usbid.startswith("2a39:"):
                return {"card": card, "id": m[2],
                        "name": m[4].split(" at ")[0].strip(), "usbid": usbid}
        return None

    def caps(self, dev):
        """Capture capabilities: {rate: (channels, format)} from stream0."""
        rates = {}
        try:
            txt = Path(f"/proc/asound/card{dev['card']}/stream0").read_text()
        except OSError:
            txt = ""
        sect, cur, alts = None, None, []
        for line in txt.splitlines():
            s = line.strip()
            if s.startswith("Playback:"):
                sect, cur = "p", None
            elif s.startswith("Capture:"):
                sect, cur = "c", None
            elif s.startswith("Interface "):
                cur = {}
                if sect == "c":
                    alts.append(cur)
            elif cur is not None and ":" in s:
                k, v = s.split(":", 1)
                cur[k.strip()] = v.strip()
        for a in alts:
            fmt = a.get("Format", "")
            try:
                ch = int(a.get("Channels", "0"))
            except ValueError:
                continue
            if fmt not in BPS or not ch:
                continue
            rtxt = a.get("Rates", "")
            nums = [int(n) for n in re.findall(r"\d+", rtxt)]
            if "-" in rtxt and len(nums) == 2:
                nums = [r for r in STD_RATES if nums[0] <= r <= nums[1]]
            for r in nums:
                if ch > rates.get(r, (0, ""))[0]:
                    rates[r] = (ch, fmt)
        return rates or {44100: (2, "S24_3LE"), 48000: (2, "S24_3LE")}

    def open(self, dev, rate, nch, fmt):
        return AlsaCapture(dev["card"], rate, nch, fmt)

    def controls(self, dev):
        r = subprocess.run(["amixer", "-c", str(dev["card"]), "contents"],
                           capture_output=True, text=True, timeout=10)
        return parse_amixer(r.stdout)

    def set(self, dev, sets):
        lines = []
        for numid, vals in sets:
            v = ",".join(("on" if x else "off") if isinstance(x, bool) else str(int(x))
                         for x in vals)
            lines.append(f"cset numid={int(numid)} {v}\n")
        r = subprocess.run(["amixer", "-c", str(dev["card"]), "-q", "-s"],
                           input="".join(lines), capture_output=True, text=True, timeout=20)
        if r.returncode:
            raise RuntimeError(r.stderr.strip() or "amixer failed")


class AlsaCapture:
    def __init__(self, card, rate, nch, fmt):
        self.rate, self.nch, self.fmt = rate, nch, fmt
        self.xruns = 0
        self.log = []
        self.need = (rate // PIECE_HZ) * nch * BPS[fmt]
        self.p = subprocess.Popen(
            ["arecord", "-q", "-D", f"hw:{card},0", "-t", "raw", "-f", fmt,
             "-c", str(nch), "-r", str(rate), "--buffer-time=500000", "--period-time=10000"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self._stderr, daemon=True).start()

    def _stderr(self):
        for raw in self.p.stderr:
            line = raw.decode(errors="replace").strip()
            if "overrun" in line or "xrun" in line:
                self.xruns += 1
            elif line:
                self.log = (self.log + [line])[-4:]

    def read(self):
        data = self.p.stdout.read(self.need)
        if len(data) < self.need:
            return None
        if self.fmt == "S32_LE":
            return data
        out = bytearray(len(data) // BPS[self.fmt] * 4)
        if self.fmt == "S24_3LE":
            out[1::4], out[2::4], out[3::4] = data[0::3], data[1::3], data[2::3]
        else:
            out[2::4], out[3::4] = data[0::2], data[1::2]
        return bytes(out)

    def error(self):
        time.sleep(0.1)
        return " ".join(self.log) or "capture stopped unexpectedly"

    def close(self):
        if self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(2)
            except subprocess.TimeoutExpired:
                self.p.kill()


class DemoBackend:
    """Simulated Babyface so the interface can be tried without hardware."""
    demo = True

    def __init__(self):
        self.ctls = []
        self.device = {}

        def add(name, typ, values, **kw):
            self.ctls.append({"numid": len(self.ctls) + 1, "iface": "MIXER", "name": name,
                              "index": 0, "type": typ, "rw": True, "items": [],
                              "values": values, **kw})
        add("Sample Clock Source", "ENUMERATED", [0], items=["AutoSync", "Internal"])
        add("IEC958 Pro Mask", "BOOLEAN", [False])
        add("IEC958 Emphasis", "BOOLEAN", [False])
        add("IEC958 Switch", "BOOLEAN", [False])
        for n in ("Mic-AN1 48V", "Mic-AN2 48V"):
            add(n, "BOOLEAN", [False])
        for n in ("Line-IN3 Sens.", "Line-IN4 Sens."):
            add(n, "ENUMERATED", [0], items=["-10dBV", "+4dBu"])
        for n in ("Mic-AN1 PAD", "Mic-AN2 PAD"):
            add(n, "BOOLEAN", [False])
        add("Mic-AN1 Gain", "INTEGER", [30], min=0, max=65, step=1)
        add("Mic-AN2 Gain", "INTEGER", [30], min=0, max=65, step=1)
        add("Line-IN3 Gain", "INTEGER", [0], min=0, max=18, step=1)
        add("Line-IN4 Gain", "INTEGER", [0], min=0, max=18, step=1)
        for o in OUTPUTS:
            add(f"Main-Out {o}", "INTEGER", [1], min=0, max=65536, step=0)
        for o in OUTPUTS:
            for i, inp in enumerate(INPUTS):
                add(f"{'Mic' if i < 2 else 'Line'}-{inp}-{o} Playback Volume",
                    "INTEGER", [0], min=0, max=65536, step=1)
            for src in OUTPUTS:
                add(f"PCM-{src}-{o} Playback Volume", "INTEGER",
                    [32768 if src == o else 0], min=0, max=65536, step=1)

    def detect(self):
        return {"card": -1, "id": "Demo", "name": "Babyface Pro FS (simulated)", "usbid": ""}

    def caps(self, dev):
        return {r: (12, "S24_3LE") for r in STD_RATES}

    def open(self, dev, rate, nch, fmt):
        return DemoCapture(self, rate, nch)

    def controls(self, dev):
        return json.loads(json.dumps(self.ctls))

    def set(self, dev, sets):
        """Behaves like the real driver, bug included (see the note at stuck()):
        self.device is what the simulated Babyface actually received."""
        for numid, vals in sets:
            c = self.ctls[int(numid) - 1]
            if not is_level(c):
                c["values"] = list(vals)
                continue
            v, old = int(vals[0]), c["values"][0]
            if v == old:
                continue                       # the driver skips an unchanged value
            if c["name"].startswith("Main-Out "):
                self.device[c["name"]] = v
                c["values"] = [v | 1]
            elif old & 1:
                c["values"] = [v | 1]          # misdirected: the device is not changed
            else:
                self.device[c["name"]] = v
                c["values"] = [v]

    def gain(self, ch):
        return 10 ** ((next(c for c in self.ctls if c["name"] == f"Mic-AN{ch + 1} Gain")["values"][0] - 30) / 20)


class DemoCapture:
    def __init__(self, backend, rate, nch):
        self.b, self.rate, self.nch, self.xruns = backend, rate, nch, 0
        self.chunk = rate // PIECE_HZ
        self.pos = 0
        self.next = time.monotonic()
        n = rate * 2
        self.loops = []
        for f0, ph in ((196.0, 0.0), (293.66, 1.3)):
            buf = array.array("f", bytes(4 * n))
            for i in range(n):
                t = i / rate
                env = 0.04 + 0.3 * abs(math.sin(math.pi * t + ph)) ** 3
                buf[i] = env * (math.sin(2 * math.pi * f0 * t)
                                + 0.4 * math.sin(4 * math.pi * f0 * t + ph))
            self.loops.append(buf)

    def read(self):
        self.next += 1 / PIECE_HZ
        d = self.next - time.monotonic()
        if d > 0:
            time.sleep(d)
        n = self.chunk
        out = array.array("i", bytes(4 * n * self.nch))
        for c, loop in enumerate(self.loops):
            g = self.b.gain(c) * 2147483647
            seg = loop[self.pos:self.pos + n]
            out[c::self.nch] = array.array(
                "i", [int(max(-2147483648, min(2147483647, s * g))) for s in seg])
        self.pos = (self.pos + n) % (len(self.loops[0]) - n)
        return out.tobytes()

    def error(self):
        return "demo capture stopped"

    def close(self):
        pass


# ---------------------------------------------------------------- recording

class WavWriter:
    """24-bit WAV writer.  The header is refreshed while recording, so a crash
    still leaves a playable file, and it switches to RF64 beyond 4 GB."""
    HDR = 80

    def __init__(self, path, nch, rate):
        self.path, self.nch, self.rate, self.data = path, nch, rate, 0
        self.f = open(path, "xb")
        self.f.write(self._header())

    def _header(self):
        blk, d = self.nch * 3, self.data
        fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, self.nch, self.rate,
                          self.rate * blk, blk, 24)
        if d + self.HDR - 8 <= 0xFFFFFFFF:
            return (b"RIFF" + struct.pack("<I", d + self.HDR - 8) + b"WAVE"
                    + struct.pack("<4sI28x", b"JUNK", 28) + fmt
                    + struct.pack("<4sI", b"data", d))
        return (b"RF64\xff\xff\xff\xffWAVE"
                + struct.pack("<4sIQQQI", b"ds64", 28, d + self.HDR - 8, d, d // blk, 0)
                + fmt + b"data\xff\xff\xff\xff")

    def write(self, b):
        self.f.write(b)
        self.data += len(b)

    def sync(self):
        self.f.seek(0)
        self.f.write(self._header())
        self.f.seek(0, 2)
        self.f.flush()

    def close(self):
        self.sync()
        self.f.close()


def player_cmd(rate):
    """Command that plays raw 32-bit stereo from stdin on the computer's default
    sound output (PipeWire or PulseAudio), whatever that is: Bluetooth included."""
    if shutil.which("pacat"):
        return ["pacat", "--playback", "--raw", "--format=s32le", f"--rate={rate}",
                "--channels=2", "--latency-msec=30", "--client-name=Babyface panel",
                "--stream-name=Microphone monitor"]
    if shutil.which("pw-cat"):
        return ["pw-cat", "--playback", "--raw", "--format", "s32", "--rate", str(rate),
                "--channels", "2", "--latency", "30ms", "-"]
    if shutil.which("aplay"):
        return ["aplay", "-q", "-t", "raw", "-f", "S32_LE", "-r", str(rate), "-c", "2",
                "--buffer-time=60000", "-"]
    return None


def default_output():
    """Name of the computer's current default sound output, for display."""
    try:
        cur = subprocess.run(["pactl", "get-default-sink"], capture_output=True,
                             text=True, timeout=3).stdout.strip()
        sinks = json.loads(subprocess.run(["pactl", "--format=json", "list", "sinks"],
                                          capture_output=True, text=True, timeout=3).stdout)
        for k in sinks:
            if k.get("name") == cur:
                return {"name": k.get("description") or cur,
                        "bluetooth": cur.startswith("bluez"),
                        "babyface": "babyface" in cur.lower()}
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


class Listener:
    """Plays the recorded inputs on the computer's default sound output.

    This is a convenience, not zero-latency monitoring: the sound arrives late
    (noticeably so over Bluetooth).  It runs in its own thread, so a slow or
    stalled output can never hold up capture or recording; audio for the
    listener is dropped instead.

    Nothing may be allowed to queue up on the way to the player, because a
    backlog is never played off: it just becomes permanent extra delay.  (An
    output that takes a moment to wake, as Bluetooth does, would otherwise
    start several blocks behind and stay there.)  So the queue holds one block,
    the pipe to the player is shrunk to its minimum, and a block that has
    waited long enough to show we are a block behind is skipped to catch up.
    """
    STALE = 0.025   # seconds a block may wait before it is skipped

    def __init__(self, rate):
        cmd = player_cmd(rate)
        if not cmd:
            raise OSError("no audio player found (pacat, pw-cat or aplay)")
        self.rate = rate
        self.dead = False
        self.q = queue.Queue(maxsize=1)
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, bufsize=0)
        try:
            fcntl.fcntl(self.p.stdin.fileno(), fcntl.F_SETPIPE_SZ, 4096)
        except (OSError, AttributeError):
            pass
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            while True:
                item = self.q.get()
                if item is None:
                    break
                queued, data = item
                if time.monotonic() - queued > self.STALE:
                    continue
                self.p.stdin.write(data)
        except (OSError, ValueError):
            pass
        self.dead = True
        try:
            self.p.stdin.close()
        except OSError:
            pass

    def feed(self, a, nch, chans):
        ch = [c for c in chans if c < nch][:2] or [0]
        out = array.array("i", bytes(8 * (len(a) // nch)))
        out[0::2] = a[ch[0]::nch]       # first input in the left ear,
        out[1::2] = a[ch[-1]::nch]      # second in the right (one input: both ears)
        try:
            self.q.put_nowait((time.monotonic(), out.tobytes()))
        except queue.Full:
            pass

    def close(self):
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break
        self.q.put(None)
        self.p.terminate()


class Take:
    def __init__(self, path, chans, rate):
        self.path, self.chans, self.rate = path, chans, rate
        self.w = WavWriter(path, len(chans), rate)
        self.frames = 0
        self.peak = 0.0
        self.clips = 0
        self.last_sync = time.monotonic()

    def write(self, a, nch, peaks):
        k, n = len(self.chans), len(a) // nch
        sel = array.array("i", bytes(4 * k * n))
        for j, c in enumerate(self.chans):
            sel[j::k] = a[c::nch]
        b = sel.tobytes()
        out = bytearray(3 * k * n)
        out[0::3], out[1::3], out[2::3] = b[1::4], b[2::4], b[3::4]
        self.w.write(out)
        self.frames += n
        pk = max(peaks[c] for c in self.chans)
        self.peak = max(self.peak, pk)
        if pk >= 0.999999:
            self.clips += 1
        if time.monotonic() - self.last_sync > 2:
            self.w.sync()
            self.last_sync = time.monotonic()


class Engine(threading.Thread):
    def __init__(self, backend, store):
        super().__init__(daemon=True)
        self.backend, self.store = backend, store
        self.cv = threading.Condition()
        self.seq = 0
        self.rev = 0
        self.status = "disconnected"
        self.error = ""
        self.dev = None
        self.caps = {}
        self.nch = 0
        self.rate = 0
        self.peaks = []
        self.xruns = 0
        self.take = None
        self.cmds = queue.Queue()
        self.restart = threading.Event()
        self.ring = collections.deque()
        self.corr = None
        self.sent = 0
        self.listen = False     # never remembered between runs: it must be switched on deliberately
        self.listener = None

    # -- notifications
    def bump(self, rev=False):
        with self.cv:
            self.seq += 1
            if rev:
                self.rev += 1
            self.cv.notify_all()

    def set_status(self, status, error=None):
        if error is not None:
            self.error = error
        if status != self.status or error is not None:
            self.status = status
            self.bump(rev=True)

    # -- take handling (engine thread only)
    def _start_take(self, preroll=False):
        cfg = self.store.cfg
        chans = [c for c in cfg["channels"] if 0 <= c < self.nch] or list(range(min(2, self.nch)))
        outdir = self.store.outdir()
        try:
            outdir.mkdir(parents=True, exist_ok=True)
            prefix = re.sub(r"[^\w .-]", "_", cfg["prefix"]).strip() or "recording"
            base = f"{prefix}_{time.strftime('%Y-%m-%d_%H-%M-%S')}"
            path, n = outdir / f"{base}.wav", 1
            while path.exists():
                n += 1
                path = outdir / f"{base}_{n}.wav"
            self.take = Take(path, chans, self.rate)
            self.error = ""
            if preroll:
                for a, peaks in self.ring:
                    self.take.write(a, self.nch, peaks)
            self.ring.clear()
        except OSError as e:
            self.error = f"Cannot start recording: {e}"
        self.bump(rev=True)

    def _end_take(self, keep):
        t, self.take = self.take, None
        if not t:
            return
        try:
            t.w.close()
            if keep and t.frames:
                with self.store.lock:
                    self.store.d["meta"][t.path.name] = {
                        "peak": round(t.peak, 6), "clips": t.clips,
                        "channels": [channel_names(self.nch)[c] for c in t.chans]}
                self.store.save()
            else:
                discard(t.path)
        except OSError as e:
            self.error = f"Problem finishing take: {e}"
        self.bump(rev=True)

    def _commands(self, running):
        while True:
            try:
                cmd = self.cmds.get_nowait()
            except queue.Empty:
                return
            if not running:
                if cmd in ("start", "retake"):
                    self.error = "Cannot record: the Babyface is not available."
                    self.bump(rev=True)
                continue
            if cmd == "start" and not self.take:
                self._start_take(preroll=True)
            elif cmd == "stop":
                self._end_take(True)
            elif cmd == "discard":
                self._end_take(False)
            elif cmd == "retake":
                self._end_take(False)
                self._start_take()

    # -- main loop
    def run(self):
        while True:
            dev = self.backend.detect()
            if not dev:
                if self.dev:
                    self.dev = None
                self.set_status("disconnected")
                self._commands(False)
                time.sleep(1)
                continue
            if dev != self.dev:
                self.dev, self.caps = dev, self.backend.caps(dev)
                if self.store.cfg.get("autosend") and self.store.d["desired"]:
                    try:
                        self.sent = send_all(self.backend, dev, self.store.d["desired"])
                    except Exception as e:
                        self.error = f"Could not send saved settings: {e}"
                self.bump(rev=True)
            cfg = self.store.cfg
            if not cfg["monitor"] and self.cmds.empty():
                self.peaks = []
                self.set_status("standby")
                time.sleep(0.2)
                continue
            rate = cfg["rate"] if cfg["rate"] in self.caps else (
                48000 if 48000 in self.caps else sorted(self.caps)[0])
            nch, fmt = self.caps[rate]
            self.restart.clear()
            try:
                cap = self.backend.open(dev, rate, nch, fmt)
            except OSError as e:
                self.set_status("error", str(e))
                self._commands(False)
                time.sleep(2)
                continue
            self.rate, self.nch = rate, nch
            self.ring.clear()
            failed, first, pieces = False, True, []
            while not self.restart.is_set():
                piece = cap.read()
                if piece is not None:
                    if self.listen or self.listener:
                        pa = array.array("i")
                        pa.frombytes(piece)
                        self._listen(pa, nch, rate, cfg["channels"])
                    pieces.append(piece)
                    if len(pieces) < PIECES:
                        continue
                    data, pieces = b"".join(pieces), []
                else:
                    data = None
                if data is None:
                    failed = True
                    break
                if first:
                    first = False
                    self.set_status("running", "")
                a = array.array("i")
                a.frombytes(data)
                peaks = []
                for c in range(nch):
                    sl = a[c::nch]
                    peaks.append(min(1.0, max(max(sl), -min(sl)) / 2147483648))
                self._commands(True)
                if self.take:
                    try:
                        self.take.write(a, nch, peaks)
                    except OSError as e:
                        self.error = f"Write failed: {e}"
                        self._end_take(True)
                else:
                    keep = int(cfg.get("preroll", 0)) * 20
                    self.ring.append((a, peaks))
                    while len(self.ring) > keep:
                        self.ring.popleft()
                self.corr = self._correlation(a, nch, cfg["channels"])
                self.peaks, self.xruns = peaks, cap.xruns
                self.bump()
                if not cfg["monitor"] and not self.take and self.cmds.empty():
                    break
            err = cap.error() if failed else ""
            cap.close()
            self.stop_listening()
            self._end_take(True)
            if failed:
                if "busy" in err.lower():
                    err += (" — another program (often PipeWire) has the device open."
                            " Close it, or set the card's profile to Off in your sound settings.")
                self.peaks = []
                self.set_status("error", err)
                self._commands(False)
                time.sleep(2)

    def _listen(self, a, nch, rate, chans):
        if not self.listen:
            if self.listener:
                self.stop_listening()
            return
        if self.listener is None:
            try:
                self.listener = Listener(rate)
            except OSError as e:
                self.listen = False
                self.error = f"Cannot play through the computer: {e}"
                self.bump(rev=True)
                return
        if self.listener.dead:
            self.stop_listening()
            self.error = "The computer's sound output stopped accepting audio, so listening was switched off."
            self.bump(rev=True)
            return
        self.listener.feed(a, nch, chans)

    def stop_listening(self):
        self.listen = False
        if self.listener:
            self.listener.close()
            self.listener = None
            self.bump(rev=True)

    @staticmethod
    def _correlation(a, nch, chans):
        """Phase correlation of the first two recorded inputs: +1 mono-compatible,
        0 wide/unrelated, negative means the pair is partly out of phase."""
        ch = [c for c in chans if c < nch][:2]
        if len(ch) < 2:
            return None
        left = [v >> 8 for v in a[ch[0]::nch * 4]]
        right = [v >> 8 for v in a[ch[1]::nch * 4]]
        ll = sum(map(operator.mul, left, left))
        rr = sum(map(operator.mul, right, right))
        if ll < len(left) * 400 or rr < len(right) * 400:   # too quiet to mean anything
            return None
        return round(sum(map(operator.mul, left, right)) / math.sqrt(ll * rr), 3)

    def fast(self):
        t = self.take
        return {
            "s": self.status, "e": self.error, "rev": self.rev, "x": self.xruns, "c": self.corr, "l": self.listen,
            "p": [round(p, 5) for p in self.peaks],
            "r": {"name": t.path.name, "t": t.frames / t.rate, "bytes": t.w.data,
                  "peak": round(t.peak, 5), "clips": t.clips,
                  "ch": t.chans} if t else None,
        }


def discard(path):
    """Move a take into the 'discarded' subfolder instead of deleting it."""
    d = path.parent / "discarded"
    d.mkdir(exist_ok=True)
    dest, n = d / path.name, 1
    while dest.exists():
        n += 1
        dest = d / f"{path.stem}_{n}{path.suffix}"
    path.rename(dest)


_wav_cache = {}


def list_takes(outdir, meta, skip=None):
    takes = []
    try:
        files = [p for p in outdir.iterdir() if p.suffix.lower() == ".wav" and p.is_file()]
    except OSError:
        return takes
    for p in files:
        if p.name == skip:
            continue
        st = p.stat()
        key = (str(p), st.st_size, st.st_mtime)
        info = _wav_cache.get(key)
        if info is None:
            try:
                with wave.open(str(p), "rb") as w:
                    info = (w.getnframes() / w.getframerate(), w.getnchannels(),
                            w.getframerate(), w.getsampwidth() * 8)
            except Exception:
                info = (None, None, None, None)
            _wav_cache[key] = info
        takes.append({"name": p.name, "size": st.st_size, "mtime": st.st_mtime,
                      "dur": info[0], "nch": info[1], "rate": info[2], "bits": info[3],
                      **meta.get(p.name, {})})
    takes.sort(key=lambda t: t["mtime"], reverse=True)
    return takes


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ctls = []
    engine: Engine = None
    store: Store = None
    backend = None

    def log_message(self, *a):
        pass

    # -- helpers
    def _host_ok(self):
        host = self.headers.get("Host", "")
        name = host.rsplit(":", 1)[0]
        if name not in ("localhost", "127.0.0.1", "[::1]"):
            return False
        origin = self.headers.get("Origin")
        return not origin or urlparse(origin).netloc == host

    def _send(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _take_path(self, name):
        name = os.path.basename(name)
        if not name.lower().endswith(".wav") or name.startswith("."):
            return None
        p = self.store.outdir() / name
        return p if p.is_file() else None

    # -- GET
    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        path = urlparse(self.path).path
        if path == "/":
            return self._send(200, (APP / "ui" / "index.html").read_bytes(),
                              "text/html; charset=utf-8")
        if path == "/api/state":
            return self._send(200, self.full_state())
        if path == "/api/controls":
            try:
                return self._send(200, self.controls_view())
            except Exception as e:
                return self._send(500, {"error": str(e)})
        if path == "/api/events":
            return self.events()
        if path.startswith("/takes/"):
            return self.serve_take(unquote(path[7:]))
        self._send(404, {"error": "not found"})

    def controls_view(self):
        """Controls as the panel should show them: our remembered value where we
        have one (the driver cannot read the device), plus how many of those
        have not been sent since the device was connected."""
        dev = self.engine.dev
        ctls = self.backend.controls(dev) if dev else []
        Handler.ctls = ctls
        desired, pending, nstuck = self.store.d["desired"], 0, 0
        for c in ctls:
            c["stuck"] = stuck(c)
            nstuck += c["stuck"]
            want = desired.get(ckey(c))
            c["known"] = want is not None and len(want) == len(c["values"])
            if c["known"]:
                if not same(c, want):
                    pending += 1
                c["values"] = want
        return {"controls": ctls, "pending": pending, "remembered": len(desired),
                "stuck": nstuck, "ui": self.store.d["ui"]}

    def full_state(self):
        e, s = self.engine, self.store
        outdir = s.outdir()
        try:
            du = shutil.disk_usage(outdir if outdir.exists() else outdir.parent)
            disk = {"free": du.free, "total": du.total}
        except OSError:
            disk = None
        try:
            ndisc = sum(1 for p in (outdir / "discarded").iterdir() if p.suffix.lower() == ".wav")
        except OSError:
            ndisc = 0
        return {
            "device": e.dev, "demo": self.backend.demo, "status": e.status, "error": e.error,
            "rates": {str(r): c[0] for r, c in sorted(e.caps.items())},
            "rate": e.rate, "nch": e.nch, "chnames": channel_names(e.nch),
            "config": s.cfg, "outdir": str(outdir), "disk": disk, "discarded": ndisc,
            "takes": list_takes(outdir, s.d["meta"], e.take.path.name if e.take else None),
            "presets": sorted(s.d["presets"]), "rev": e.rev, "autosent": e.sent, "output": default_output(),
        }

    def events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        e, seq = self.engine, -1
        try:
            while True:
                with e.cv:
                    if e.seq == seq:
                        e.cv.wait(1.0)
                    seq = e.seq
                self.wfile.write(b"data: " + json.dumps(e.fast()).encode() + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def serve_take(self, name):
        p = self._take_path(name)
        if not p:
            return self._send(404, {"error": "not found"})
        size = p.stat().st_size
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if m and (m[1] or m[2]):
            if m[1]:
                start = int(m[1])
                end = min(int(m[2]), size - 1) if m[2] else size - 1
            else:
                start = max(0, size - int(m[2]))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- POST
    def do_POST(self):
        if not self._host_ok() or "json" not in self.headers.get("Content-Type", ""):
            return self._send(403, {"error": "forbidden"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})
        path = urlparse(self.path).path
        try:
            result = self.route(path, body)
        except (ValueError, KeyError, TypeError) as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        if result is None:
            return self._send(404, {"error": "not found"})
        self._send(200, result)

    def route(self, path, b):
        e, s = self.engine, self.store
        if path.startswith("/api/record/"):
            cmd = path.rsplit("/", 1)[1]
            if cmd not in ("start", "stop", "retake", "discard"):
                return None
            e.cmds.put(cmd)
            return {"ok": True}
        if path == "/api/control":
            if not e.dev:
                raise ValueError("device not connected")
            sets = [(int(x["numid"]), list(x["values"])) for x in b["sets"]]
            by_id = {c["numid"]: c for c in Handler.ctls}
            if any(n not in by_id for n, _ in sets):
                Handler.ctls = self.backend.controls(e.dev)
                by_id = {c["numid"]: c for c in Handler.ctls}
            sets = [(n, safe(by_id[n], vals)) for n, vals in sets]
            # Routes the driver bug has broken are remembered but not written.
            live = [(n, vals) for n, vals in sets if not by_id[n].get("stuck")]
            if b.get("force"):
                # Send even where the driver believes nothing has changed (it
                # skips a write equal to its remembered value, which after a
                # replug or a disturbed output level need not be the truth).
                wire = []
                for n, vals in live:
                    wire += nudged(by_id[n], vals) if by_id[n]["type"] == "INTEGER" else [(n, vals)]
                self.backend.set(e.dev, wire)
            else:
                self.backend.set(e.dev, live)
            gain = False
            with s.lock:
                for n, vals in sets:
                    c = by_id[n]
                    s.d["desired"][ckey(c)] = vals
                    gain = gain or c["name"].endswith(" Gain")
            if gain:
                # Device quirk: changing a preamp gain disturbs the output levels
                # until they are written again.  Rewrite the ones we have set.
                fix = []
                for c in Handler.ctls:
                    want = s.d["desired"].get(ckey(c))
                    if c["name"].startswith("Main-Out ") and want:
                        fix += nudged(c, want)
                if fix:
                    self.backend.set(e.dev, fix)
            s.touch()
            return {"ok": True}
        if path == "/api/listen":
            on = bool(b["on"])
            if on and e.status != "running":
                raise ValueError("the microphones aren't being listened to right now "
                                 "(check the Babyface is connected and live meters are on)")
            if on and not player_cmd(48000):
                raise ValueError("no audio player found (pacat, pw-cat or aplay)")
            e.listen = on
            e.bump(rev=True)
            return {"ok": True}
        if path == "/api/sync":
            if not e.dev:
                raise ValueError("device not connected")
            return {"ok": True, "count": send_all(self.backend, e.dev, s.d["desired"])}
        if path == "/api/ui":
            with s.lock:
                s.d["ui"].update(b["ui"])
            s.touch()
            return {"ok": True}
        if path == "/api/config":
            return self.set_config(b)
        if path == "/api/takes/delete":
            p = self._take_path(b["name"])
            if not p or (e.take and e.take.path == p):
                raise ValueError("no such take")
            discard(p)
            with s.lock:
                s.d["meta"].pop(p.name, None)
            s.save()
            e.bump(rev=True)
            return {"ok": True}
        if path == "/api/takes/rename":
            p = self._take_path(b["name"])
            new = re.sub(r"[^\w .()-]", "_", os.path.basename(str(b["new"]))).strip(" .")
            if not p or not new or (e.take and e.take.path == p):
                raise ValueError("cannot rename")
            if not new.lower().endswith(".wav"):
                new += ".wav"
            dest = p.parent / new
            if dest.exists():
                raise ValueError("a take with that name already exists")
            p.rename(dest)
            with s.lock:
                if p.name in s.d["meta"]:
                    s.d["meta"][new] = s.d["meta"].pop(p.name)
            s.save()
            e.bump(rev=True)
            return {"ok": True}
        if path == "/api/preset/save":
            name = str(b["name"]).strip()[:60]
            if not name:
                raise ValueError("give the setup a name")
            with s.lock:
                s.d["presets"][name] = json.loads(json.dumps(
                    {"desired": s.d["desired"], "ui": s.d["ui"]}))
            s.save()
            e.bump(rev=True)
            return {"ok": True}
        if path == "/api/preset/recall":
            preset = s.d["presets"][b["name"]]
            with s.lock:
                s.d["desired"] = json.loads(json.dumps(preset["desired"]))
                s.d["ui"] = json.loads(json.dumps(preset["ui"]))
            s.save()
            n = send_all(self.backend, e.dev, s.d["desired"]) if e.dev else 0
            return {"ok": True, "count": n, "sent": bool(e.dev)}
        if path == "/api/preset/delete":
            with s.lock:
                s.d["presets"].pop(b["name"], None)
            s.save()
            e.bump(rev=True)
            return {"ok": True}
        return None

    def set_config(self, b):
        e, s = self.engine, self.store
        cfg = s.cfg
        locked = {"rate", "channels", "outdir"} & set(b)
        if e.take and locked:
            raise ValueError("stop recording before changing this")
        if "outdir" in b:
            d = Path(str(b["outdir"]).strip()).expanduser()
            if not d.is_absolute():
                raise ValueError("folder must be an absolute path")
            d.mkdir(parents=True, exist_ok=True)
            cfg["outdir"] = str(d)
        if "prefix" in b:
            cfg["prefix"] = str(b["prefix"])[:80]
        if "channels" in b:
            ch = sorted({int(c) for c in b["channels"]})
            if not ch or ch[0] < 0 or ch[-1] > 63:
                raise ValueError("choose at least one input")
            cfg["channels"] = ch
        if "monitor" in b:
            cfg["monitor"] = bool(b["monitor"])
        if "autosend" in b:
            cfg["autosend"] = bool(b["autosend"])
        if "preroll" in b:
            cfg["preroll"] = max(0, min(30, int(b["preroll"])))
        if "rate" in b:
            r = int(b["rate"])
            if e.caps and r not in e.caps:
                raise ValueError("unsupported sample rate")
            if r != cfg["rate"]:
                cfg["rate"] = r
                e.restart.set()
        s.save()
        e.bump(rev=True)
        return {"ok": True}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8377)
    ap.add_argument("--demo", action="store_true", help="simulate the device")
    ap.add_argument("--no-browser", action="store_true", help="do not open a browser")
    args = ap.parse_args()

    # The demo keeps its own settings so test values can never reach a real device.
    store = Store(APP / "state-demo.json" if args.demo else STATE_FILE)
    if args.demo and not (APP / "state-demo.json").exists():
        store.cfg["outdir"] = str(APP / "demo-recordings")
    backend = DemoBackend() if args.demo else AlsaBackend()
    engine = Engine(backend, store)
    Handler.engine, Handler.store, Handler.backend = engine, store, backend
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.daemon_threads = True
    threading.Thread(target=store.autosave, daemon=True).start()
    engine.start()
    url = f"http://localhost:{args.port}/"
    print(f"Babyface control panel: {url}   (Ctrl+C to quit)")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.listen = False
        engine.cmds.put("stop")
        time.sleep(0.3)
        store.save()
        print("\nStopped.")


if __name__ == "__main__":
    main()
