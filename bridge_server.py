# -*- coding: utf-8 -*-
"""
Phone Bridge — Yüksek Hızlı Uzaktan Android Cihaz & Canlı Ses Sunucusu (Port 5055).
- Donanım H.264 akışı (adb exec-out screenrecord --output-format=h264) + PyAV çözücü -> 20-30 FPS akıcı ekran!
- Kalıcı ADB shell (stdin pipe) -> ~15 ms dokunma/kaydırma tepki süresi!
- Telekom test kısayolları: Arama Yap/Kapat, *#*#4636#*#*, *#06#, Uçak Modu, Ekran Görüntüsü.
- Ofis PC ses girişlerinden tarayıcıya canlı WAV ses yayını.
"""

import io
import json
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from flask import Flask, Response, jsonify, render_template, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCAL_ADB = os.path.join(BASE_DIR, "tools", "platform-tools", "adb.exe" if os.name == "nt" else "adb")
SCRCPY_SERVER_JAR = os.path.join(BASE_DIR, "tools", "scrcpy-server")
SCRCPY_VERSION = "3.1"
SCRCPY_AUDIO_JAR = os.path.join(BASE_DIR, "tools", "scrcpy-server-v5.2")
SCRCPY_AUDIO_VERSION = "5.2"
_AUDIO_JAR_PUSHED = set()

app = Flask(__name__, template_folder=os.path.join(BASE_DIR, "templates"))

_SIZE_CACHE = {}
_SIZE_LOCK = threading.Lock()
_ORIENT_CACHE = {}  # { serial: (is_landscape: bool, ts: float) }
_HUBS = {}
_HUBS_LOCK = threading.Lock()
_SHELLS = {}
_SHELLS_LOCK = threading.Lock()
_NOTES_LOCK = threading.Lock()
DEVICE_NOTES_FILE = os.path.join(BASE_DIR, "device_notes.json")


def _load_device_notes() -> dict:
    with _NOTES_LOCK:
        if not os.path.exists(DEVICE_NOTES_FILE):
            return {}
        try:
            with open(DEVICE_NOTES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def _save_device_note(serial: str, note: str) -> dict:
    key = str(serial or "").strip()
    val = str(note or "").strip()[:160]
    with _NOTES_LOCK:
        data = {}
        if os.path.exists(DEVICE_NOTES_FILE):
            try:
                with open(DEVICE_NOTES_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        data = loaded
            except Exception:
                data = {}
        if val:
            data[key] = val
        else:
            data.pop(key, None)
        tmp = f"{DEVICE_NOTES_FILE}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DEVICE_NOTES_FILE)
        return data


@app.after_request
def _add_cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
    return resp


@app.errorhandler(Exception)
def _handle_api_exception(e):
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "error": str(e)}), 500
    raise e


def _popen_kwargs():
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def _adb_bin():
    if os.path.exists(LOCAL_ADB):
        return LOCAL_ADB
    sys_adb = shutil.which("adb")
    if sys_adb:
        return sys_adb
    return "adb"


def _run_adb(args, serial=None, timeout=12, binary=False):
    cmd = [_adb_bin()]
    if serial:
        cmd.extend(["-s", str(serial)])
    cmd.extend(args)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        timeout=timeout,
        **_popen_kwargs(),
    )
    if binary:
        return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", errors="ignore")
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", errors="ignore"),
        proc.stderr.decode("utf-8", errors="ignore"),
    )


def _get_device_size(serial):
    with _SIZE_LOCK:
        if serial in _SIZE_CACHE:
            return _SIZE_CACHE[serial]
    rc, out, _ = _run_adb(["shell", "wm", "size"], serial=serial, timeout=5)
    m = re.search(r"(\d+)x(\d+)", out or "")
    size = (int(m.group(1)), int(m.group(2))) if m else (1080, 2400)
    with _SIZE_LOCK:
        _SIZE_CACHE[serial] = size
    return size


def _get_effective_size(serial):
    """Cihazın mevcut yönelimine göre (genişlik, yükseklik) döndürür — 0ms dokunma gecikmesi için önbellekli."""
    w, h = _get_device_size(serial)
    # 1. Aktif stream hub'ın son çözülen karesinin en-boy oranından anında (0ms!) anla
    with _HUBS_LOCK:
        hub = _HUBS.get(serial)
    if hub is not None and hub.last_frame_size:
        fw, fh = hub.last_frame_size
        if fw > fh:
            return (max(w, h), min(w, h))
        return (min(w, h), max(w, h))

    # 2. Hub yoksa 3 sn önbellekli dumpsys fallback
    now = time.monotonic()
    cached = _ORIENT_CACHE.get(serial)
    if cached and (now - cached[1]) < 3.0:
        return (h, w) if cached[0] else (w, h)
    try:
        _, out, _ = _run_adb(["shell", "dumpsys", "display"], serial=serial, timeout=2)
        m = re.search(r"mCurrentOrientation=(\d)", out or "")
        is_land = bool(m and m.group(1) in ("1", "3"))
        _ORIENT_CACHE[serial] = (is_land, now)
        return (h, w) if is_land else (w, h)
    except Exception:
        return (w, h)


def _get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# ----------------------------- KALICI ADB SHELL (~15ms DOKUNMA) -----------------------------

class PersistentDeviceShell:
    """Her cihaz için açık kalan tek bir 'adb shell' süreci ile anlık input gönderir."""

    def __init__(self, serial):
        self.serial = serial
        self.lock = threading.Lock()
        self.proc = None

    def _ensure_started(self):
        if self.proc is not None and self.proc.poll() is None:
            return
        self.proc = subprocess.Popen(
            [_adb_bin(), "-s", str(self.serial), "shell"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **_popen_kwargs(),
        )

    def send(self, shell_cmd: str):
        with self.lock:
            try:
                self._ensure_started()
                self.proc.stdin.write((shell_cmd.strip() + "\n").encode("utf-8"))
                self.proc.stdin.flush()
                return True
            except Exception:
                try:
                    if self.proc:
                        self.proc.terminate()
                except Exception:
                    pass
                self.proc = None
                self._ensure_started()
                self.proc.stdin.write((shell_cmd.strip() + "\n").encode("utf-8"))
                self.proc.stdin.flush()
                return True


def _get_shell(serial) -> PersistentDeviceShell:
    with _SHELLS_LOCK:
        sh = _SHELLS.get(serial)
        if sh is None:
            sh = PersistentDeviceShell(serial)
            _SHELLS[serial] = sh
        return sh


# ----------------------------- DONANIM H.264 CANLI EKRAN HUB'I -----------------------------

STREAM_PROFILES = {
    "ultra": {"max_size": 1024, "max_fps": 45, "bit_rate": 4000000, "jpeg_quality": 76, "min_frame_gap": 0.020, "label": "Ultra 1024p"},
    "hd":    {"max_size": 960,  "max_fps": 35, "bit_rate": 2600000, "jpeg_quality": 74, "min_frame_gap": 0.026, "label": "HD 960p"},
    "mid":   {"max_size": 800,  "max_fps": 28, "bit_rate": 1600000, "jpeg_quality": 68, "min_frame_gap": 0.033, "label": "800p"},
    "eco":   {"max_size": 640,  "max_fps": 22, "bit_rate": 950000,  "jpeg_quality": 60, "min_frame_gap": 0.042, "label": "Hızlı 640p"},
}


def _probe_wifi_rtt_ms(serial: str):
    """Wi-Fi ADB (IP:PORT) hedefine hızlı TCP RTT (ms) ölçer."""
    if ":" not in str(serial):
        return None
    try:
        host, port_s = str(serial).rsplit(":", 1)
        port = int(port_s)
    except Exception:
        return None
    best = None
    for _ in range(2):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.6)
        t0 = time.perf_counter()
        try:
            s.connect((host, port))
            dt = (time.perf_counter() - t0) * 1000.0
            if best is None or dt < best:
                best = dt
        except Exception:
            pass
        finally:
            try:
                s.close()
            except Exception:
                pass
    return round(best, 1) if best is not None else None

def _capture_single_jpeg(serial, max_height=800, quality=65):
    rc, raw_png, _ = _run_adb(["exec-out", "screencap", "-p"], serial=serial, timeout=8, binary=True)
    if rc != 0 or not raw_png or not raw_png.startswith(b"\x89PNG"):
        return None
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(raw_png)).convert("RGB")
        w, h = img.size
        if h > max_height:
            ratio = max_height / float(h)
            img = img.resize((int(w * ratio), max_height), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=False)
        return buf.getvalue()
    except Exception:
        return raw_png


class DeviceStreamHub:
    """
    Tek bir cihaz için arka planda H.264 donanım akışı (screenrecord --output-format=h264)
    çözer ve en son JPEG kareyi bağlı tüm tarayıcı izleyicilerine anında dağıtır.
    """

    def __init__(self, serial):
        self.serial = serial
        self.cond = threading.Condition()
        self.latest_jpeg = None
        self.last_frame_size = None
        self.frame_seq = 0
        self.viewers = 0
        self._running = False
        self._thread = None
        self._proc = None
        self._sock = None
        self._ctrl_sock = None
        self._ctrl_lock = threading.Lock()
        self._jar_pushed = False
        self.quality_mode = "auto"
        self.active_profile_key = "ultra" if ":" not in str(serial) else "hd"
        self.last_rtt_ms = None

    def _choose_profile_key(self):
        if self.quality_mode in STREAM_PROFILES:
            return self.quality_mode
        if ":" not in str(self.serial):
            self.last_rtt_ms = None
            return "ultra"
        rtt = _probe_wifi_rtt_ms(self.serial)
        self.last_rtt_ms = rtt
        if rtt is None:
            return "mid"
        if rtt < 18.0:
            return "hd"
        if rtt < 55.0:
            return "mid"
        return "eco"

    def get_quality_info(self):
        pk = self.active_profile_key if self.active_profile_key in STREAM_PROFILES else "mid"
        prof = STREAM_PROFILES[pk]
        return {
            "mode": self.quality_mode,
            "profile": pk,
            "label": prof["label"],
            "max_size": prof["max_size"],
            "max_fps": prof["max_fps"],
            "rtt_ms": self.last_rtt_ms,
            "is_wifi": ":" in str(self.serial),
        }

    def _compute_stream_size(self):
        w, h = _get_effective_size(self.serial)
        # H.264 için 16'nın katı, net ve hızlı çözünürlük (maks kenar ~960px)
        max_side = 960
        longest = max(w, h)
        if longest > max_side:
            scale = max_side / float(longest)
            sw = max(256, int(w * scale) // 16 * 16)
            sh = max(256, int(h * scale) // 16 * 16)
        else:
            sw = (w // 16) * 16
            sh = (h // 16) * 16
        return f"{sw}x{sh}"

    def _publish(self, jpeg_bytes):
        if not jpeg_bytes:
            return
        with self.cond:
            self.latest_jpeg = jpeg_bytes
            self.frame_seq += 1
            self.cond.notify_all()

    def _start_if_needed(self):
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _stop_proc(self):
        for attr in ("_ctrl_sock", "_sock"):
            s = getattr(self, attr, None)
            setattr(self, attr, None)
            if s is not None:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    s.close()
                except Exception:
                    pass
        p = self._proc
        self._proc = None
        if p is not None:
            try:
                p.terminate()
                p.wait(timeout=1.0)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    def inject_touch(self, phase: str, norm_x: float, norm_y: float) -> bool:
        """scrcpy control soketi üzerinden gerçek zamanlı parmak dokunuşu (DOWN/MOVE/UP) gönderir."""
        cs = self._ctrl_sock
        if cs is None:
            return False
        action_map = {"down": 0, "up": 1, "move": 2}
        act = action_map.get(phase)
        if act is None:
            return False
        sw, sh = self.last_frame_size or _get_effective_size(self.serial)
        sw = max(1, int(sw))
        sh = max(1, int(sh))
        nx = max(0.0, min(1.0, float(norm_x)))
        ny = max(0.0, min(1.0, float(norm_y)))
        px = max(0, min(sw - 1, int(nx * sw)))
        py = max(0, min(sh - 1, int(ny * sh)))
        pressure = 0 if act == 1 else 0xFFFF
        # scrcpy v3.1 INJECT_TOUCH_EVENT (32 byte):
        # type=2, action, pointerId=1 (finger), x, y, screenW, screenH, pressure, actionButton=0, buttons=0
        pkt = struct.pack(">BBqiiHHHII", 2, act, 1, px, py, sw, sh, pressure, 0, 0)
        with self._ctrl_lock:
            try:
                cs.sendall(pkt)
                return True
            except Exception:
                return False

    def inject_scroll_swipe(self, norm_x: float, norm_y: float, dx: float, dy: float) -> bool:
        """Fare tekerleğini akıcı çok adımlı gerçek parmak kaydırmasına çevirir."""
        if self._ctrl_sock is None:
            return False

        def _run():
            x0 = max(0.15, min(0.85, float(norm_x)))
            y0 = max(0.20, min(0.80, float(norm_y)))
            if abs(dx) > abs(dy):
                step_x = -0.32 if dx > 0 else 0.32
                step_y = 0.0
            else:
                step_x = 0.0
                # Tekerlek aşağı (dy > 0) -> parmak yukarı kayar (negatif y)
                step_y = -0.34 if dy > 0 else 0.34
            x1 = max(0.05, min(0.95, x0 + step_x))
            y1 = max(0.08, min(0.92, y0 + step_y))
            steps = 7
            self.inject_touch("down", x0, y0)
            for i in range(1, steps + 1):
                t = i / float(steps)
                self.inject_touch("move", x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
                time.sleep(0.012)
            self.inject_touch("up", x1, y1)

        threading.Thread(target=_run, daemon=True).start()
        return True

    def _loop(self):
        import av
        try:
            av.logging.set_level(av.logging.CRITICAL)
        except Exception:
            pass

        is_wifi = ":" in str(self.serial)

        stream_mode = "scrcpy" if os.path.exists(SCRCPY_SERVER_JAR) else "screenrecord"
        scrcpy_fails = 0
        sr_fails = 0
        if stream_mode == "scrcpy" and not self._jar_pushed:
            try:
                rc_p, _, _ = _run_adb(["push", SCRCPY_SERVER_JAR, "/data/local/tmp/scrcpy-server.jar"], serial=self.serial, timeout=10)
                if rc_p == 0:
                    _run_adb(["shell", "chmod 444 /data/local/tmp/scrcpy-server.jar"], serial=self.serial, timeout=4)
                    self._jar_pushed = True
            except Exception:
                stream_mode = "screenrecord"

        while self._running:
            with self.cond:
                if self.viewers <= 0:
                    self._running = False
                    break

            # Her akış başlangıcında Wi-Fi gücüne (RTT) veya kullanıcı seçimine göre profil belirle
            profile_key = self._choose_profile_key()
            self.active_profile_key = profile_key
            prof = STREAM_PROFILES[profile_key]
            max_size = prof["max_size"]
            max_fps = prof["max_fps"]
            bit_rate = prof["bit_rate"]
            jpeg_quality = prof["jpeg_quality"]
            min_frame_gap = prof["min_frame_gap"]
            last_probe_ts = time.monotonic()
            pending_switch_key = None
            pending_switch_hits = 0

            if stream_mode == "scrcpy":
                local_port = None
                sock = None
                try:
                    tmp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    tmp_sock.bind(("127.0.0.1", 0))
                    local_port = tmp_sock.getsockname()[1]
                    tmp_sock.close()

                    scid = f"{random.randint(1, 0x7FFFFFFF):08x}"
                    _run_adb(["forward", f"tcp:{local_port}", f"localabstract:scrcpy_{scid}"], serial=self.serial, timeout=6)

                    # Ilk deneme donanim encoder, 2. deneme yazilimsal H.264 encoder (Samsung S22 vb. uyumluluk)
                    enc_opt = ""
                    eff_max_size = max_size
                    if scrcpy_fails == 1:
                        enc_opt = " video_encoder=c2.android.avc.encoder"
                        eff_max_size = min(max_size, 720)

                    proc = subprocess.Popen(
                        [
                            _adb_bin(), "-s", str(self.serial), "shell",
                            f"CLASSPATH=/data/local/tmp/scrcpy-server.jar app_process / com.genymobile.scrcpy.Server {SCRCPY_VERSION} "
                            f"scid={scid} tunnel_forward=true video=true audio=false control=true clipboard_autosync=false "
                            f"video_codec=h264 max_size={eff_max_size} max_fps={max_fps} video_bit_rate={bit_rate}{enc_opt} "
                            f"send_device_meta=false send_frame_meta=false send_codec_meta=false send_dummy_byte=false cleanup=false"
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        **_popen_kwargs(),
                    )
                    self._proc = proc
                    codec = av.CodecContext.create("h264", "r")
                    try:
                        low_delay_flag = (
                            getattr(av.codec.context.Flags, "LOW_DELAY", None)
                            or getattr(av.codec.context.Flags, "low_delay", None)
                        )
                        if low_delay_flag is not None:
                            codec.flags |= low_delay_flag
                    except Exception:
                        pass
                    last_encode_ts = 0.0

                    # Server soketleri hazır olana kadar bağlan (1. video, 2. control)
                    first_data = b""
                    ctrl_sock = None
                    for _ in range(30):
                        if not self._running or proc.poll() is not None:
                            break
                        s = None
                        cs = None
                        try:
                            s = socket.create_connection(("127.0.0.1", local_port), timeout=1.5)
                            try:
                                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                            except Exception:
                                pass
                            cs = socket.create_connection(("127.0.0.1", local_port), timeout=1.5)
                            try:
                                cs.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                            except Exception:
                                pass
                            s.settimeout(2.0)
                            first_data = s.recv(16384)
                            if first_data:
                                sock = s
                                ctrl_sock = cs
                                self._sock = s
                                self._ctrl_sock = cs
                                break
                            s.close()
                            cs.close()
                            time.sleep(0.2)
                        except Exception:
                            for tmp in (s, cs):
                                if tmp is not None:
                                    try:
                                        tmp.close()
                                    except Exception:
                                        pass
                            time.sleep(0.2)

                    if sock is None:
                        scrcpy_fails += 1
                        err_hint = ""
                        try:
                            if proc.stderr and proc.poll() is not None:
                                err_hint = proc.stderr.read().decode("utf-8", errors="ignore").strip()[-220:]
                        except Exception:
                            pass
                        print(f"[SCRCPY BAGLANTI UYARI {self.serial}] deneme={scrcpy_fails} {err_hint}")
                        # Ekran uykudaysa uyandir + anlik 1 kare yayinla ki ekran bos kalmasin
                        try:
                            _get_shell(self.serial).send("input keyevent KEYCODE_WAKEUP")
                        except Exception:
                            pass
                        jpg = _capture_single_jpeg(self.serial)
                        if jpg:
                            self._publish(jpg)
                        if scrcpy_fails >= 2:
                            print(f"[SCRCPY FALLBACK {self.serial}] 30FPS native H.264 screenrecord moduna gecildi.")
                            stream_mode = "screenrecord"
                        continue

                    scrcpy_fails = 0
                    pending = first_data
                    while self._running:
                        with self.cond:
                            if self.viewers <= 0:
                                break
                        if pending:
                            chunk = pending
                            pending = b""
                        else:
                            try:
                                chunk = sock.recv(16384)
                                if not chunk:
                                    break
                            except socket.timeout:
                                if proc.poll() is not None:
                                    break
                                continue

                        try:
                            packets = codec.parse(chunk)
                        except Exception:
                            continue
                        for pkt in packets:
                            try:
                                frames = codec.decode(pkt)
                            except Exception:
                                continue
                            if not frames:
                                continue
                            now = time.monotonic()
                            if (now - last_encode_ts) < min_frame_gap:
                                continue
                            last_encode_ts = now
                            fr = frames[-1]
                            self.last_frame_size = (fr.width, fr.height)
                            try:
                                img = fr.to_image()
                            except Exception:
                                try:
                                    # Xiaomi / Nothing gibi cihazlarda HDR / renk araligi (swscale Operation not supported) duzeltmesi
                                    from av.video.reformatter import Colorspace, ColorRange
                                    img = fr.reformat(
                                        format="rgb24",
                                        src_colorspace=Colorspace.ITU709,
                                        dst_colorspace=Colorspace.ITU709,
                                        src_color_range=ColorRange.MPEG,
                                        dst_color_range=ColorRange.JPEG,
                                    ).to_image()
                                except Exception:
                                    try:
                                        img = fr.reformat(format="rgb24").to_image()
                                    except Exception:
                                        continue
                            buf = io.BytesIO()
                            img.save(buf, format="JPEG", quality=jpeg_quality, optimize=False)
                            self._publish(buf.getvalue())

                        # Wi-Fi Oto modunda 10 saniyede bir sinyal/gecikme ölç; kalite seviyesi
                        # üst üste 2 kez değişirse çözünürlüğü otomatik uyarla (responsive)
                        if is_wifi and self.quality_mode == "auto" and (time.monotonic() - last_probe_ts) >= 10.0:
                            last_probe_ts = time.monotonic()
                            rec_key = self._choose_profile_key()
                            if rec_key != profile_key:
                                if rec_key == pending_switch_key:
                                    pending_switch_hits += 1
                                else:
                                    pending_switch_key = rec_key
                                    pending_switch_hits = 1
                                if pending_switch_hits >= 2:
                                    break
                            else:
                                pending_switch_key = None
                                pending_switch_hits = 0
                except Exception as e:
                    if self._running:
                        import traceback as _tb
                        ln = _tb.extract_tb(e.__traceback__)[-1].lineno if e.__traceback__ else 0
                        print(f"[SCRCPY VIDEO UYARI {self.serial} L{ln}] {e}")
                        time.sleep(0.5)
                finally:
                    if sock is not None:
                        try:
                            sock.close()
                        except Exception:
                            pass
                    self._stop_proc()
                    if local_port is not None:
                        try:
                            _run_adb(["forward", "--remove", f"tcp:{local_port}"], serial=self.serial, timeout=4)
                        except Exception:
                            pass
            elif stream_mode == "screenrecord":
                # Samsung S22 vb. scrcpy stack-corruption veren cihazlar icin 30FPS donanim H.264 akisi
                got_frame = False
                try:
                    sz = self._compute_stream_size()
                    proc = subprocess.Popen(
                        [
                            _adb_bin(), "-s", str(self.serial), "exec-out",
                            "screenrecord", "--output-format=h264",
                            "--bit-rate", str(min(bit_rate, 3000000)),
                            "--size", sz, "-"
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        **_popen_kwargs(),
                    )
                    self._proc = proc
                    codec = av.CodecContext.create("h264", "r")
                    try:
                        low_delay_flag = (
                            getattr(av.codec.context.Flags, "LOW_DELAY", None)
                            or getattr(av.codec.context.Flags, "low_delay", None)
                        )
                        if low_delay_flag is not None:
                            codec.flags |= low_delay_flag
                    except Exception:
                        pass
                    last_encode_ts = 0.0
                    while self._running:
                        with self.cond:
                            if self.viewers <= 0:
                                break
                        chunk = proc.stdout.read1(16384) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
                        if not chunk:
                            break
                        try:
                            packets = codec.parse(chunk)
                        except Exception:
                            continue
                        for pkt in packets:
                            try:
                                frames = codec.decode(pkt)
                            except Exception:
                                continue
                            if not frames:
                                continue
                            now = time.monotonic()
                            if (now - last_encode_ts) < min_frame_gap:
                                continue
                            last_encode_ts = now
                            fr = frames[-1]
                            self.last_frame_size = (fr.width, fr.height)
                            try:
                                img = fr.to_image()
                            except Exception:
                                try:
                                    img = fr.reformat(format="rgb24").to_image()
                                except Exception:
                                    continue
                            buf = io.BytesIO()
                            img.save(buf, format="JPEG", quality=jpeg_quality, optimize=False)
                            self._publish(buf.getvalue())
                            got_frame = True
                except Exception as e:
                    if self._running:
                        print(f"[SCREENRECORD H264 UYARI {self.serial}] {e}")
                finally:
                    self._stop_proc()
                if got_frame:
                    sr_fails = 0
                else:
                    sr_fails += 1
                    if sr_fails >= 2:
                        print(f"[SCREENRECORD FALLBACK {self.serial}] screencap moduna gecildi.")
                        stream_mode = "screencap"
                    time.sleep(0.3)
            else:
                jpg = _capture_single_jpeg(self.serial)
                if jpg:
                    self._publish(jpg)
                time.sleep(0.4)

        self._running = False

    def subscribe(self):
        with self.cond:
            self.viewers += 1
            self._start_if_needed()
        last_seq = -1
        try:
            while True:
                with self.cond:
                    if self.frame_seq == last_seq:
                        self.cond.wait(timeout=2.0)
                    frame = self.latest_jpeg
                    seq = self.frame_seq
                if frame and seq != last_seq:
                    last_seq = seq
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n"
                        + frame + b"\r\n"
                    )
        except GeneratorExit:
            pass
        finally:
            with self.cond:
                self.viewers = max(0, self.viewers - 1)
                if self.viewers == 0:
                    self._running = False
                    self._stop_proc()


def _get_hub(serial) -> DeviceStreamHub:
    with _HUBS_LOCK:
        hub = _HUBS.get(serial)
        if hub is None:
            hub = DeviceStreamHub(serial)
            _HUBS[serial] = hub
        return hub


def list_adb_devices():
    rc, out, err = _run_adb(["devices", "-l"], timeout=8)
    if rc != 0:
        return {"success": False, "error": err or "ADB çalıştırılamadı.", "devices": []}

    raw_rows = []
    for line in (out or "").splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial = parts[0]
        state = "no_permissions" if (parts[1] == "no" and len(parts) > 2 and parts[2].startswith("perm")) else parts[1]
        meta = {}
        for p in parts[2:]:
            if ":" in p:
                k, v = p.split(":", 1)
                meta[k] = v
        raw_rows.append((serial, state, meta))

    notes_map = _load_device_notes()

    def _enrich(row):
        serial, state, meta = row
        dev = {
            "serial": serial,
            "state": state,
            "connection_type": "wifi" if ":" in serial else "usb",
            "model": meta.get("model", serial).replace("_", " "),
            "product": meta.get("product", ""),
            "manufacturer": "",
            "android_version": "",
            "battery": None,
            "width": 1080,
            "height": 2400,
            "note": notes_map.get(serial, ""),
        }
        if state == "device":
            try:
                _, props_out, _ = _run_adb(
                    ["shell", "getprop ro.product.manufacturer; getprop ro.product.model; getprop ro.build.version.release"],
                    serial=serial,
                    timeout=4,
                )
                plines = [x.strip() for x in (props_out or "").splitlines()]
                if len(plines) >= 1 and plines[0]:
                    dev["manufacturer"] = plines[0]
                if len(plines) >= 2 and plines[1]:
                    dev["model"] = plines[1]
                if len(plines) >= 3 and plines[2]:
                    dev["android_version"] = plines[2]

                w, h = _get_device_size(serial)
                dev["width"], dev["height"] = w, h

                _, bat_out, _ = _run_adb(["shell", "dumpsys battery"], serial=serial, timeout=3)
                mb = re.search(r"level:\s*(\d+)", bat_out or "")
                if mb:
                    dev["battery"] = int(mb.group(1))
            except Exception:
                pass
        return dev

    if len(raw_rows) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(raw_rows))) as ex:
            devices = list(ex.map(_enrich, raw_rows))
    else:
        devices = [_enrich(r) for r in raw_rows]

    return {
        "success": True,
        "host": socket.gethostname(),
        "ip": _get_local_ip(),
        "devices": devices,
    }


# ----------------------------- ROUTES -----------------------------

@app.route("/")
def index_page():
    return render_template("index.html", host_name=socket.gethostname(), host_ip=_get_local_ip())


@app.route("/api/health", methods=["GET"])
def api_health():
    return jsonify({
        "success": True,
        "service": "Phone Bridge",
        "host": socket.gethostname(),
        "ip": _get_local_ip(),
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })


@app.route("/api/restart", methods=["POST"])
def api_restart():
    """Phone Bridge sunucusunu temizce yeniden başlatır (Baslat_PhoneBridge.bat exit code 42 ile tekrar açar)."""
    def _do_restart():
        time.sleep(0.4)
        os._exit(42)

    threading.Thread(target=_do_restart, daemon=True).start()
    return jsonify({"success": True, "message": "Sunucu yeniden başlatılıyor..."})


@app.route("/api/devices", methods=["GET"])
def api_devices():
    return jsonify(list_adb_devices())


@app.route("/api/device/<serial>/note", methods=["POST"])
def api_device_note(serial):
    d = request.get_json(silent=True) or {}
    note = str(d.get("note") or "").strip()[:160]
    _save_device_note(serial, note)
    return jsonify({
        "success": True,
        "serial": serial,
        "note": note,
        "message": "Cihaz açıklaması kaydedildi." if note else "Cihaz açıklaması temizlendi.",
    })


@app.route("/api/adb/reauth", methods=["POST"])
def api_adb_reauth():
    """
    unauthorized / offline / no_permissions cihazlarda telefon ekranına
    USB Hata Ayıklama izin penceresini yeniden göndermek için ADB bağlantısını yeniler.
    """
    d = request.get_json(silent=True) or {}
    serial = str(d.get("serial") or "").strip()
    try:
        if serial:
            _run_adb(["reconnect", "offline"], serial=serial, timeout=5)
        _run_adb(["kill-server"], timeout=6)
        time.sleep(0.4)
        _run_adb(["start-server"], timeout=10)
        time.sleep(0.8)
        return jsonify({
            "success": True,
            "message": "ADB yenilendi — telefon ekranında USB Hata Ayıklama izin penceresi açıldıysa onaylayın.",
        })
    except Exception as e:
        return jsonify({"success": False, "error": f"ADB yenileme hatası: {e}"}), 500


def _get_device_wifi_ip(serial):
    """Telefonun Wi-Fi (wlan0) IP adresini ADB üzerinden okur."""
    rc, out, _ = _run_adb(["shell", "ip", "-f", "inet", "addr", "show", "wlan0"], serial=serial, timeout=6)
    m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", out or "")
    if m:
        return m.group(1)
    rc2, out2, _ = _run_adb(["shell", "ip", "route"], serial=serial, timeout=6)
    m2 = re.search(r"src\s+(\d+\.\d+\.\d+\.\d+)", out2 or "")
    if m2:
        return m2.group(1)
    return ""


@app.route("/api/device/<serial>/enable-wifi", methods=["POST"])
def api_device_enable_wifi(serial):
    """USB ile bağlı telefonu tek tıkla adb tcpip 5555 moduna alıp Wi-Fi üzerinden bağlar."""
    if ":" in str(serial):
        return jsonify({"success": True, "wifi_serial": serial, "message": "Cihaz zaten Wi-Fi üzerinden bağlı."})

    try:
        ip = _get_device_wifi_ip(serial)
        if not ip:
            return jsonify({
                "success": False,
                "error": "Telefonun Wi-Fi IP adresi okunamadı. Telefonun Wi-Fi ağına bağlı olduğundan emin olun."
            }), 400

        rc1, out1, err1 = _run_adb(["tcpip", "5555"], serial=serial, timeout=10)
        if rc1 != 0:
            return jsonify({"success": False, "error": f"adb tcpip 5555 hatası: {err1 or out1}"}), 500

        time.sleep(1.6)
        target = f"{ip}:5555"
        rc2, out2, err2 = _run_adb(["connect", target], timeout=10)
        combined = f"{out2} {err2}".strip()
        if rc2 == 0 and ("connected" in combined.lower() or "already connected" in combined.lower()):
            return jsonify({
                "success": True,
                "ip": ip,
                "wifi_serial": target,
                "message": f"Wi-Fi bağlantısı kuruldu ({target})! Artık USB kablosunu çekebilirsiniz."
            })
        return jsonify({
            "success": False,
            "ip": ip,
            "error": f"tcpip 5555 açıldı ancak {target} adresine bağlanılamadı ({combined})."
        }), 500
    except subprocess.TimeoutExpired:
        return jsonify({"success": False, "error": "ADB Wi-Fi bağlantısı zaman aşımına uğradı. Telefonun aynı Wi-Fi'de olduğundan emin olun."}), 504
    except Exception as e:
        return jsonify({"success": False, "error": f"Wi-Fi geçiş hatası: {e}"}), 500


@app.route("/api/wifi/connect", methods=["POST"])
def api_wifi_connect():
    d = request.get_json(silent=True) or {}
    raw = str(d.get("address") or "").strip()
    if not raw:
        return jsonify({"success": False, "error": "IP adresi gerekli (ör. 192.168.1.45)"}), 400
    target = raw if ":" in raw else f"{raw}:5555"
    rc, out, err = _run_adb(["connect", target], timeout=10)
    combined = f"{out} {err}".strip()
    if rc == 0 and ("connected" in combined.lower() or "already connected" in combined.lower()):
        return jsonify({"success": True, "wifi_serial": target, "message": f"{target} bağlandı."})
    return jsonify({"success": False, "error": combined or "Bağlanılamadı."}), 500


@app.route("/api/wifi/disconnect", methods=["POST"])
def api_wifi_disconnect():
    d = request.get_json(silent=True) or {}
    target = str(d.get("address") or "").strip()
    if not target:
        return jsonify({"success": False, "error": "Adres gerekli"}), 400
    _run_adb(["disconnect", target], timeout=6)
    return jsonify({"success": True, "message": f"{target} bağlantısı kesildi."})


@app.route("/api/device/<serial>/stream", methods=["GET"])
def api_device_stream(serial):
    """Yüksek hızlı donanım H.264 -> MJPEG canlı ekran akışı."""
    hub = _get_hub(serial)
    return Response(
        hub.subscribe(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.route("/api/device/<serial>/quality", methods=["GET", "POST"])
def api_device_quality(serial):
    hub = _get_hub(serial)
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        mode = str(d.get("mode") or "auto").strip().lower()
        if mode != "auto" and mode not in STREAM_PROFILES:
            return jsonify({"success": False, "error": "Geçersiz kalite modu"}), 400
        hub.quality_mode = mode
        hub._stop_proc()
    info = hub.get_quality_info()
    info["success"] = True
    return jsonify(info)


@app.route("/api/device/<serial>/screenshot", methods=["GET"])
def api_device_screenshot(serial):
    rc, raw_png, err = _run_adb(["exec-out", "screencap", "-p"], serial=serial, timeout=10, binary=True)
    if rc != 0 or not raw_png:
        return jsonify({"success": False, "error": err or "Ekran görüntüsü alınamadı."}), 500
    fname = f"device_{serial}_{int(time.time())}.png"
    return Response(
        raw_png,
        mimetype="image/png",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.route("/api/device/<serial>/extract-text", methods=["GET"])
def api_device_extract_text(serial):
    """
    OCR gerektirmeden Android UI hiyerarsisinden (uiautomator dump) ekrandaki
    tum metinleri birebir (%100 dogru karakterlerle) ceker.
    """
    import xml.etree.ElementTree as ET

    rc, xml_out, err = _run_adb(
        ["shell", "uiautomator dump /data/local/tmp/pb_ui.xml >/dev/null 2>&1 && cat /data/local/tmp/pb_ui.xml"],
        serial=serial,
        timeout=12,
    )
    xml_str = (xml_out or "").strip()
    xml_start = xml_str.find("<hierarchy")
    if xml_start < 0:
        return jsonify({
            "success": False,
            "error": err or "Ekrandaki metin ağacı alınamadı (ekran kilitli veya korumalı uygulama olabilir).",
        }), 500

    try:
        root = ET.fromstring(xml_str[xml_start:])
    except Exception as e:
        return jsonify({"success": False, "error": f"UI XML ayrıştırılamadı: {e}"}), 500

    items = []
    seen = set()
    for node in root.iter("node"):
        txt = (node.attrib.get("text") or "").strip()
        desc = (node.attrib.get("content-desc") or "").strip()
        val = txt or desc
        if not val or len(val) > 500:
            continue
        if val not in seen:
            seen.add(val)
            items.append(val)

    return jsonify({
        "success": True,
        "count": len(items),
        "items": items,
        "full_text": "\n".join(items),
    })


@app.route("/api/device/<serial>/action", methods=["POST"])
def api_device_action(serial):
    d = request.get_json(silent=True) or {}
    action = str(d.get("action") or "").strip().lower()

    try:
        if action == "touch":
            phase = str(d.get("phase") or "").strip().lower()
            nx = float(d.get("x", 0.5))
            ny = float(d.get("y", 0.5))
            with _HUBS_LOCK:
                hub = _HUBS.get(serial)
            if hub is not None and hub.inject_touch(phase, nx, ny):
                return jsonify({"success": True, "mode": "scrcpy"})
            return jsonify({"success": False, "mode": "fallback"}), 200

        if action == "scroll":
            nx = float(d.get("x", 0.5))
            ny = float(d.get("y", 0.5))
            dx = float(d.get("dx", 0.0))
            dy = float(d.get("dy", 0.0))
            with _HUBS_LOCK:
                hub = _HUBS.get(serial)
            if hub is not None and hub.inject_scroll_swipe(nx, ny, dx, dy):
                return jsonify({"success": True, "mode": "scrcpy"})
            # Fallback: ADB input swipe
            w, h = _get_effective_size(serial)
            sh = _get_shell(serial)
            px = max(0, min(w - 1, int(max(0.15, min(0.85, nx)) * w)))
            y1 = int((0.72 if dy > 0 else 0.28) * h)
            y2 = int((0.28 if dy > 0 else 0.72) * h)
            sh.send(f"input swipe {px} {y1} {px} {y2} 170")
            return jsonify({"success": True, "mode": "adb"})

        w, h = _get_effective_size(serial)
        sh = _get_shell(serial)

        if action == "tap":
            px = max(0, min(w - 1, int(float(d.get("x", 0.5)) * w)))
            py = max(0, min(h - 1, int(float(d.get("y", 0.5)) * h)))
            sh.send(f"input tap {px} {py}")
            return jsonify({"success": True, "x": px, "y": py})

        if action == "swipe":
            x1 = max(0, min(w - 1, int(float(d.get("x1", 0.5)) * w)))
            y1 = max(0, min(h - 1, int(float(d.get("y1", 0.5)) * h)))
            x2 = max(0, min(w - 1, int(float(d.get("x2", 0.5)) * w)))
            y2 = max(0, min(h - 1, int(float(d.get("y2", 0.5)) * h)))
            dur = max(80, min(1500, int(d.get("duration", 220))))
            sh.send(f"input swipe {x1} {y1} {x2} {y2} {dur}")
            return jsonify({"success": True})

        if action == "key":
            keycode = re.sub(r"[^A-Za-z0-9_]", "", str(d.get("keycode") or "").strip())
            if not keycode:
                return jsonify({"success": False, "error": "keycode gerekli"}), 400
            sh.send(f"input keyevent {keycode}")
            return jsonify({"success": True})

        if action == "text":
            txt = str(d.get("text") or "")
            if not txt:
                return jsonify({"success": False, "error": "Metin boş"}), 400
            safe_txt = txt.replace("\\", "").replace("'", "").replace('"', "").replace(" ", "%s")
            sh.send(f"input text '{safe_txt}'")
            return jsonify({"success": True})

        return jsonify({"success": False, "error": f"Bilinmeyen aksiyon: {action}"}), 400
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/device/<serial>/telecom", methods=["POST"])
def api_device_telecom(serial):
    d = request.get_json(silent=True) or {}
    cmd_type = str(d.get("type") or "").strip().lower()
    sh = _get_shell(serial)

    try:
        if cmd_type == "call":
            num = re.sub(r"[^0-9+*#]", "", str(d.get("number") or "").strip())
            if not num:
                return jsonify({"success": False, "error": "Numara gerekli"}), 400
            encoded = num.replace("#", "%23")
            sh.send(f"am start -a android.intent.action.CALL -d tel:{encoded}")
            return jsonify({"success": True, "message": f"{num} aranıyor..."})

        if cmd_type == "end_call":
            sh.send("input keyevent KEYCODE_ENDCALL")
            return jsonify({"success": True, "message": "Çağrı sonlandırıldı."})

        if cmd_type == "dial_4636":
            # Önce doğrudan Android Testing / RadioInfo ekranını açmayı dene; olmazsa tuş takımıyla tek tek tuşla
            rc_t, out_t, err_t = _run_adb(
                ["shell", "am", "start", "-n", "com.android.settings/.TestingSettings"],
                serial=serial,
                timeout=6,
            )
            if rc_t != 0 or "error" in f"{out_t} {err_t}".lower():
                rc_r, out_r, err_r = _run_adb(
                    ["shell", "am", "start", "-n", "com.android.phone/.settings.RadioInfo"],
                    serial=serial,
                    timeout=6,
                )
                if rc_r != 0 or "error" in f"{out_r} {err_r}".lower():
                    sh.send("am start -a android.intent.action.DIAL")
                    time.sleep(0.6)
                    # * # * # 4 6 3 6 # * # * (tek tek keyevent: STAR=17, POUND=18, 4=11, 6=13, 3=10)
                    for kc in [17, 18, 17, 18, 11, 13, 10, 13, 18, 17, 18, 17]:
                        sh.send(f"input keyevent {kc}")
                        time.sleep(0.08)
            return jsonify({"success": True, "message": "*#*#4636#*#* (Test Menüsü) açıldı."})

        if cmd_type == "dial_06":
            sh.send("am start -a android.intent.action.DIAL")
            time.sleep(0.5)
            # * # 0 6 # (STAR=17, POUND=18, 0=7, 6=13)
            for kc in [17, 18, 7, 13, 18]:
                sh.send(f"input keyevent {kc}")
                time.sleep(0.08)
            return jsonify({"success": True, "message": "*#06# (IMEI) tuşlandı."})

        if cmd_type == "airplane_on":
            sh.send("cmd connectivity airplane-mode enable")
            return jsonify({"success": True, "airplane": True, "message": "Uçak modu açıldı."})

        if cmd_type == "airplane_off":
            sh.send("cmd connectivity airplane-mode disable")
            return jsonify({"success": True, "airplane": False, "message": "Uçak modu kapatıldı."})

        if cmd_type == "airplane_toggle":
            _, cur_out, _ = _run_adb(["shell", "settings", "get", "global", "airplane_mode_on"], serial=serial, timeout=4)
            is_on = str(cur_out or "0").strip() == "1"
            if is_on:
                sh.send("cmd connectivity airplane-mode disable")
                return jsonify({"success": True, "airplane": False, "message": "Uçak modu kapatıldı."})
            sh.send("cmd connectivity airplane-mode enable")
            return jsonify({"success": True, "airplane": True, "message": "Uçak modu açıldı."})

        if cmd_type == "airplane_cycle":
            def _cycle():
                sh.send("cmd connectivity airplane-mode enable")
                time.sleep(3.0)
                sh.send("cmd connectivity airplane-mode disable")
            threading.Thread(target=_cycle, daemon=True).start()
            return jsonify({"success": True, "message": "Uçak modu açıldı — 3 sn sonra otomatik kapatılacak (şebeke yenileniyor)..."})

        if cmd_type == "wake":
            sh.send("input keyevent KEYCODE_WAKEUP")
            return jsonify({"success": True, "message": "Ekran uyandırıldı."})

        if cmd_type == "rotate_auto":
            sh.send("settings put system accelerometer_rotation 1")
            return jsonify({"success": True, "message": "Otomatik döndürme (içeriğe göre) açıldı."})

        if cmd_type == "rotate":
            # Mevcut user_rotation değerini oku (0: Dikey, 1: Yatay) ve değiştir
            _, rot_out, _ = _run_adb(["shell", "settings", "get", "system", "user_rotation"], serial=serial, timeout=5)
            cur = str(rot_out or "0").strip()
            nxt = "0" if cur in ("1", "3") else "1"
            sh.send("settings put system accelerometer_rotation 0")
            sh.send(f"settings put system user_rotation {nxt}")
            # Stream hub varsa yeni yönelimle temiz başlasın
            with _HUBS_LOCK:
                hub = _HUBS.get(serial)
            if hub is not None:
                hub._stop_proc()
            lbl = "Yatay" if nxt == "1" else "Dikey"
            return jsonify({"success": True, "rotation": int(nxt), "message": f"Ekran {lbl} moda döndürüldü."})

        return jsonify({"success": False, "error": f"Bilinmeyen telekom komutu: {cmd_type}"}), 400
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ----------------------------- CANLI SES AKIŞI -----------------------------

@app.route("/api/audio/devices", methods=["GET"])
def api_audio_devices():
    try:
        import sounddevice as sd
        devs = sd.query_devices()
        inputs = []
        default_in = sd.default.device[0] if isinstance(sd.default.device, (list, tuple)) else None
        for idx, dv in enumerate(devs):
            if dv.get("max_input_channels", 0) > 0:
                inputs.append({
                    "id": idx,
                    "name": dv.get("name", f"Input {idx}"),
                    "channels": int(dv.get("max_input_channels", 1)),
                    "samplerate": int(dv.get("default_samplerate", 16000)),
                    "is_default": idx == default_in,
                })
        return jsonify({"success": True, "devices": inputs})
    except Exception as e:
        return jsonify({"success": False, "error": str(e), "devices": []})


def _make_wav_header(sample_rate=16000, channels=1, bits_per_sample=16):
    byte_rate = sample_rate * channels * bits_per_sample // 8
    block_align = channels * bits_per_sample // 8
    data_size = 0x7FFFF000
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        data_size + 36,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )


@app.route("/api/device/<serial>/usb-audio", methods=["GET"])
def api_device_usb_audio(serial):
    """
    Android 11+ cihazlardan doğrudan USB üzerinden (scrcpy-server audio_codec=raw)
    48kHz stereo PCM canlı ses akışı:
    - source=output (varsayılan): YouTube / medya / uygulama sesi (tüm Android 11+)
    - source=voice-call / voice-call-downlink: GSM / VoLTE arama sesi (rootlu / uid=0 test cihazları)
    """
    source = str(request.args.get("source") or "output").strip().lower()
    raw_mode = str(request.args.get("raw") or "0").strip() == "1"
    if source not in ("output", "playback", "voice-call", "voice-call-downlink", "voice-call-uplink", "mic"):
        source = "output"

    use_v5 = os.path.exists(SCRCPY_AUDIO_JAR)
    if source.startswith("voice-call") and not use_v5:
        return jsonify({"success": False, "error": "voice-call için scrcpy-server-v5.2 gerekli."}), 500
    if not use_v5 and not os.path.exists(SCRCPY_SERVER_JAR):
        return jsonify({"success": False, "error": "scrcpy-server dosyası bulunamadı."}), 500

    jar_local = SCRCPY_AUDIO_JAR if use_v5 else SCRCPY_SERVER_JAR
    jar_remote = "/data/local/tmp/scrcpy-server-v5.2.jar" if use_v5 else "/data/local/tmp/scrcpy-server.jar"
    ver = SCRCPY_AUDIO_VERSION if use_v5 else SCRCPY_VERSION

    # Boş yerel TCP portu bul
    tmp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tmp_sock.bind(("127.0.0.1", 0))
    local_port = tmp_sock.getsockname()[1]
    tmp_sock.close()

    scid = f"{random.randint(1, 0x7FFFFFFF):08x}"
    push_key = f"{serial}:{ver}"
    if push_key not in _AUDIO_JAR_PUSHED:
        rc_p, _, _ = _run_adb(["push", jar_local, jar_remote], serial=serial, timeout=12)
        if rc_p == 0:
            _run_adb(["shell", f"chmod 444 {jar_remote}"], serial=serial, timeout=4)
            _AUDIO_JAR_PUSHED.add(push_key)
    _run_adb(["forward", f"tcp:{local_port}", f"localabstract:scrcpy_{scid}"], serial=serial, timeout=6)

    meta_flags = (
        "send_device_meta=false send_frame_meta=false send_dummy_byte=false cleanup=false"
        if use_v5 else
        "send_device_meta=false send_frame_meta=false send_codec_meta=false send_dummy_byte=false cleanup=false"
    )
    srv = subprocess.Popen(
        [
            _adb_bin(), "-s", str(serial), "shell",
            f"CLASSPATH={jar_remote} app_process / com.genymobile.scrcpy.Server {ver} "
            f"scid={scid} tunnel_forward=true video=false audio=true audio_source={source} audio_codec=raw control=false "
            f"{meta_flags}"
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **_popen_kwargs(),
    )

    def _usb_audio_gen():
        sock = None
        try:
            # Server soketi dinlemeye başlayana kadar bekle (maks ~4 sn)
            for _ in range(25):
                if srv.poll() is not None:
                    return
                try:
                    s = socket.create_connection(("127.0.0.1", local_port), timeout=1.5)
                    try:
                        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except Exception:
                        pass
                    s.settimeout(2.5)
                    first_chunk = s.recv(1024)
                    if first_chunk:
                        sock = s
                        # v5.2 başında 4 byte codec ID (b'\x00raw') gönderir — PCM akışından temizle
                        if use_v5 and first_chunk.startswith(b"\x00raw"):
                            first_chunk = first_chunk[4:]
                        if not raw_mode:
                            yield _make_wav_header(sample_rate=48000, channels=2, bits_per_sample=16)
                        if first_chunk:
                            yield first_chunk
                        break
                    s.close()
                    time.sleep(0.2)
                except Exception:
                    time.sleep(0.2)

            if sock is None:
                return

            while True:
                try:
                    data = sock.recv(1024)
                    if not data:
                        break
                    yield data
                except socket.timeout:
                    if srv.poll() is not None:
                        break
                    continue
                except GeneratorExit:
                    break
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            try:
                srv.terminate()
                srv.wait(timeout=1.5)
            except Exception:
                try:
                    srv.kill()
                except Exception:
                    pass
            try:
                _run_adb(["forward", "--remove", f"tcp:{local_port}"], serial=serial, timeout=4)
            except Exception:
                pass

    return Response(
        _usb_audio_gen(),
        mimetype="application/octet-stream" if raw_mode else "audio/wav",
        headers={
            "Cache-Control": "no-store, no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/api/audio/stream", methods=["GET"])
def api_audio_stream():
    try:
        import sounddevice as sd  # noqa: F401
    except Exception as e:
        return jsonify({"success": False, "error": f"PC ses girişi kullanılamıyor (PortAudio/sounddevice yok): {e}"}), 503

    dev_id = request.args.get("device", None, type=int)
    sample_rate = 16000
    channels = 1

    def _audio_gen():
        import queue
        import sounddevice as sd

        q = queue.Queue(maxsize=40)

        def _cb(indata, frames, time_info, status):
            try:
                q.put_nowait(bytes(indata))
            except queue.Full:
                pass

        yield _make_wav_header(sample_rate=sample_rate, channels=channels, bits_per_sample=16)
        with sd.RawInputStream(
            samplerate=sample_rate,
            blocksize=1600,
            device=dev_id,
            channels=channels,
            dtype="int16",
            callback=_cb,
        ):
            while True:
                try:
                    chunk = q.get(timeout=2.0)
                    yield chunk
                except queue.Empty:
                    continue
                except GeneratorExit:
                    break

    return Response(
        _audio_gen(),
        mimetype="audio/wav",
        headers={
            "Cache-Control": "no-store, no-cache",
            "X-Accel-Buffering": "no",
        },
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5055"))
    use_reloader = os.environ.get("PB_RELOAD", "1" if os.name == "nt" else "0") == "1"
    print("=" * 60)
    print(f"  PHONE BRIDGE (H.264 + scrcpy) -> http://{_get_local_ip()}:{port}")
    print(f"  Yerel Erisim                  -> http://127.0.0.1:{port}")
    print(f"  ADB Yolu                      -> {_adb_bin()}")
    print("=" * 60)
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=use_reloader, threaded=True)
