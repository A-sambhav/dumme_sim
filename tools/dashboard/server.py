#!/usr/bin/env python3
"""Dumm-E dashboard: drive the real arm from a web page, no ROS needed.

  ml/.venv/bin/python tools/dashboard/server.py            # http://localhost:8080
  ml/.venv/bin/python tools/dashboard/server.py --port /dev/ttyUSB0 --host 0.0.0.0
  ml/.venv/bin/python tools/dashboard/server.py --selftest  # no hardware, prints PASS/FAIL

Owns the ground ESP32's serial port (so don't run ROS's controller or
find_person.py at the same time) and is the wrist camera's only viewer: it
re-serves the stream to any number of browser tabs at /cam/stream.

HTTP API (JSON):
  GET  /api/state                 link, pose, moving, skill, camera, mic, log
  POST /api/move   {"pose":[b,s,e,w]}  (clamped to config.json limits)
  POST /api/skill  {"name":"wave"}     home|wave|find_person|follow_hand|printer|hey_dumme|stop
  POST /api/say    {"text":"hey dummy"}  typed voice command
  POST /api/voice  raw 16 kHz mono int16 PCM  -> Vosk -> command
  POST /api/mic    {"on":true}          laptop-mic listener (arecord)
  POST /api/cam    {"quality":60,"mode":"half"}  JPEG quality 10-95; mode color|gray|half|half_gray
  POST /api/pose   {"name":"x","pose":[...]}  save a named pose (pose omitted = current)
  GET  /cam/stream  MJPEG,  GET /cam/snapshot.jpg
"""
import argparse
import collections
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
CONFIG = os.path.join(HERE, "config.json")
JOINTS = ("base", "shoulder", "elbow", "wrist")
VOSK_MODEL = os.path.join(ROOT, "ml/voice/models/vosk-model-small-en-us-0.15")
YOLO_PERSON = os.path.join(ROOT, "ml/models/yolov8n.pt")
YOLO_POSE = os.path.join(ROOT, "ml/models/yolov8n-pose.pt")
YOLO_SPAGHETTI = os.path.join(ROOT, "ml/spaghetti/models/spaghetti_yolov8n.pt")

LOG = collections.deque(maxlen=200)
LOG_SEQ = [0]


def log(msg):
    LOG_SEQ[0] += 1
    LOG.append({"n": LOG_SEQ[0], "t": time.strftime("%H:%M:%S"), "msg": str(msg)})
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def load_config():
    with open(CONFIG) as f:
        return json.load(f)


def save_config(cfg):
    tmp = CONFIG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.replace(tmp, CONFIG)


def clamp_pose(pose, limits):
    out = []
    for name, v in zip(JOINTS, pose):
        lo, hi = limits.get(name, [0, 180])
        out.append(int(round(max(lo, min(hi, float(v))))))
    return out


# --------------------------------------------------------------------- arm
class Arm:
    """Line protocol over the ground ESP32 (or the arm's own USB).

    One reader thread splits replies (OK/ERR/STATUS) from '#' chatter; one
    keeper thread (re)connects and polls '?' for the live pose.
    """

    def __init__(self, port, limits):
        self.want_port = port
        self.limits = limits
        self.ser = None
        self.port = None
        self.connected = False
        self.pose = [90, 90, 90, 90]   # last STATUS
        self.target = [90, 90, 90, 90]  # last command sent
        self.moving = False
        self.info = ""
        self.io_lock = threading.Lock()
        self.replies = collections.deque()
        self.reply_evt = threading.Condition()
        self.last_cmd = 0.0
        if port != "none":
            threading.Thread(target=self._keeper, daemon=True).start()

    # -- connection
    @staticmethod
    def candidates():
        return sorted(glob.glob("/dev/ttyUSB*")) + sorted(glob.glob("/dev/ttyACM*"))

    def _open(self, port):
        import serial
        ser = serial.Serial()
        ser.port, ser.baudrate, ser.timeout = port, 115200, 0.1
        ser.dtr = ser.rts = False
        ser.open()  # restarts the ground board
        return ser

    def _probe(self, port, wait=12.0):
        """Opens port and waits until the arm answers '?'. Returns the serial or None."""
        try:
            ser = self._open(port)
        except Exception as e:  # busy, permissions, gone
            log(f"{port}: {e}")
            return None
        end, nxt = time.time() + wait, 0.0
        buf = b""
        while time.time() < end:
            if time.time() > nxt:
                ser.write(b"?\n")
                nxt = time.time() + 1.0
            buf += ser.read(256)
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode(errors="replace").strip()
                if text.startswith("#"):
                    log(f"{port} {text}")
                m = re.match(r"#?\s*STATUS (\d+) (\d+) (\d+) (\d+)", text)
                if m:
                    self.pose = [int(v) for v in m.groups()]
                    self.target = list(self.pose)
                    self.info = text.lstrip("# ")
                    return ser
        ser.close()
        return None

    def _keeper(self):
        while True:
            if not self.connected:
                ports = self.candidates() if self.want_port == "auto" else [self.want_port]
                for p in ports:
                    log(f"looking for Dumm-E on {p} ...")
                    ser = self._probe(p)
                    if ser:
                        self.ser, self.port, self.connected = ser, p, True
                        log(f"connected on {p}: {self.info}")
                        threading.Thread(target=self._reader, daemon=True).start()
                        break
                else:
                    time.sleep(3.0)
                    continue
            # poll status when nobody else is talking
            if time.time() - self.last_cmd > 0.25:
                r = self.request("?")
                if r and r.startswith("STATUS"):
                    self._parse_status(r)
            time.sleep(0.3)

    def _drop(self, why):
        if self.connected:
            log(f"arm link lost: {why}")
        self.connected = False
        try:
            self.ser.close()
        except Exception:
            pass

    def _reader(self):
        ser, buf = self.ser, b""
        while self.connected and ser is self.ser:
            try:
                buf += ser.read(256)
            except Exception as e:
                self._drop(e)
                return
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                text = line.decode(errors="replace").strip()
                if not text:
                    continue
                if text.startswith("#"):
                    log(f"ground {text[1:].strip()}")
                    m = re.match(r"#\s*STATUS (\d+) (\d+) (\d+) (\d+)", text)
                    if m:
                        self._parse_status(text.lstrip("# "))
                    continue
                with self.reply_evt:
                    self.replies.append(text)
                    self.reply_evt.notify_all()

    def _parse_status(self, text):
        m = re.match(r"STATUS (\d+) (\d+) (\d+) (\d+) moving=(\d)", text)
        if m:
            self.pose = [int(v) for v in m.groups()[:4]]
            self.moving = m.group(5) == "1"
            self.info = text

    def request(self, line, timeout=0.6):
        """Sends one line, returns the reply line (or None)."""
        if not self.connected:
            return None
        with self.io_lock:
            with self.reply_evt:
                self.replies.clear()
            try:
                self.ser.write((line + "\n").encode())
            except Exception as e:
                self._drop(e)
                return None
            end = time.time() + timeout
            with self.reply_evt:
                while not self.replies and time.time() < end:
                    self.reply_evt.wait(end - time.time())
                return self.replies.popleft() if self.replies else None

    # -- motion
    def move(self, pose):
        pose = clamp_pose(pose, self.limits)
        self.last_cmd = time.time()
        r = self.request(" ".join(map(str, pose)))
        if r and r.startswith("OK"):
            self.target = pose
            self.moving = True
            return True, r
        return False, r or "no reply"

    def wait_still(self, timeout=6.0, stop=None):
        time.sleep(0.15)
        end = time.time() + timeout
        while time.time() < end and not (stop and stop.is_set()):
            r = self.request("?")
            if r and r.startswith("STATUS"):
                self._parse_status(r)
                if not self.moving:
                    return
            time.sleep(0.05)


# ------------------------------------------------------------------ camera
class Camera:
    """Single reader of the ESP32-CAM MJPEG stream; fans frames out."""

    def __init__(self, url):
        self.url = url
        self.jpeg = None
        self.stamp = 0.0
        self.seq = 0
        self.overlay = None
        self.overlay_until = 0.0
        self.cond = threading.Condition()
        self.fps = 0.0
        self.times = collections.deque(maxlen=15)
        self.transport = None   # "udp" | "http"
        self.udp_last = 0.0     # last complete UDP frame
        self.settings = {}  # from the camera's /control: quality, encode_ms, kb
        m = re.match(r"(https?://([^/:]+))", url or "")
        self.base = m.group(1) if m else None
        self.host = m.group(2) if m else None
        if url:
            threading.Thread(target=self._udp, daemon=True).start()
            threading.Thread(target=self._run, daemon=True).start()
            threading.Thread(target=self._poll_settings, daemon=True).start()

    @property
    def online(self):
        return time.time() - self.stamp < 3.0

    def control(self, **params):
        """GET <camera>/control?...; returns its JSON (or raises)."""
        q = "&".join(f"{k}={v}" for k, v in params.items())
        with urllib.request.urlopen(f"{self.base}/control?{q}", timeout=3) as r:
            self.settings = json.loads(r.read())
        return self.settings

    def _poll_settings(self):
        was = False
        while True:
            if self.online != was:
                was = self.online
                log(f"camera {'online via ' + str(self.transport) if was else 'offline'}")
            if not self.online:
                self.fps = 0.0
            if self.online and self.base:
                try:
                    self.control()
                except Exception:
                    pass
            time.sleep(2.0)

    UDP_PORT = 5006

    def _udp(self):
        """Preferred transport: frames as datagrams; a lost packet drops one
        frame instead of stalling the stream (see dumme_cam udpTask)."""
        import socket
        import struct
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("", 0))
        sock.settimeout(0.2)
        addr, last_sub, last_seq, parts = None, 0.0, 0, {}
        while True:
            now = time.time()
            if now - last_sub > 1.0:
                last_sub = now
                try:
                    addr = (socket.gethostbyname(self.host), self.UDP_PORT)
                    sock.sendto(b"DMSB", addr)
                except OSError:
                    addr = None
            try:
                data, src = sock.recvfrom(2048)
            except (socket.timeout, OSError):
                continue
            if len(data) < 8 or data[:2] != b"DM":
                continue
            seq, i, n = struct.unpack_from("<IBB", data, 2)
            frame = parts.setdefault(seq, {})
            frame[i] = data[8:]
            if len(frame) == n:
                del parts[seq]
                # newer frames only; a big jump back means the camera rebooted
                if seq > last_seq or seq + 1000 < last_seq:
                    last_seq = seq
                    self.udp_last = time.time()
                    self.transport = "udp"
                    self._push(b"".join(frame[k] for k in range(n)))
                for old in [k for k in parts if k < seq]:  # never completed
                    del parts[old]

    def _run(self):
        """Fallback transport: the camera's MJPEG stream, used while UDP is silent."""
        time.sleep(3.0)  # give UDP the first chance
        while True:
            if time.time() - self.udp_last < 3.0:
                time.sleep(1.0)
                continue
            try:
                with urllib.request.urlopen(self.url, timeout=5) as r:
                    buf = b""
                    while time.time() - self.udp_last > 2.0:  # UDP back: hang up
                        # read1: whatever has arrived. read(n) waits for n bytes,
                        # which held small frames back until the next one came.
                        chunk = r.read1(65536)
                        if not chunk:
                            raise IOError("stream ended")
                        buf += chunk
                        a = buf.find(b"\xff\xd8")
                        b = buf.find(b"\xff\xd9", a + 2) if a >= 0 else -1
                        while a >= 0 and b >= 0:
                            self.transport = "http"
                            self._push(buf[a:b + 2])
                            buf = buf[b + 2:]
                            a = buf.find(b"\xff\xd8")
                            b = buf.find(b"\xff\xd9", a + 2) if a >= 0 else -1
                        if len(buf) > 2_000_000:
                            buf = b""
            except Exception:
                time.sleep(2.0)

    def _push(self, jpeg):
        now = time.time()
        self.times.append(now)
        if len(self.times) > 1:
            self.fps = (len(self.times) - 1) / max(1e-3, self.times[-1] - self.times[0])
        with self.cond:
            self.jpeg, self.stamp = jpeg, now
            self.seq += 1
            self.cond.notify_all()

    def shown(self):
        """JPEG to show viewers: a skill's annotated frame if fresh, else the raw one."""
        if self.overlay is not None and time.time() < self.overlay_until:
            return self.overlay
        return self.jpeg

    def set_overlay(self, bgr, hold=1.5):
        import cv2
        ok, enc = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok:
            with self.cond:
                self.overlay, self.overlay_until = enc.tobytes(), time.time() + hold
                self.seq += 1
                self.cond.notify_all()

    def fresh(self, after, timeout=10.0, stop=None):
        """First frame (BGR) taken after time `after`."""
        import cv2
        import numpy as np
        end = time.time() + timeout
        with self.cond:
            while not (self.jpeg is not None and self.stamp > after):
                if time.time() > end or (stop and stop.is_set()):
                    raise RuntimeError("no camera frames")
                self.cond.wait(0.2)
            data = self.jpeg
        return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)


# ------------------------------------------------------------------ skills
class Stopped(Exception):
    pass


class Skills:
    NAMES = ("home", "wave", "find_person", "follow_hand", "printer", "hey_dumme")

    def __init__(self, arm, cam, cfg):
        self.arm, self.cam, self.cfg = arm, cam, cfg
        self.current = None
        self.stop_evt = threading.Event()
        self.thread = None
        self.models = {}
        self.model_lock = threading.Lock()
        self.printer_status = "unknown"

    def model(self, path):
        with self.model_lock:
            if path not in self.models:
                log(f"loading {os.path.basename(path)} ...")
                from ultralytics import YOLO
                self.models[path] = YOLO(path)
            return self.models[path]

    def start(self, name):
        if name == "stop":
            return self.stop()
        if name not in self.NAMES:
            return False, f"unknown skill {name}"
        if not self.arm.connected:
            return False, "arm not connected"
        self.stop(quiet=True)
        self.stop_evt = threading.Event()
        self.current = name
        self.thread = threading.Thread(target=self._run, args=(name, self.stop_evt), daemon=True)
        self.thread.start()
        return True, f"started {name}"

    def stop(self, quiet=False):
        if self.thread and self.thread.is_alive():
            self.stop_evt.set()
            self.thread.join(timeout=3)
            if not quiet:
                log(f"stopped {self.current}")
        self.current = None
        return True, "stopped"

    def _run(self, name, stop):
        log(f"skill: {name}")
        try:
            getattr(self, "do_" + name)(stop)
            log(f"skill done: {name}")
        except Stopped:
            pass
        except Exception as e:
            log(f"skill {name} failed: {e}")
        finally:
            if self.stop_evt is stop:
                self.current = None

    # helpers
    def _check(self, stop):
        if stop.is_set():
            raise Stopped()

    def _go(self, pose, stop, wait=True):
        self._check(stop)
        ok, r = self.arm.move(pose)
        if not ok:
            raise RuntimeError(f"arm: {r}")
        if wait:
            self.arm.wait_still(stop=stop)
        self._check(stop)

    # skills
    def do_home(self, stop):
        self._go(self.cfg["poses"]["home"], stop)

    def do_wave(self, stop):
        w = self.cfg.get("wave", {})
        amp, swings = w.get("amplitude", 25), w.get("swings", 3)
        start = list(self.arm.target)
        for _ in range(swings):
            for d in (amp, -amp):
                p = list(start)
                p[3] = start[3] + d
                self._go(p, stop)
        self._go(start, stop)

    def do_find_person(self, stop):
        f = self.cfg.get("find_person", {})
        lo, hi, step, conf = f.get("min", 45), f.get("max", 150), f.get("step", 10), f.get("conf", 0.4)
        hfov = self.cfg.get("hfov", 60.0)
        model = self.model(YOLO_PERSON)

        def look(base):
            p = list(self.arm.target)
            p[0] = base
            self._go(p, stop)
            time.sleep(0.3)
            frame = self.cam.fresh(time.time(), stop=stop)
            res = model(frame, classes=[0], conf=conf, verbose=False)[0]
            self.cam.set_overlay(res.plot())
            if len(res.boxes) == 0:
                return frame, None
            return frame, res.boxes[int(res.boxes.conf.argmax())]

        start = self.arm.target[0]
        angles = [start] + list(range(90, hi + 1, step)) + list(range(90 - step, lo - 1, -step))
        found = None
        for a in angles:
            frame, box = look(a)
            if box is not None:
                found = (frame, box)
                log(f"person at base {self.arm.target[0]} ({float(box.conf):.2f})")
                break
        if not found:
            log("nobody seen")
            return False
        frame, box = found
        for _ in range(5):  # centre: higher base angle pans the image right
            w = frame.shape[1]
            err = (float(box.xywh[0][0]) - w / 2) / w * hfov
            if abs(err) < 4:
                break
            frame, box2 = look(self.arm.target[0] + err)
            if box2 is None:
                break
            box = box2
        log(f"facing the person at base {self.arm.target[0]}")
        return True

    def do_follow_hand(self, stop, seconds=None):
        import cv2
        import numpy as np
        f = self.cfg.get("follow_hand", {})
        seconds = seconds or f.get("seconds", 30)
        gain, dead = f.get("gain", 0.5), f.get("deadband", 2.0)
        brange, wrange = f.get("base_range", [30, 160]), f.get("wrist_range", [45, 140])
        hfov = self.cfg.get("hfov", 60.0)
        vfov = hfov * 0.75
        model = self.model(YOLO_POSE)
        end, last_cmd = time.time() + seconds, 0.0
        log(f"following your hand for {seconds:.0f}s")
        while time.time() < end:
            self._check(stop)
            frame = self.cam.fresh(last_cmd + 0.25, stop=stop)
            res = model(frame, verbose=False)[0]
            im = res.plot()
            hand = None
            if res.keypoints is not None and len(res.keypoints):
                areas = (res.boxes.xywh[:, 2] * res.boxes.xywh[:, 3]).cpu().numpy()
                kp = res.keypoints.data[int(areas.argmax())].cpu().numpy()
                for idx in ((9, 10), (7, 8)):  # wrists, then elbows
                    best = max(idx, key=lambda i: kp[i][2])
                    if kp[best][2] >= 0.4:
                        hand = kp[best][:2]
                        break
            h, w = frame.shape[:2]
            cv2.drawMarker(im, (w // 2, h // 2), (0, 255, 0), cv2.MARKER_CROSS, 20, 2)
            if hand is None:
                self.cam.set_overlay(im)
                last_cmd = time.time() - 0.25
                continue
            cv2.circle(im, (int(hand[0]), int(hand[1])), 8, (0, 0, 255), 2)
            self.cam.set_overlay(im)
            ex = (hand[0] - w / 2) / w * hfov
            ey = (hand[1] - h / 2) / h * vfov
            if abs(ex) < dead and abs(ey) < dead:
                last_cmd = time.time() - 0.25
                continue
            p = list(self.arm.target)
            if abs(ex) >= dead:
                p[0] = int(np.clip(p[0] + max(-15, min(15, gain * ex)), *brange))
            if abs(ey) >= dead:
                p[3] = int(np.clip(p[3] + max(-15, min(15, gain * ey)), *wrange))
            self.arm.move(p)
            last_cmd = time.time()

    def do_printer(self, stop):
        self._go(self.cfg["poses"]["printer"], stop)
        time.sleep(1.0)
        if not os.path.exists(YOLO_SPAGHETTI):
            log("at the printer (no spaghetti model to judge the print)")
            return
        model = self.model(YOLO_SPAGHETTI)
        frames, hits = 0, {"failed": 0, "part": 0}
        end = time.time() + 4.0
        while time.time() < end:
            self._check(stop)
            frame = self.cam.fresh(time.time(), stop=stop)
            res = model(frame, conf=0.4, verbose=False)[0]
            self.cam.set_overlay(res.plot())
            names = {res.names[int(c)] for c in res.boxes.cls} if len(res.boxes) else set()
            frames += 1
            hits["failed"] += bool(names & {"spaghetti", "error"})
            hits["part"] += "part" in names
        if frames == 0:
            status = "unknown"
        elif hits["failed"] / frames >= 0.4:
            status = "failed"
        elif hits["part"] / frames >= 0.4:
            status = "ok"
        else:
            status = "empty"
        self.printer_status = status
        log(f"printer status: {status} ({frames} frames)")

    def do_hey_dumme(self, stop):
        if self.do_find_person(stop):
            self.do_wave(stop)
            self.do_follow_hand(stop, seconds=20)


# ------------------------------------------------------------------- voice
# Same words as src/dumme_interaction/voice_listener.py plus a few extras.
WORDS = ["hi", "hello", "hey", "dummy", "dumb", "record", "recording", "release",
         "printer", "print", "status", "start", "stop", "home", "wave", "follow",
         "hand", "look", "find", "me"]


def words_to_command(words):
    """Words of one utterance -> one skill name (or None)."""
    w = set(words)
    if w & {"stop", "release"}:
        return "stop"
    if w & {"printer", "print", "status"}:
        return "printer"
    if w & {"hi", "hello", "hey"} and w & {"dummy", "dumb"}:
        return "hey_dumme"
    if w & {"follow", "hand"}:
        return "follow_hand"
    if "home" in w:
        return "home"
    if w & {"hi", "hello", "hey", "wave"}:
        return "wave"
    if w & {"dummy", "dumb", "look", "find"}:
        return "find_person"
    return None


def text_to_command(text):
    t = text.lower().replace("dumm-e", "dummy").replace("dumme", "dummy")
    t = t.replace("_", " ")
    if t.strip() in Skills.NAMES or t.strip() == "stop":
        return t.strip()
    if t.strip().replace(" ", "_") in Skills.NAMES:
        return t.strip().replace(" ", "_")
    return words_to_command(re.findall(r"[a-z]+", t))


class Voice:
    RATE = 16000

    def __init__(self, on_command):
        self.on_command = on_command
        self.model = None
        self.lock = threading.Lock()
        self.mic_proc = None
        self.last = {}
        self.heard = ""

    def _model(self):
        with self.lock:
            if self.model is None:
                import vosk
                vosk.SetLogLevel(-1)
                self.model = vosk.Model(VOSK_MODEL)
            return self.model

    def _recognizer(self):
        import vosk
        rec = vosk.KaldiRecognizer(self._model(), self.RATE, json.dumps(WORDS + ["[unk]"]))
        rec.SetWords(True)
        return rec

    @staticmethod
    def _words(result, min_conf):
        return [w["word"] for w in result.get("result", []) if w.get("conf", 0) >= min_conf]

    def transcribe(self, pcm, min_conf=0.7):
        rec = self._recognizer()
        rec.AcceptWaveform(pcm)
        words = self._words(json.loads(rec.FinalResult()), min_conf)
        self.heard = " ".join(words)
        return words

    # laptop microphone, always listening
    def mic(self, on):
        if on and self.mic_proc is None:
            self.mic_proc = subprocess.Popen(
                ["arecord", "-q", "-f", "S16_LE", "-r", str(self.RATE), "-c", "1", "-t", "raw"],
                stdout=subprocess.PIPE)
            threading.Thread(target=self._listen, args=(self.mic_proc,), daemon=True).start()
            log("laptop mic: listening")
        elif not on and self.mic_proc is not None:
            self.mic_proc.terminate()
            self.mic_proc = None
            log("laptop mic: off")

    def _listen(self, proc):
        rec = self._recognizer()
        while proc is self.mic_proc:
            data = proc.stdout.read(4000)
            if not data:
                if proc is self.mic_proc:
                    log("laptop mic stopped (is arecord working?)")
                    self.mic_proc = None
                return
            if rec.AcceptWaveform(data):
                words = self._words(json.loads(rec.Result()), 0.9)
                cmd = words_to_command(words)
                if words:
                    self.heard = " ".join(words)
                now = time.monotonic()
                if cmd and now - self.last.get(cmd, -1e9) > 2.0:
                    self.last[cmd] = now
                    log(f'mic heard "{self.heard}" -> {cmd}')
                    self.on_command(cmd)


# -------------------------------------------------------------------- http
class App:
    def __init__(self, args):
        self.cfg = load_config()
        self.arm = Arm(args.port, self.cfg["limits"])
        self.cam = Camera(self.cfg.get("camera") if args.cam is None else args.cam)
        self.skills = Skills(self.arm, self.cam, self.cfg)
        self.voice = Voice(lambda c: self.skills.start(c))

    def state(self, since=0):
        return {
            "arm": {"connected": self.arm.connected, "port": self.arm.port, "pose": self.arm.pose,
                    "target": self.arm.target, "moving": self.arm.moving, "info": self.arm.info},
            "limits": self.cfg["limits"],
            "poses": self.cfg["poses"],
            "skill": self.skills.current,
            "skills": list(Skills.NAMES),
            "printer": self.skills.printer_status,
            "camera": {"online": self.cam.online, "fps": round(self.cam.fps, 1), "url": self.cam.url,
                       "transport": self.cam.transport,
                       "settings": self.cam.settings},
            "mic": self.voice.mic_proc is not None,
            "heard": self.voice.heard,
            "log": [e for e in LOG if e["n"] > since],
        }


def make_handler(app):
    static = os.path.join(HERE, "static")

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            if not isinstance(body, (bytes, bytearray)):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def _json(self):
            try:
                return json.loads(self._body() or b"{}")
            except ValueError:
                return {}

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                with open(os.path.join(static, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/state":
                m = re.search(r"since=(\d+)", self.path)
                return self._send(200, app.state(int(m.group(1)) if m else 0))
            if path == "/cam/snapshot.jpg":
                j = app.cam.shown()
                return self._send(200, j, "image/jpeg") if j else self._send(503, {"error": "no frame"})
            if path == "/cam/stream":
                return self._stream()
            self._send(404, {"error": "not found"})

        def _stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            seq = -1
            try:
                while True:
                    with app.cam.cond:
                        app.cam.cond.wait_for(lambda: app.cam.seq != seq, timeout=5)
                        seq = app.cam.seq
                    j = app.cam.shown()
                    if not j:
                        continue
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(j)).encode() + b"\r\n\r\n" + j + b"\r\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            self.close_connection = True

        def do_POST(self):
            path = self.path.split("?")[0]
            if path == "/api/move":
                pose = self._json().get("pose")
                if not (isinstance(pose, list) and len(pose) == 4):
                    return self._send(400, {"error": "pose must be [base, shoulder, elbow, wrist]"})
                if app.skills.current:
                    app.skills.stop()
                ok, r = app.arm.move(pose)
                return self._send(200 if ok else 503, {"ok": ok, "reply": r, "pose": clamp_pose(pose, app.cfg["limits"])})
            if path == "/api/skill":
                ok, msg = app.skills.start(self._json().get("name", ""))
                return self._send(200 if ok else 409, {"ok": ok, "msg": msg})
            if path == "/api/say":
                text = str(self._json().get("text", ""))
                cmd = text_to_command(text)
                log(f'typed "{text}" -> {cmd or "?"}')
                return self._run_cmd(cmd, text)
            if path == "/api/voice":
                pcm = self._body()
                try:
                    words = app.voice.transcribe(pcm)
                except Exception as e:
                    return self._send(500, {"ok": False, "msg": f"voice: {e}"})
                cmd = words_to_command(words)
                log(f'heard "{" ".join(words) or "(nothing)"}" -> {cmd or "?"}')
                return self._run_cmd(cmd, " ".join(words))
            if path == "/api/cam":
                d = self._json()
                try:
                    params = {}
                    if "quality" in d:
                        params["quality"] = max(10, min(95, int(d["quality"])))
                    if d.get("mode") in ("color", "gray", "half", "half_gray"):
                        params["mode"] = d["mode"]
                    return self._send(200, {"ok": True, **app.cam.control(**params)})
                except Exception as e:
                    return self._send(503, {"ok": False, "msg": f"camera: {e}"})
            if path == "/api/mic":
                try:
                    app.voice.mic(bool(self._json().get("on")))
                except Exception as e:
                    return self._send(500, {"ok": False, "msg": str(e)})
                return self._send(200, {"ok": True})
            if path == "/api/pose":
                d = self._json()
                name = re.sub(r"[^a-z0-9_]", "_", str(d.get("name", "")).strip().lower())
                if not name:
                    return self._send(400, {"error": "name needed"})
                if d.get("delete"):
                    app.cfg["poses"].pop(name, None)
                else:
                    app.cfg["poses"][name] = clamp_pose(d.get("pose") or app.arm.target, app.cfg["limits"])
                save_config(app.cfg)
                return self._send(200, {"ok": True, "poses": app.cfg["poses"]})
            self._send(404, {"error": "not found"})

        def _run_cmd(self, cmd, heard):
            if not cmd:
                return self._send(200, {"ok": False, "heard": heard, "msg": "no command recognised"})
            ok, msg = app.skills.start(cmd)
            return self._send(200, {"ok": ok, "heard": heard, "cmd": cmd, "msg": msg})

    return H


# ---------------------------------------------------------------- selftest
def selftest():
    import socket
    import wave  # noqa: F401  (stdlib sanity)
    fails = []

    def check(name, cond):
        print(("ok   " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    check("clamp", clamp_pose([0, 200, 90.4, -5], {"base": [20, 180]}) == [20, 180, 90, 0])
    for text, want in [("hey dummy", "hey_dumme"), ("Hi Dumm-E", "hey_dumme"), ("hello", "wave"),
                       ("dummy", "find_person"), ("printer status", "printer"), ("stop", "stop"),
                       ("follow my hand", "follow_hand"), ("go home", "home"), ("wave", "wave"),
                       ("find_person", "find_person"), ("blah", None)]:
        check(f"say {text!r} -> {want}", text_to_command(text) == want)
    cfg = load_config()
    check("config has home+printer poses", {"home", "printer"} <= set(cfg["poses"]))
    check("static page exists", os.path.exists(os.path.join(HERE, "static", "index.html")))

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    args = argparse.Namespace(port="none", cam="")
    app = App(args)
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    def req(path, data=None, raw=None):
        body = raw if raw is not None else (json.dumps(data).encode() if data is not None else None)
        r = urllib.request.Request(base + path, data=body, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    code, body = req("/")
    check("GET / serves the page", code == 200 and b"Dumm-E" in body)
    code, body = req("/api/state")
    st = json.loads(body)
    check("GET /api/state", code == 200 and st["arm"]["connected"] is False and "log" in st)
    code, body = req("/api/move", {"pose": [90, 90, 90, 90]})
    check("move with arm offline -> 503", code == 503)
    code, body = req("/api/move", {"pose": [1, 2]})
    check("bad pose -> 400", code == 400)
    code, body = req("/api/say", {"text": "hey dummy"})
    j = json.loads(body)
    check("say -> command, refused while offline", j.get("cmd") == "hey_dumme" and j["ok"] is False)
    code, _ = req("/cam/snapshot.jpg")
    check("snapshot without camera -> 503", code == 503)
    if os.path.isdir(VOSK_MODEL):
        code, body = req("/api/voice", raw=b"\x00\x00" * 16000)
        check("voice: 1 s of silence -> no command", code == 200 and json.loads(body).get("ok") is False)
    else:
        print("skip voice (no Vosk model)")
    srv.shutdown()
    return not fails


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="auto", help="serial port of the ground board, 'auto' or 'none'")
    ap.add_argument("--cam", default=None, help="camera MJPEG url (default from config.json, '' = none)")
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to reach it from other devices")
    ap.add_argument("--http", type=int, default=8080)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(0 if selftest() else 1)
    app = App(args)
    srv = ThreadingHTTPServer((args.host, args.http), make_handler(app))
    srv.daemon_threads = True
    log(f"dashboard on http://{'localhost' if args.host == '127.0.0.1' else args.host}:{args.http}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.voice.mic(False)


if __name__ == "__main__":
    main()
