# -*- coding: utf-8 -*-
"""
Live Mix Assistant PC — 멀티트랙(ASIO / WDM) 분석기

브라우저(크롬·엣지)는 오디오 입력을 2채널로 고정해서 멀티트랙을 받을 수 없다.
이 프로그램이 오디오 인터페이스(ASIO·WASAPI·MME)에서 여러 트랙을 직접 받아 트랙별로 분석하고,
분석 수치만(오디오 아님) 화면(웹 UI)으로 넘긴다. 화면은 이 프로그램이 http://127.0.0.1:8770 에서
직접 띄우는 Live Mix Assistant UI(엣지 앱 창)이며, AI 호출·조언·G2 HUD 전송은 그 UI가 그대로 맡는다.

  - 오디오: python-sounddevice(PortAudio) · ASIO 는 SD_ENABLE_ASIO 로 ASIO 지원 DLL 사용
  - 트랙별 1초 특징: RMS·피크·크레스트·활성 비율·6밴드 상대 레벨·스펙트럼 중심·초당 어택·저역/고역 비율·공진 피크
  - 10Hz 레벨 미터, 트랙 합(또는 메인 L/R 채널)의 16-bit 스테레오 PCM (화면의 게이트·장르·템포 분석용, 폰 밖으로 나가지 않음)
  - 오디오 장치가 없어도 시험할 수 있는 '데모 멀티트랙(가상 8트랙 밴드)' 입력 포함

실행: LiveMixPC.exe  (옵션: --port 8770 --no-ui --stay --list)
"""
import os
import sys

os.environ.setdefault("SD_ENABLE_ASIO", "1")   # sounddevice import 전에: ASIO 지원 PortAudio DLL 로드

import argparse
import base64
import hashlib
import json
import math
import mimetypes
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import numpy as np

try:
    import sounddevice as sd
    SD_ERROR = None
except Exception as e:  # PortAudio 없음 등 → 데모 입력만
    sd = None
    SD_ERROR = str(e)

VERSION = "1.0.0"
APP_NAME = "Live Mix Assistant PC"
DEFAULT_PORT = 8770
RING_SEC = 2.5
GATE_DB = -55.0
BANDS = [("Sub", 20, 60), ("Low", 60, 250), ("Low-Mid", 250, 500), ("Mid", 500, 2000), ("High-Mid", 2000, 6000), ("High", 6000, 16000)]
ALLOWED_ORIGINS = ("http://127.0.0.1", "http://localhost", "https://dylankang.github.io", "https://appassets.androidplatform.net")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def db(x, floor=-120.0):
    return float(max(floor, 20.0 * math.log10(x))) if x > 0 else floor


def resource_dir(*parts):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


# ───────────────────────── 오디오 장치 ─────────────────────────
def list_devices():
    out = []
    if sd is not None:
        try:
            apis = sd.query_hostapis()
            for i, d in enumerate(sd.query_devices()):
                if d["max_input_channels"] > 0:
                    api = apis[d["hostapi"]]["name"]
                    out.append({"id": i, "name": d["name"], "api": api, "maxIn": int(d["max_input_channels"]),
                                "rate": int(d["default_samplerate"] or 48000)})
        except Exception as e:
            log("장치 목록 오류:", e)
    order = {"ASIO": 0, "Windows WASAPI": 1, "Windows WDM-KS": 2, "MME": 3, "Windows DirectSound": 4}
    out.sort(key=lambda d: (order.get(d["api"], 5), -d["maxIn"], d["name"]))
    out.append({"id": "demo", "name": "🧪 데모 멀티트랙 (가상 8트랙 밴드)", "api": "DEMO", "maxIn": 8, "rate": 48000})
    return out


def asio_available():
    if sd is None:
        return False
    try:
        return any("ASIO" in a["name"] for a in sd.query_hostapis())
    except Exception:
        return False


# ───────────────────────── 데모 입력 (가상 밴드) ─────────────────────────
class DemoSource:
    """120BPM 8트랙: 킥·스네어·하이햇·베이스·기타·건반(묻힘)·메인보컬·코러스(아주 작게)"""
    NAMES = ["킥", "스네어", "하이햇", "베이스", "일렉기타", "건반", "메인보컬", "코러스"]

    def __init__(self, rate, nch, push):
        self.rate, self.nch, self.push = rate, nch, push
        self.t = 0
        self.run = True
        self.rng = np.random.default_rng(7)
        self.th = threading.Thread(target=self.loop, daemon=True, name="demo")
        self.th.start()

    def stop(self):
        self.run = False

    def block(self, n):
        sr = self.rate
        t = (self.t + np.arange(n)) / sr
        beat = 0.5
        pb = np.mod(t, beat)                        # 박 안 위치
        bar = np.mod(t, beat * 4)
        out = np.zeros((n, self.nch), np.float32)
        env_k = np.exp(-pb * 18)
        kick = np.sin(2 * np.pi * (50 + 80 * np.exp(-pb * 40)) * pb) * env_k * 0.7
        sn_on = ((bar >= beat) & (bar < beat * 2)) | ((bar >= beat * 3))
        sp = np.mod(bar, beat)
        snare = (self.rng.standard_normal(n) * 0.35 + np.sin(2 * np.pi * 190 * sp) * 0.3) * np.exp(-sp * 25) * sn_on
        hp = np.mod(t, beat / 2)
        hh = self.rng.standard_normal(n)
        hh = np.diff(np.concatenate([[0.0], hh])) * np.exp(-hp * 60) * 0.12
        notes = np.array([55.0, 55.0, 73.4, 65.4])
        f_b = notes[(np.floor(t / (beat * 4)) % 4).astype(int)]
        bass = (np.sin(2 * np.pi * f_b * t) + 0.3 * np.sin(4 * np.pi * f_b * t)) * 0.35
        chord = np.array([196.0, 246.9, 293.7])
        gtr = sum(((t * f) % 1.0 - 0.5) for f in chord) * 0.18 * (0.6 + 0.4 * np.exp(-hp * 6))
        keys = sum(np.sin(2 * np.pi * f * t) for f in (261.6, 329.6, 392.0)) * 0.012   # 거의 안 들리게 묻힌 건반
        f0 = 220 + 30 * np.sin(2 * np.pi * 0.25 * t)
        voc = sum(np.sin(2 * np.pi * f0 * k * t) / k * (1.6 if 2 <= k <= 4 else 1) for k in range(1, 9)) * 0.12
        voc *= (np.mod(t, 4) < 3.2)
        cho = sum(np.sin(2 * np.pi * f0 * 1.25 * k * t) / k for k in range(1, 6)) * 0.008
        tracks = [kick, snare, hh, bass, gtr, keys, voc, cho]
        for i in range(min(self.nch, len(tracks))):
            out[:, i] = tracks[i]
        self.t += n
        return out

    def loop(self):
        n = self.rate // 50   # 20ms
        nxt = time.perf_counter()
        while self.run:
            self.push(self.block(n))
            nxt += n / self.rate
            d = nxt - time.perf_counter()
            if d > 0:
                time.sleep(d)
            elif d < -0.5:
                nxt = time.perf_counter()


# ───────────────────────── 캡처 + 분석 ─────────────────────────
class Engine:
    def __init__(self, hub):
        self.hub = hub
        self.lock = threading.Lock()
        self.stream = None
        self.demo = None
        self.running = False
        self.info = {}
        self.pcm_lock = threading.Lock()
        self.pcm_parts = []
        self.th = threading.Thread(target=self.analysis_loop, daemon=True, name="analysis")
        self.th.start()

    # 장치 열기 ---------------------------------------------------------
    def start(self, device, chans, rate, mix=None):
        self.stop()
        chans = [int(c) for c in chans if int(c) >= 1]
        if not chans:
            raise ValueError("트랙 채널이 없습니다")
        mix = [int(c) for c in (mix or []) if int(c) >= 1][:2] or None
        if mix and len(mix) == 1:
            mix = [mix[0], mix[0]]
        need = sorted(set(chans + (mix or [])))
        n = len(chans)
        with self.lock:
            self.n = n
            self.ring = np.zeros((n, 1), np.float32)
            self.pos = 0
            self.filled = 0
        if device == "demo":
            rate = int(rate or 48000)
            self._alloc(rate)
            self.col_tracks = [c - 1 for c in chans]
            self.col_mix = [c - 1 for c in mix] if mix else None
            self.demo = DemoSource(rate, max(need), self._on_block)
            self.info = {"device": "🧪 데모 멀티트랙 (가상 8트랙 밴드)", "api": "DEMO", "rate": rate, "channels": n, "opened": max(need)}
        else:
            if sd is None:
                raise RuntimeError(f"오디오 라이브러리를 불러오지 못했습니다: {SD_ERROR}")
            dev = sd.query_devices(int(device))
            api = sd.query_hostapis(dev["hostapi"])["name"]
            if max(need) > dev["max_input_channels"]:
                raise ValueError(f"이 장치의 입력은 {dev['max_input_channels']}채널까지입니다 (요청 Ch {max(need)})")
            extra = None
            if "ASIO" in api:
                # ASIO: 필요한 채널만 골라 연다 (64채널 장치에서도 가볍게)
                extra = sd.AsioSettings(channel_selectors=[c - 1 for c in need])
                colmap = {c: i for i, c in enumerate(need)}
                nopen = len(need)
            else:
                colmap = {c: c - 1 for c in need}
                nopen = max(need)
            self.col_tracks = [colmap[c] for c in chans]
            self.col_mix = [colmap[c] for c in mix] if mix else None
            rates = [int(rate)] if rate else []
            rates += [int(dev["default_samplerate"] or 48000), 48000, 44100]
            last = None
            for r in dict.fromkeys(rates):
                try:
                    self._alloc(r)
                    st = sd.InputStream(device=int(device), channels=nopen, samplerate=r, dtype="float32",
                                        blocksize=0, latency="low", extra_settings=extra, callback=self._cb)
                    st.start()
                    self.stream = st
                    rate = r
                    break
                except Exception as e:
                    last = e
                    self.stream = None
            if self.stream is None:
                raise RuntimeError(f"장치를 열지 못했습니다: {last}")
            self.info = {"device": dev["name"], "api": api, "rate": rate, "channels": n, "opened": nopen}
        self.running = True
        log(f"시작: {self.info['device']} [{self.info['api']}] {rate}Hz · 트랙 {n}개 · Ch {chans}" + (f" · 메인 L/R Ch {mix}" if mix else " · 트랙 합산 모니터"))
        return self.info

    def _alloc(self, rate):
        with self.lock:
            self.rate = int(rate)
            self.ring = np.zeros((self.n, int(self.rate * RING_SEC)), np.float32)
            self.pos = 0
            self.filled = 0
        with self.pcm_lock:
            self.pcm_parts = []

    def stop(self):
        self.running = False
        if self.demo:
            self.demo.stop()
            self.demo = None
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None

    def _cb(self, indata, frames, time_info, status):
        try:
            self._on_block(indata)
        except Exception:
            pass

    def _on_block(self, block):
        tr = block[:, self.col_tracks]                    # frames × n
        m = tr.shape[0]
        with self.lock:
            L = self.ring.shape[1]
            p = self.pos
            k = min(m, L - p)
            self.ring[:, p:p + k] = tr[:k].T
            if m > k:
                self.ring[:, :m - k] = tr[k:].T
            self.pos = (p + m) % L
            self.filled = min(L, self.filled + m)
        # 화면용 스테레오: 메인 L/R 채널이 있으면 그대로, 없으면 트랙 합산(1/√n)
        if self.col_mix:
            st = block[:, self.col_mix]
        else:
            mono = tr.sum(axis=1) / max(1.0, math.sqrt(tr.shape[1]))
            st = np.stack([mono, mono], axis=1)
        pcm = (np.clip(st, -1, 1) * 32767).astype("<i2").tobytes()
        with self.pcm_lock:
            self.pcm_parts.append(pcm)

    def take_pcm(self):
        with self.pcm_lock:
            parts, self.pcm_parts = self.pcm_parts, []
        return b"".join(parts)

    def last(self, nsamp):
        with self.lock:
            if not self.running or self.filled < nsamp:
                return None
            L = self.ring.shape[1]
            s = (self.pos - nsamp) % L
            if s + nsamp <= L:
                return self.ring[:, s:s + nsamp].copy()
            return np.concatenate([self.ring[:, s:], self.ring[:, :(s + nsamp) % L]], axis=1)

    # 분석 루프 ---------------------------------------------------------
    def analysis_loop(self):
        nxt_lv = nxt_ft = time.perf_counter()
        while True:
            now = time.perf_counter()
            try:
                if self.running:
                    pcm = self.take_pcm()
                    if pcm:
                        self.hub.broadcast_binary(pcm)
                    if now >= nxt_lv:
                        nxt_lv = now + 0.1
                        x = self.last(self.rate // 10)
                        if x is not None:
                            rms = np.sqrt(np.mean(x * x, axis=1))
                            pk = np.max(np.abs(x), axis=1)
                            self.hub.broadcast({"t": "lv", "rms": [round(db(v), 1) for v in rms], "peak": [round(db(v), 1) for v in pk]})
                    if now >= nxt_ft:
                        nxt_ft = now + 1.0
                        x = self.last(self.rate)
                        if x is not None:
                            self.hub.broadcast({"t": "feat", "ts": int(time.time() * 1000), "rate": self.rate, "tracks": features(x, self.rate)})
            except Exception:
                traceback.print_exc()
            time.sleep(0.04)


def features(x, sr):
    """트랙별 1초 특징 (x: 트랙 × 샘플)"""
    n, N = x.shape
    out = []
    rms = np.sqrt(np.mean(x * x, axis=1))
    pk = np.max(np.abs(x), axis=1)
    fr = x[:, : (N // 10) * 10].reshape(n, 10, -1)
    fr_db = 10 * np.log10(np.mean(fr * fr, axis=2) + 1e-12)
    # 평균 파워 스펙트럼 (4096 Hann, 50% 겹침)
    W = 4096
    hop = W // 2
    win = np.hanning(W).astype(np.float32)
    starts = list(range(0, max(1, N - W + 1), hop))
    frames = np.stack([x[:, s:s + W] for s in starts], axis=1) * win          # n × k × W
    P = np.mean(np.abs(np.fft.rfft(frames, axis=2)) ** 2, axis=1)              # n × (W/2+1)
    f = np.fft.rfftfreq(W, 1 / sr)
    # 어택(스펙트럼 플럭스) 1024/512
    W2, h2 = 1024, 512
    st2 = list(range(0, N - W2 + 1, h2))
    fr2 = np.stack([x[:, s:s + W2] for s in st2], axis=1) * np.hanning(W2).astype(np.float32)
    M = np.log10(np.abs(np.fft.rfft(fr2, axis=2)) + 1e-6)
    flux = np.maximum(0, np.diff(M, axis=1)).sum(axis=2)                       # n × (k-1)
    for i in range(n):
        r_db = db(rms[i])
        item = {"rms": round(r_db, 1), "peak": round(db(pk[i]), 1), "crest": round(db(pk[i]) - r_db, 1),
                "act": round(float(np.mean(fr_db[i] > GATE_DB)), 2)}
        if r_db > -75:
            p = P[i]
            tot = float(p[(f >= 20) & (f <= 20000)].sum()) + 1e-20
            item["bands"] = [round(10 * math.log10(float(p[(f >= lo) & (f < hi)].sum()) / tot + 1e-12), 1) for _, lo, hi in BANDS]
            item["cen"] = int(float((f * p).sum() / (p.sum() + 1e-20)))
            item["low80"] = round(10 * math.log10(float(p[(f >= 20) & (f < 80)].sum()) / tot + 1e-12), 1)
            item["hf8k"] = round(10 * math.log10(float(p[f >= 8000].sum()) / tot + 1e-12), 1)
            fl = flux[i]
            thr = float(np.median(fl) + 1.5 * np.std(fl))
            peaks = [j for j in range(1, len(fl) - 1) if fl[j] > thr and fl[j] >= fl[j - 1] and fl[j] >= fl[j + 1]]
            ons, lastj = 0, -99
            for j in peaks:
                if (j - lastj) * h2 / sr >= 0.06:
                    ons += 1
                    lastj = j
            item["ons"] = ons
            # 공진(링잉) 후보: 250Hz 이상에서 주변 대비 15dB 이상 튀는 좁은 피크
            lp = 10 * np.log10(p + 1e-20)
            lo = int(np.searchsorted(f, 250))
            hi = int(np.searchsorted(f, 12000))
            if hi - lo > 60:
                seg = lp[lo:hi]
                j = int(np.argmax(seg))
                b = lo + j
                nb = lp[max(lo, b - 24): b - 3].tolist() + lp[b + 4: min(hi, b + 25)].tolist()
                if nb:
                    prom = float(lp[b] - np.median(nb))
                    if prom >= 15 and lp[b] > lp[lo:hi].max() - 6:
                        item["res"] = [int(f[b]), round(prom, 1)]
        out.append(item)
    return out


# ───────────────────────── WebSocket + 정적 파일 서버 ─────────────────────────
class Hub:
    def __init__(self):
        self.clients = set()
        self.lock = threading.Lock()
        self.last_client_at = time.time()
        self.ever = False

    def add(self, c):
        with self.lock:
            self.clients.add(c)
            self.ever = True

    def remove(self, c):
        with self.lock:
            self.clients.discard(c)
            self.last_client_at = time.time()

    def count(self):
        with self.lock:
            return len(self.clients)

    def broadcast(self, obj):
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_all(0x1, data)

    def broadcast_binary(self, data):
        self._send_all(0x2, data)

    def _send_all(self, op, data):
        with self.lock:
            cs = list(self.clients)
        for c in cs:
            c.send(op, data)


class WsConn:
    def __init__(self, sock):
        self.sock = sock
        self.wlock = threading.Lock()
        self.alive = True

    def send(self, op, data):
        if not self.alive:
            return
        n = len(data)
        if n < 126:
            hdr = struct.pack("!BB", 0x80 | op, n)
        elif n < 65536:
            hdr = struct.pack("!BBH", 0x80 | op, 126, n)
        else:
            hdr = struct.pack("!BBQ", 0x80 | op, 127, n)
        try:
            with self.wlock:
                self.sock.sendall(hdr + data)
        except OSError:
            self.alive = False

    def recv(self):
        """(opcode, payload) 또는 None"""
        def read(k):
            buf = b""
            while len(buf) < k:
                chunk = self.sock.recv(k - len(buf))
                if not chunk:
                    raise ConnectionError
                buf += chunk
            return buf
        b1, b2 = read(2)
        op = b1 & 0x0F
        masked = b2 & 0x80
        ln = b2 & 0x7F
        if ln == 126:
            ln = struct.unpack("!H", read(2))[0]
        elif ln == 127:
            ln = struct.unpack("!Q", read(8))[0]
        if ln > 1 << 20:
            raise ConnectionError("frame too large")
        mask = read(4) if masked else b"\0\0\0\0"
        data = bytearray(read(ln))
        for i in range(ln):
            data[i] ^= mask[i & 3]
        return op, bytes(data)


def make_handler(hub, engine, webdir):
    class H(BaseHTTPRequestHandler):
        server_version = "LiveMixPC/" + VERSION
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def origin_ok(self):
            o = self.headers.get("Origin")
            return (not o) or o == "null" or o.startswith(ALLOWED_ORIGINS)

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/bridge" and self.headers.get("Upgrade", "").lower() == "websocket":
                return self.ws()
            if path == "/status":
                return self.send_bytes(200, "application/json", json.dumps({"app": APP_NAME, "version": VERSION, "running": engine.running}).encode())
            if path == "/":
                path = "/index.html"
            full = os.path.normpath(os.path.join(webdir, path.lstrip("/")))
            if not full.startswith(os.path.normpath(webdir)) or not os.path.isfile(full):
                return self.send_bytes(404, "text/plain", "Not Found".encode())
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            if full.endswith(".js"):
                ctype = "text/javascript"
            with open(full, "rb") as fh:
                body = fh.read()
            self.send_bytes(200, ctype, body)

        def send_bytes(self, code, ctype, body):
            self.send_response(code)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith(("text/", "application/json")) else ""))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def ws(self):
            if not self.origin_ok():
                return self.send_bytes(403, "text/plain", b"origin not allowed")
            key = self.headers.get("Sec-WebSocket-Key", "")
            acc = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            self.send_response(101, "Switching Protocols")
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", acc)
            self.end_headers()
            self.wfile.flush()
            sock = self.connection
            sock.settimeout(None)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            c = WsConn(sock)
            hub.add(c)
            log(f"화면 연결됨 ({hub.count()}개)")
            try:
                while c.alive:
                    op, data = c.recv()
                    if op == 0x8:
                        break
                    if op == 0x9:
                        c.send(0xA, data)
                        continue
                    if op == 0x1:
                        self.on_msg(c, data)
            except (ConnectionError, OSError, ValueError):
                pass
            finally:
                c.alive = False
                hub.remove(c)
                log(f"화면 연결 끊김 ({hub.count()}개)")
            self.close_connection = True

        def on_msg(self, c, data):
            try:
                m = json.loads(data.decode("utf-8"))
            except Exception:
                return
            t = m.get("t")
            reply = lambda o: c.send(0x1, json.dumps(o, ensure_ascii=False).encode("utf-8"))
            if t in ("hello", "devices"):
                reply({"t": t, "app": APP_NAME, "version": VERSION, "asio": asio_available(), "sdError": SD_ERROR,
                       "devices": list_devices(), "running": engine.running, "info": engine.info})
            elif t == "start":
                try:
                    info = engine.start(m.get("device"), m.get("chans") or [], m.get("rate"), m.get("mix"))
                    reply({"t": "started", **info})
                except Exception as e:
                    log("시작 실패:", e)
                    reply({"t": "error", "msg": str(e)})
            elif t == "stop":
                engine.stop()
                log("정지")
                reply({"t": "stopped"})

    return H


def find_browser():
    cands = []
    for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        b = os.environ.get(env)
        if b:
            cands += [os.path.join(b, "Microsoft", "Edge", "Application", "msedge.exe"),
                      os.path.join(b, "Google", "Chrome", "Application", "chrome.exe")]
    for c in cands:
        if os.path.isfile(c):
            return c
    for n in ("msedge", "google-chrome", "chromium", "chrome"):
        p = shutil.which(n)
        if p:
            return p
    return None


def open_ui(url):
    b = find_browser()
    if b:
        prof = os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(), "LiveMixPC", "ui-profile")
        os.makedirs(prof, exist_ok=True)
        args = [b, f"--app={url}", f"--user-data-dir={prof}", "--window-size=1300,950", "--no-first-run",
                "--autoplay-policy=no-user-gesture-required",
                # 창을 내리거나 가려도 분석·AI 호출이 멈추지 않게
                "--disable-background-timer-throttling", "--disable-renderer-backgrounding", "--disable-backgrounding-occluded-windows"]
        try:
            subprocess.Popen(args, close_fds=True)
            return
        except Exception as e:
            log("앱 창 열기 실패:", e)
    webbrowser.open(url)


def main():
    try:   # 콘솔 한글 출력
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-ui", action="store_true", help="화면(앱 창)을 자동으로 열지 않음")
    ap.add_argument("--stay", action="store_true", help="화면을 닫아도 계속 실행")
    ap.add_argument("--list", action="store_true", help="입력 장치 목록만 출력")
    ap.add_argument("--webdir", default=None)
    a = ap.parse_args()

    print(f"\n  {APP_NAME} v{VERSION}\n  멀티트랙(ASIO/WDM) 분석기 — 이 창을 닫으면 프로그램이 종료됩니다.\n")
    if SD_ERROR:
        log("⚠ 오디오 라이브러리 오류 (데모 입력만 사용 가능):", SD_ERROR)
    else:
        try:
            log("PortAudio:", sd.get_portaudio_version()[1], "·", os.path.basename(getattr(sd, "_libname", "") or ""))
            log("호스트 API:", ", ".join(a["name"] for a in sd.query_hostapis()))
        except Exception:
            pass
        log("ASIO 지원:", "예" if asio_available() else "아니오 (ASIO 드라이버가 설치되어 있지 않음)")
    devs = list_devices()
    for d in devs:
        log(f"  입력 [{d['api']}] {d['name']} · {d['maxIn']}ch · {d['rate']}Hz")
    if a.list:
        return

    webdir = a.webdir or resource_dir("web")
    if not os.path.isfile(os.path.join(webdir, "index.html")):
        alt = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web", "dist")
        webdir = alt if os.path.isfile(os.path.join(alt, "index.html")) else webdir
    hub = Hub()
    engine = Engine(hub)
    srv = None
    for p in range(a.port, a.port + 3):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), make_handler(hub, engine, webdir))
            a.port = p
            break
        except OSError:
            continue
    if srv is None:
        log("포트를 열 수 없습니다 (이미 실행 중인지 확인하세요)")
        time.sleep(5)
        return
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name="http").start()
    url = f"http://127.0.0.1:{a.port}/?src=pc"
    log(f"화면 주소: {url}")
    if not a.no_ui:
        open_ui(url)
    try:
        while True:
            time.sleep(1)
            # 화면(앱 창)을 닫으면 30초 뒤 자동 종료 (새로고침·재연결은 그 안에 다시 붙음)
            if not a.stay and hub.ever and hub.count() == 0 and time.time() - hub.last_client_at > 30:
                log("화면이 닫혀 종료합니다")
                break
    except KeyboardInterrupt:
        pass
    engine.stop()
    srv.shutdown()


if __name__ == "__main__":
    main()
