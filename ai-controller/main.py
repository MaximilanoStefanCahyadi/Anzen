"""
Smart Door Lock - Main Program (Integrated Liveness)

Fitur utama:
  - Face recognition lokal (OpenCV + face_recognition/dlib) dengan in-memory cache
  - Liveness pasif: deteksi gerakan alami (kedipan / gerak kepala), on/off dari webapp
  - Atomic QR One-Time Pass (claim -> open door -> finalize / rollback) & auto-expire
  - Remote OPEN command dengan proteksi timestamp basi & antrean saat cooldown
  - Relay solenoid non-blocking di thread terpisah + health ping + log asinkron ke Firebase
"""

import base64
import json
import math
import os
import queue
import re
import signal
import statistics
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

# systemd: jalankan dari folder skrip (path relatif) & log langsung muncul di journalctl
os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(line_buffering=True)

# Jendela preview hanya jika ada display; ANZEN_HEADLESS=1 memaksa tanpa jendela
SHOW_WINDOW = os.environ.get("ANZEN_HEADLESS") != "1" and bool(
    os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
)


def _stop(signum, _frame):
    print(f"[SYSTEM] Sinyal {signum} diterima, menghentikan program...")
    raise SystemExit(0)


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)

import cv2

cv2.setNumThreads(2)  # batasi thread OpenCV: CPU, panas & arus lebih rendah di Pi
import face_recognition
import numpy as np
from gpiozero import OutputDevice

from firebase_config import initialize_firebase

# ==========================================
# QR CODE SUPPORT
# ==========================================
try:
    from pyzbar import pyzbar

    QR_ENABLED = True
    print("[INFO] ✅ QR Code scanner aktif (pyzbar ditemukan).")
except ImportError:
    QR_ENABLED = False
    print("[WARNING] ⚠️  pyzbar tidak ditemukan. Install: pip install pyzbar")

# ==========================================
# KONFIGURASI
# ==========================================
GPIO_RELAY_PIN = 17          # GPIO BCM pin untuk relay solenoid (fisik pin 11)
RELAY_HOLD_TIME = 3          # detik relay ON (pintu terbuka)
HOLD_TIME = 1.0              # detik wajah harus terdeteksi sebelum cek liveness / pintu terbuka
TOLERANCE = 0.45             # toleransi jarak embedding wajah
FRAME_SKIP = 3               # proses face recognition setiap N frame (1 = setiap frame)
RECOG_REFRESH = 3.0          # detik: wajah dikenal yang dilacak di-encode ulang paling cepat tiap ini
TRACK_MIN_IOU = 0.3          # kemiripan kotak wajah antar-deteksi = orang yang sama (pelacakan)
INTRUDER_HOLD = 3.0          # detik hingga UNKNOWN dianggap penyusup
COOLDOWN_DURATION = 5        # detik cooldown setelah pintu terbuka
REARM_AWAY_TIME = 3.0        # detik wajah harus hilang dari kamera sebelum orang yang sama bisa buka lagi
HEALTH_PING_INTERVAL = 3     # detik interval kirim system health ke Firebase
QR_RESCAN_COOLDOWN = 5       # detik sebelum QR yang sama boleh di-scan ulang
QR_SCAN_EVERY = 2            # scan QR setiap N frame (1 = setiap frame; lebih besar = CPU lebih ringan)
CAMERA_RETRY_TIME = 10       # detik mencoba membuka kamera lagi sebelum keluar (systemd lalu restart)
PERF_LOG_EVERY = 10          # detik: cetak fps & waktu per tahap ke log untuk mencari lag (0 = mati)
CAMERA_WIDTH, CAMERA_HEIGHT = 640, 480  # resolusi kamera tetap; lebih besar = semua proses lebih berat
DETECT_WIDTH = 160           # lebar frame yang diperkecil untuk deteksi wajah, apa pun resolusi kamera.
                             # Wajah min ~80 px di sini (~2/3 tinggi frame). Naikkan (mis. 240) agar
                             # wajah lebih jauh/kecil terdeteksi; CPU naik kira-kira kuadratnya.
AUTO_EXPIRE_INTERVAL = 60    # detik interval auto-expire token

# --- Keamanan perintah remote & registrasi ---
COMMAND_MAX_AGE = 30         # detik; perintah dengan timestamp lebih tua dari ini diabaikan
REMOTE_PENDING_MAX = 10      # detik; perintah remote yang menunggu cooldown, lewat ini dibuang
MAX_NAME_LEN = 40            # panjang maksimum nama registrasi
MAX_IMAGE_B64 = 3_000_000    # ~2.2 MB gambar; lebih besar ditolak
REG_DIR = "registered_faces"
PENDING_LOGS = "pending_logs.jsonl"  # log yang gagal terkirim saat offline; dikirim ulang saat online

# --- Liveness (anti-spoof) untuk Face ID: deteksi gerakan alami, tanpa instruksi di layar ---
LIVENESS_SETTING_PATH = "settings/liveness_enabled"  # toggle dari webapp (true/false)
LIVENESS_ENABLED = True      # dipakai hanya jika LIVENESS_SETTING_PATH belum ada di Firebase
LIVENESS_TIMEOUT = 10.0      # detik menunggu gerakan alami (kedipan / kepala / mulut)
LIVENESS_LOST_TIMEOUT = 1.0  # detik wajah boleh hilang sebelum pengecekan dibatalkan
LIVENESS_MIN_IOU = 0.25      # kemiripan posisi kotak wajah antar-frame = wajah yang sama
LIVENESS_CALIB_FRAMES = 3    # jumlah frame awal untuk kalibrasi posisi diam (baseline)
LIVENESS_MIN_BASE_EAR = 0.15 # ambang minimum EAR netral saat kalibrasi
LIVENESS_BLINK_DROP = 0.70   # mata tertutup jika EAR < baseline * nilai ini
LIVENESS_BLINK_FRAMES = 1    # frame mata tertutup agar dihitung kedipan (1 = kedipan cepat alami ikut)
# Gerakan yang dihitung (perubahan dari posisi diam, arah mana saja). Angka = kalibrasi, setel di Pi.
LIVENESS_YAW_DELTA = 0.13    # menoleh kiri/kanan: geser horizontal hidung / lebar rahang
LIVENESS_PITCH_DELTA = 0.08  # mengangguk atas/bawah: geser vertikal hidung / jarak mata-dagu
LIVENESS_MOUTH_DELTA = 0.12  # gerak mulut: celah bibir dalam / lebar mulut
LIVENESS_ROLL_DELTA = 12.0   # memiringkan kepala ke bahu: derajat perubahan garis kedua mata
LIVENESS_ALLOW_TILT = False  # True = miring kepala ikut dihitung. RISIKO: memutar FOTO juga lolos
LIVENESS_MOTION_FRAMES = 2   # frame berturut-turut sebuah gerakan harus bertahan
LIVENESS_DELTAS = {"turn": LIVENESS_YAW_DELTA, "nod": LIVENESS_PITCH_DELTA, "mouth": LIVENESS_MOUTH_DELTA}
if LIVENESS_ALLOW_TILT:
    LIVENESS_DELTAS["tilt"] = LIVENESS_ROLL_DELTA
LIVENESS_DEBUG = True        # tampilkan EAR/yaw di layar untuk tuning
LIVENESS_MAX_FAILS = 3       # gagal sebanyak ini dalam LOCK_WINDOW -> Face ID dikunci sementara
LIVENESS_LOCK_WINDOW = 120   # detik
LIVENESS_LOCK_DURATION = 120 # detik Face ID dikunci (QR & remote tetap jalan)

ISO_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"


def utcnow() -> datetime:
    """UTC naive datetime."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_iso(s):
    """Parse 'YYYY-mm-ddTHH:MM:SS.fffZ' -> datetime, atau None jika gagal."""
    try:
        return datetime.strptime(s, ISO_FMT)
    except (ValueError, TypeError):
        return None


# ==========================================
# MODUL LIVENESS (GEOMETRI & STATE MACHINE)
# ==========================================
LV_RUNNING, LV_PASSED, LV_FAILED = "running", "passed", "failed"


def _dist(a, b) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def eye_aspect_ratio(eye) -> float:
    """
    Hitung Eye Aspect Ratio dari 6 titik landmark dlib:
    (outer corner, top1, top2, inner corner, bottom1, bottom2).
    """
    width = _dist(eye[0], eye[3])
    if width < 1e-6:
        return 0.0
    return (_dist(eye[1], eye[5]) + _dist(eye[2], eye[4])) / (2.0 * width)


def yaw_ratio(chin, nose_tip):
    """
    Posisi horizontal relatif ujung hidung di antara kedua ujung rahang (0.0..1.0).
    Mengembalikan None jika lebar rahang tidak valid.
    """
    xs = (chin[0][0], chin[-1][0])
    left, right = min(xs), max(xs)
    width = right - left
    if width < 1e-6:
        return None
    nose_x = sum(p[0] for p in nose_tip) / len(nose_tip)
    return (nose_x - left) / width


def _center(points):
    return (
        sum(p[0] for p in points) / len(points),
        sum(p[1] for p in points) / len(points),
    )


def pitch_ratio(left_eye, right_eye, nose_tip, chin):
    """Posisi vertikal relatif ujung hidung antara garis mata (0) dan ujung dagu (1)."""
    eye_y = (_center(left_eye)[1] + _center(right_eye)[1]) / 2.0
    span = chin[8][1] - eye_y  # chin[8] = titik dagu paling bawah
    if span < 1e-6:
        return None
    return (_center(nose_tip)[1] - eye_y) / span


def roll_degrees(left_eye, right_eye):
    """Sudut garis yang menghubungkan kedua mata (derajat; 0 = tegak)."""
    (lx, ly), (rx, ry) = _center(left_eye), _center(right_eye)
    return math.degrees(math.atan2(ry - ly, rx - lx))


def mouth_ratio(top_lip, bottom_lip):
    """Celah bibir dalam (titik 62-66) dibagi lebar mulut (titik 48-54)."""
    width = _dist(top_lip[0], top_lip[6])
    if width < 1e-6:
        return None
    return _dist(top_lip[9], bottom_lip[9]) / width


def measure_from_landmarks(lm):
    """Ekstrak {'ear', 'turn', 'nod', 'tilt', 'mouth'} dari dict landmark wajah, atau None."""
    try:
        m = {
            "ear": (eye_aspect_ratio(lm["left_eye"]) + eye_aspect_ratio(lm["right_eye"])) / 2.0,
            "turn": yaw_ratio(lm["chin"], lm["nose_tip"]),
            "nod": pitch_ratio(lm["left_eye"], lm["right_eye"], lm["nose_tip"], lm["chin"]),
            "tilt": roll_degrees(lm["left_eye"], lm["right_eye"]),
            "mouth": mouth_ratio(lm["top_lip"], lm["bottom_lip"]),
        }
    except (KeyError, IndexError, TypeError, ZeroDivisionError):
        return None
    return None if None in m.values() else m


class MotionCheck:
    """
    Liveness pasif per sesi Face ID: tanpa instruksi, lolos jika wajah menunjukkan
    gerakan alami sebelum timeout: kedipan, atau perubahan salah satu metrik di
    `deltas` (mis. turn / nod / mouth / tilt) dari posisi diam.
    """

    def __init__(
        self,
        name: str,
        box,
        now: float,
        deltas: dict,
        timeout: float = 10.0,
        calib_frames: int = 6,
        min_base_ear: float = 0.15,
        blink_drop: float = 0.70,
        blink_min_frames: int = 2,
        motion_min_frames: int = 2,
    ):
        self.name = name
        self.box = tuple(box)
        self.started = now
        self.timeout = timeout
        self.deltas = dict(deltas)

        self.calib_frames = calib_frames
        self.min_base_ear = min_base_ear
        self.blink_drop = blink_drop
        self.blink_min_frames = blink_min_frames
        self.motion_min_frames = motion_min_frames

        self.status = LV_RUNNING
        self.fail_reason = ""
        self.passed_by = ""
        self.lost_since = None
        self.last_metrics = None
        self.base = None
        self._calib = []
        self._closed = 0
        self._hits = {k: 0 for k in self.deltas}

    @property
    def calibrating(self) -> bool:
        return self.base is None

    def time_left(self, now: float) -> float:
        return max(0.0, self.timeout - (now - self.started))

    def note_lost(self, now: float) -> float:
        if self.lost_since is None:
            self.lost_since = now
        return now - self.lost_since

    def note_seen(self, box) -> None:
        self.lost_since = None
        self.box = tuple(box)

    def _fail(self, reason: str) -> str:
        self.status = LV_FAILED
        self.fail_reason = reason
        return self.status

    def _reset_counters(self) -> None:
        self._closed = 0
        self._hits = {k: 0 for k in self.deltas}

    def update(self, metrics, now: float) -> str:
        if self.status != LV_RUNNING:
            return self.status
        if now - self.started > self.timeout:
            return self._fail("no_motion")

        self.last_metrics = metrics
        if metrics is None:
            self._reset_counters()
            return self.status

        if self.base is None:
            self._calib.append(metrics)
            if len(self._calib) >= self.calib_frames:
                if statistics.median(m["ear"] for m in self._calib) < self.min_base_ear:
                    self._calib.clear()
                else:
                    self.base = {
                        k: statistics.median(m[k] for m in self._calib) for k in metrics
                    }
            return self.status

        moved = self._moved(metrics)
        if self._blink(metrics["ear"]):
            self.passed_by = "blink"
        elif moved:
            self.passed_by = moved
        else:
            return self.status
        self.status = LV_PASSED
        return self.status

    def _blink(self, ear: float) -> bool:
        if ear < self.base["ear"] * self.blink_drop:
            self._closed += 1
            return False
        blinked = self._closed >= self.blink_min_frames
        self._closed = 0
        return blinked

    def _moved(self, metrics) -> str:
        """Nama gerakan pertama yang bertahan motion_min_frames frame, atau ''."""
        moved = ""
        for k, delta in self.deltas.items():
            if abs(metrics[k] - self.base[k]) >= delta:
                self._hits[k] += 1
                if not moved and self._hits[k] >= self.motion_min_frames:
                    moved = k
            else:
                self._hits[k] = 0
        return moved


# ==========================================
# RELAY SOLENOID (GPIO Raspberry Pi langsung)
# ==========================================
try:
    relay_pintu = OutputDevice(GPIO_RELAY_PIN, active_high=False, initial_value=False)
    print(f"[SUCCESS] ✅ Relay solenoid siap di GPIO {GPIO_RELAY_PIN}.")
except Exception as e:
    print(f"[ERROR] Gagal inisialisasi relay GPIO: {e}")
    relay_pintu = None

relay_lock = threading.Lock()

# ==========================================
# FIREBASE
# ==========================================
db_conn = initialize_firebase()
ref_logs = db_conn.reference("logs")
ref_queue = db_conn.reference("registration_queue")
ref_commands = db_conn.reference("door_commands")
ref_health = db_conn.reference("system_health")
ref_tokens = db_conn.reference("guest_tokens")
ref_door_status = db_conn.reference("door_status")  # hanya Pi yang menulis: "Unlocked" / "Closed"

# ==========================================
# STATE GLOBAL
# ==========================================
known_face_encodings = []
known_face_names = []
known_lock = threading.Lock()
registration_q = queue.Queue()
remote_open_ts = 0.0
remote_open_by = "Admin"  # requestedBy dari perintah OPEN terakhir
liveness_enabled = LIVENESS_ENABLED  # diperbarui oleh listener LIVENESS_SETTING_PATH


def add_known_face(name: str, enc) -> None:
    """Tambah / ganti encoding wajah secara thread-safe."""
    with known_lock:
        if name in known_face_names:
            known_face_encodings[known_face_names.index(name)] = enc
        else:
            known_face_encodings.append(enc)
            known_face_names.append(name)


# ==========================================
# SANITASI NAMA REGISTRASI
# ==========================================
_NAME_RE = re.compile(r"[^A-Za-z0-9 _-]")


def sanitize_name(raw) -> str:
    """Bersihkan dan normalisasi nama pengguna untuk penyimpanan lokal."""
    name = _NAME_RE.sub("", str(raw)).strip()[:MAX_NAME_LEN].strip()
    return name.upper()


# ==========================================
# FIREBASE LISTENERS
# ==========================================
def proses_data_wajah(key, val):
    if isinstance(val, dict) and "name" in val and "image_base64" in val:
        registration_q.put((key, val["name"], val["image_base64"]))
        print(f"\n[CLOUD] 📥 Wajah baru diterima (antre): {val['name']!r}")


def handle_new_registration(event):
    if event.data is None:
        return
    if event.path == "/":
        if isinstance(event.data, dict):
            for key, val in event.data.items():
                proses_data_wajah(key, val)
    else:
        proses_data_wajah(event.path.lstrip("/"), event.data)


def handle_liveness_setting(event):
    """Toggle liveness dari webapp. Nilai kosong -> pakai default LIVENESS_ENABLED."""
    global liveness_enabled
    liveness_enabled = LIVENESS_ENABLED if event.data is None else event.data is True
    print(f"[CLOUD] ⚙️  Liveness {'AKTIF' if liveness_enabled else 'NONAKTIF'}.")


def _command_timestamp_too_old(val: dict) -> bool:
    for field in ("timestamp", "requestedAt", "createdAt"):
        raw = val.get(field)
        if raw is None:
            continue
        try:
            if isinstance(raw, (int, float)):
                ts = raw / 1000.0 if raw > 1e11 else float(raw)
            else:
                ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
            return (time.time() - ts) > COMMAND_MAX_AGE
        except (ValueError, OSError):
            continue
    return False


def handle_door_commands(event):
    if event.data is None:
        return

    def proses(key, val, stale):
        global remote_open_ts, remote_open_by
        if not (isinstance(val, dict) and val.get("command") == "OPEN"):
            return
        admin = val.get("requestedBy", "Admin")
        try:
            ref_commands.child(key).delete()
        except Exception as e:
            print(f"[WARNING] Gagal menghapus perintah {key}: {e}")
        if stale or _command_timestamp_too_old(val):
            print(f"\n[CLOUD] ⏭️  Perintah BUKA lama dari {admin} diabaikan (kedaluwarsa).")
            return
        print(f"\n[CLOUD] 🔓 Perintah BUKA dari: {admin}")
        remote_open_by = str(admin)[:MAX_NAME_LEN * 2]
        remote_open_ts = time.time()

    # path "/" = snapshot saat (re)connect, bukan perintah baru: perintah yang dibuat
    # selagi Pi offline dibuang, jangan sampai pintu terbuka sendiri saat koneksi pulih.
    if event.path == "/":
        if isinstance(event.data, dict):
            for key, val in event.data.items():
                proses(key, val, stale=True)
    else:
        proses(event.path.lstrip("/"), event.data, stale=False)


# ==========================================
# QR TOKEN: CLAIM -> OPEN -> CONFIRM
# ==========================================
STATUS_MESSAGES = {
    "used": "sudah pernah digunakan (one-time pass)",
    "expired": "sudah kedaluwarsa",
    "revoked": "telah dicabut oleh admin",
}


class _TxnAbort(Exception):
    pass


class _TokenExpired(_TxnAbort):
    pass


def _txn(ref, fn):
    try:
        return True, ref.transaction(fn)
    except _TxnAbort as e:
        return False, e


def expire_token_if_active(firebase_key: str) -> bool:
    def _expire(cur):
        if not isinstance(cur, dict) or cur.get("status") != "active":
            raise _TxnAbort("bukan active")
        cur["status"] = "expired"
        return cur

    ok, _ = _txn(ref_tokens.child(firebase_key), _expire)
    return ok


def claim_qr_token(token_id: str):
    """Klaim token secara atomik (active -> used)."""
    try:
        found = ref_tokens.order_by_child("token").equal_to(token_id).get()
        if not found:
            print(f"[QR] ❌ Token '{token_id}' tidak ditemukan.")
            return False, "", None

        firebase_key = next(iter(found))
        claim_id = uuid.uuid4().hex

        def _claim(cur):
            if not isinstance(cur, dict):
                raise _TxnAbort("data token tidak valid")
            status = cur.get("status", "")
            if status != "active":
                raise _TxnAbort(STATUS_MESSAGES.get(status, f"tidak valid (status: {status})"))
            raw_exp = cur.get("expiresAt", "")
            if raw_exp:
                exp = parse_iso(raw_exp)
                if exp is None:
                    raise _TxnAbort(f"format expiresAt tidak dikenali: {raw_exp}")
                if utcnow() > exp:
                    raise _TokenExpired("sudah kedaluwarsa")
            cur["status"] = "used"
            cur["usedAt"] = utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")
            cur["claimId"] = claim_id
            return cur

        ok, res = _txn(ref_tokens.child(firebase_key), _claim)
        if not ok:
            print(f"[QR] ❌ Token '{token_id}' {res}.")
            if isinstance(res, _TokenExpired):
                expire_token_if_active(firebase_key)
            return False, "", None

        guest_name = res.get("guestName", "Guest")
        print(f"[QR] ✅ Token valid! Tamu: {guest_name} (oleh: {res.get('createdBy', '?')})")
        return True, guest_name, (firebase_key, claim_id)

    except Exception as e:
        print(f"[QR] ❌ Gagal validasi token: {e}")
        return False, "", None


def finalize_token(claim) -> None:
    key, _ = claim
    try:
        ref_tokens.child(key).child("claimId").delete()
    except Exception as e:
        print(f"[WARNING] Gagal finalisasi token: {e}")


def release_token(claim) -> None:
    key, claim_id = claim

    def _release(cur):
        if (
            not isinstance(cur, dict)
            or cur.get("claimId") != claim_id
            or cur.get("status") != "used"
        ):
            raise _TxnAbort("bukan klaim kita")
        cur["status"] = "active"
        cur.pop("usedAt", None)
        cur.pop("claimId", None)
        return cur

    try:
        ok, _ = _txn(ref_tokens.child(key), _release)
        print(
            "[QR] ↩️  Token dikembalikan ke 'active' (pintu tidak terbuka)."
            if ok
            else "[QR] ⚠️  Rollback token dilewati (status sudah berubah)."
        )
    except Exception as e:
        print(f"[ERROR] Gagal rollback token: {e}")


# ==========================================
# BACKGROUND WORKERS & LOGGING
# ==========================================
def auto_expire_tokens():
    while True:
        try:
            now = utcnow()
            active = ref_tokens.order_by_child("status").equal_to("active").get()
            count = 0
            for fb_key, data in (active or {}).items():
                exp = parse_iso(data.get("expiresAt", ""))
                if exp and now > exp and expire_token_if_active(fb_key):
                    print(f"[AUTO-EXPIRE] ⏰ {data.get('token', '?')} ({data.get('guestName', '?')}) kedaluwarsa.")
                    count += 1
            if count:
                print(f"[AUTO-EXPIRE] ✅ {count} token diperbarui.")
        except Exception as e:
            print(f"[AUTO-EXPIRE] ⚠️ {e}")
        time.sleep(AUTO_EXPIRE_INTERVAL)


threading.Thread(target=auto_expire_tokens, daemon=True).start()
print(f"[INFO] ⏰ Auto-expire aktif (interval: {AUTO_EXPIRE_INTERVAL}s).")

qr_request_q = queue.Queue(maxsize=1)
qr_result_q = queue.Queue()


def qr_worker():
    while True:
        token, bbox = qr_request_q.get()
        try:
            ok, name, claim = claim_qr_token(token)
        except Exception as e:
            print(f"[QR] ❌ Worker error: {e}")
            ok, name, claim = False, "", None
        qr_result_q.put((ok, name, claim, bbox))


threading.Thread(target=qr_worker, daemon=True).start()


def registration_worker():
    os.makedirs(REG_DIR, exist_ok=True)
    reg_root = os.path.abspath(REG_DIR)
    while True:
        key, raw_name, b64 = registration_q.get()
        tmp_path = None
        try:
            safe = sanitize_name(raw_name)
            if not safe:
                print(f"[WARNING] ⚠️  Nama registrasi tidak valid ({raw_name!r}) — ditolak.")
                continue
            if not isinstance(b64, str) or len(b64) > MAX_IMAGE_B64:
                print(f"[WARNING] ⚠️  Gambar untuk {safe} kosong/terlalu besar — ditolak.")
                continue

            final_path = os.path.join(REG_DIR, f"{safe}.jpg")
            tmp_path = final_path + ".part"
            if not os.path.abspath(final_path).startswith(reg_root + os.sep):
                print(f"[WARNING] ⚠️  Path tidak aman ({safe}) — ditolak.")
                tmp_path = None
                continue

            print(f"[SYSTEM] ⚙️  Memproses wajah baru: {safe}...")
            if "," in b64:
                b64 = b64.split(",", 1)[1]
            with open(tmp_path, "wb") as fh:
                fh.write(base64.b64decode(b64))

            img_baru = face_recognition.load_image_file(tmp_path)
            enc_baru = face_recognition.face_encodings(img_baru, model="small")
            if enc_baru:
                os.replace(tmp_path, final_path)
                tmp_path = None
                add_known_face(safe, enc_baru[0])
                print(f"[SUCCESS] ✅ Wajah {safe} siap!")
            else:
                print(f"[WARNING] ⚠️  Wajah tidak terdeteksi pada foto {safe}.")
        except Exception as e:
            print(f"[ERROR] Gagal memproses gambar: {e}")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            try:
                ref_queue.child(key).delete()
                print("[CLOUD] 🧹 Antrean registrasi dibersihkan.")
            except Exception as e:
                print(f"[WARNING] Gagal membersihkan antrean {key}: {e}")


threading.Thread(target=registration_worker, daemon=True).start()


pending_lock = threading.Lock()


def push_log_async(payload: dict):
    def _push():
        try:
            ref_logs.push(payload)
        except Exception as e:
            print(f"[WARNING] Log belum terkirim ({e}), disimpan lokal untuk dikirim ulang.")
            with pending_lock, open(PENDING_LOGS, "a", encoding="utf-8") as f:
                f.write(json.dumps(payload) + "\n")

    threading.Thread(target=_push, daemon=True).start()


def flush_pending_logs() -> None:
    """Kirim ulang log offline. Berhenti di kegagalan pertama; sisanya tetap disimpan."""
    with pending_lock:
        if not os.path.exists(PENDING_LOGS):
            return
        with open(PENDING_LOGS, encoding="utf-8") as f:
            lines = [ln for ln in f if ln.strip()]
        sent = 0
        try:
            for ln in lines:
                try:
                    payload = json.loads(ln)
                except ValueError:
                    print("[WARNING] Baris log offline rusak dilewati.")  # mis. listrik mati saat menulis
                else:
                    ref_logs.push(payload)
                sent += 1
        except Exception as e:
            print(f"[WARNING] Kirim ulang log offline terhenti: {e}")
        rest = lines[sent:]
        if rest:
            with open(PENDING_LOGS + ".tmp", "w", encoding="utf-8") as f:
                f.writelines(rest)
            os.replace(PENDING_LOGS + ".tmp", PENDING_LOGS)
        else:
            os.remove(PENDING_LOGS)
        if sent:
            print(f"[CLOUD] 📤 {sent} log offline terkirim ke Firebase.")


def set_door_status_async(status: str):
    def _set():
        try:
            ref_door_status.set(status)
        except Exception as e:
            print(f"[ERROR] Gagal update door_status: {e}")

    threading.Thread(target=_set, daemon=True).start()


set_door_status_async("Closed")  # status awal: relay mati saat program mulai


def open_door_async(nama: str, metode: str, snapshot: str, claim=None):
    def _run():
        if not relay_lock.acquire(blocking=False):
            print("[WARNING] ⚠️  Relay masih aktif — permintaan diabaikan.")
            if claim:
                release_token(claim)
            return
        opened = False
        try:
            if relay_pintu is None:
                print("[FAILED] ❌ Relay tidak tersedia. Akses TIDAK dicatat.")
            else:
                try:
                    relay_pintu.on()
                    opened = True
                    set_door_status_async("Unlocked")
                except Exception as e:
                    print(f"[ERROR] Gagal mengontrol relay: {e}")

            if opened:
                print("[SUCCESS] 🔓 Pintu terbuka! Log dikirim ke Cloud.")
                push_log_async({
                    "name": nama,
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "method": metode,
                    "snapshot": snapshot,
                })
                if claim:
                    threading.Thread(target=finalize_token, args=(claim,), daemon=True).start()
                time.sleep(RELAY_HOLD_TIME)
            elif claim:
                release_token(claim)
        finally:
            try:
                if relay_pintu is not None:
                    relay_pintu.off()
            except Exception as e:
                print(f"[ERROR] Gagal mematikan relay: {e}")
            if opened:
                set_door_status_async("Closed")
            relay_lock.release()

    threading.Thread(target=_run, daemon=True).start()


# ==========================================
# QR SCANNER & FACE UTILS
# ==========================================
_last_qr_token = None
_last_qr_time = 0.0


def scan_qr_from_frame(frame) -> tuple[str | None, tuple | None]:
    global _last_qr_token, _last_qr_time
    if not QR_ENABLED:
        return None, None

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    for obj in pyzbar.decode(gray, symbols=[pyzbar.ZBarSymbol.QRCODE]):
        if obj.type != "QRCODE":
            continue
        token_id = obj.data.decode("utf-8").strip()
        now = time.time()
        if token_id == _last_qr_token and (now - _last_qr_time) < QR_RESCAN_COOLDOWN:
            return None, None
        _last_qr_token = token_id
        _last_qr_time = now
        pts = obj.polygon
        bbox = (
            cv2.boundingRect(np.array([(p.x, p.y) for p in pts], np.int32))
            if len(pts) == 4
            else None
        )
        return token_id, bbox

    return None, None


def get_base64_face(img, y1, x2, y2, x1, size: int = 100) -> str:
    try:
        pad = 20
        h, w = img.shape[:2]
        crop = img[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)]
        _, buf = cv2.imencode(
            ".jpg", cv2.resize(crop, (size, size)), [cv2.IMWRITE_JPEG_QUALITY, 80]
        )
        return "data:image/jpeg;base64," + base64.b64encode(buf).decode()
    except Exception as e:
        print(f"[WARNING] Gagal crop wajah: {e}")
        return ""


def get_base64_frame(img, width: int = 200, height: int = 150) -> str:
    _, buf = cv2.imencode(
        ".jpg", cv2.resize(img, (width, height)), [cv2.IMWRITE_JPEG_QUALITY, 70]
    )
    return "data:image/jpeg;base64," + base64.b64encode(buf).decode()


def _iou(a, b) -> float:
    iw = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    ih = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = iw * ih
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def match_name(enc) -> str:
    with known_lock:
        enc_snap, name_snap = list(known_face_encodings), list(known_face_names)
    if not enc_snap:
        return "UNKNOWN"
    d = face_recognition.face_distance(enc_snap, enc)
    best = int(np.argmin(d))
    return name_snap[best] if d[best] <= TOLERANCE else "UNKNOWN"


def track_faces(tracks, rgb, f, now):
    """
    Deteksi wajah (murah) tiap kali, encoding (~1.7 s di Pi) hanya bila perlu: wajah baru,
    UNKNOWN, atau nama yang terakhir dicek lebih dari RECOG_REFRESH detik lalu. Wajah dikenali
    sebagai orang yang sama lewat kotak yang tumpang tindih (TRACK_MIN_IOU) dengan deteksi
    sebelumnya. Kembalikan list track baru: {"box": (x1, y1, x2, y2), "name", "at"}.
    """
    free = list(tracks)
    kept, need = [], []
    for loc in face_recognition.face_locations(rgb, number_of_times_to_upsample=0):
        t, r, b, l = loc
        box = (int(l * f), int(t * f), int(r * f), int(b * f))
        prev = max(free, key=lambda tr: _iou(box, tr["box"]), default=None)
        if prev is not None and _iou(box, prev["box"]) >= TRACK_MIN_IOU:
            free.remove(prev)
            if prev["name"] != "UNKNOWN" and now - prev["at"] < RECOG_REFRESH:
                kept.append({"box": box, "name": prev["name"], "at": prev["at"]})
                continue
        need.append((loc, box))
    if need:
        encs = face_recognition.face_encodings(rgb, [loc for loc, _ in need], model="small")
        for enc, (_, box) in zip(encs, need):
            kept.append({"box": box, "name": match_name(enc), "at": now})
    return kept


class Perf:
    """Ukur waktu per tahap loop utama; cetak ringkasan [PERF] tiap PERF_LOG_EVERY detik."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.stages, self.modes, self.max_frame = {}, {}, 0.0
        self.since = time.monotonic()

    def start(self):
        self.t = self.frame_t = time.perf_counter()

    def lap(self, stage):
        now = time.perf_counter()
        self.stages[stage] = self.stages.get(stage, 0.0) + now - self.t
        self.t = now

    def end(self, mode):
        dt = time.perf_counter() - self.frame_t
        n, tot = self.modes.get(mode, (0, 0.0))
        self.modes[mode] = (n + 1, tot + dt)
        self.max_frame = max(self.max_frame, dt)
        elapsed = time.monotonic() - self.since
        if PERF_LOG_EVERY and elapsed >= PERF_LOG_EVERY:
            frames = sum(n for n, _ in self.modes.values())
            parts = " ".join(f"{k} {v / frames * 1000:.0f}" for k, v in self.stages.items())
            modes = " ".join(f"{m} {n}x{t / n * 1000:.0f}ms" for m, (n, t) in self.modes.items())
            print(
                f"[PERF] {frames / elapsed:.1f} fps | ms/frame: {parts} | {modes} "
                f"| max {self.max_frame * 1000:.0f}ms"
            )
            self.reset()


def detect_input(img):
    """Frame diperkecil ke DETECT_WIDTH (RGB) + faktor untuk mengembalikan koordinat ke frame asli."""
    f = img.shape[1] / DETECT_WIDTH
    small = cv2.resize(img, (DETECT_WIDTH, max(1, round(img.shape[0] / f))))
    rgb = np.ascontiguousarray(cv2.cvtColor(small, cv2.COLOR_BGR2RGB)[:, :, :3], dtype=np.uint8)
    return rgb, f


def measure_face(img, box):
    h, w = img.shape[:2]
    x1, y1, x2, y2 = box
    m = int(0.25 * max(x2 - x1, y2 - y1))
    cx1, cy1 = max(0, x1 - m), max(0, y1 - m)
    cx2, cy2 = min(w, x2 + m), min(h, y2 + m)
    crop = img[cy1:cy2, cx1:cx2]
    if crop.size == 0:
        return None
    rgb = np.ascontiguousarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB), dtype=np.uint8)
    loc = (
        max(0, y1 - cy1),
        min(cx2 - cx1, x2 - cx1),
        min(cy2 - cy1, y2 - cy1),
        max(0, x1 - cx1),
    )
    lms = face_recognition.face_landmarks(rgb, [loc])
    return measure_from_landmarks(lms[0]) if lms else None


def draw_liveness_overlay(img, ch: MotionCheck, now: float) -> None:
    x1, y1, x2, y2 = ch.box
    cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 255), 2)
    state = "calibrating" if ch.calibrating else "checking motion"
    cv2.putText(
        img,
        f"LIVENESS: {state}",
        (10, 105),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.8,
        (0, 255, 255),
        2,
    )
    cv2.putText(
        img,
        f"{ch.time_left(now):.1f}s",
        (10, 135),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.7,
        (0, 255, 255),
        2,
    )
    if LIVENESS_DEBUG and ch.last_metrics:
        # nilai sekarang / posisi diam, per metrik (untuk menyetel LIVENESS_*_DELTA)
        text = " ".join(
            f"{k}={v:.2f}/{ch.base[k]:.2f}" if ch.base else f"{k}={v:.2f}"
            for k, v in ch.last_metrics.items()
        )
        cv2.putText(
            img,
            text,
            (10, 160),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (200, 200, 200),
            1,
        )


def process_liveness(img, ch: MotionCheck) -> str:
    """Kembalikan 'running' | 'passed' | 'failed' | 'aborted'."""
    now = time.time()
    rgb, f = detect_input(img)

    best, best_iou = None, 0.0
    for (t, r, b, l) in face_recognition.face_locations(rgb, number_of_times_to_upsample=0):
        box = (int(l * f), int(t * f), int(r * f), int(b * f))
        iou_val = _iou(box, ch.box)
        if iou_val > best_iou:
            best, best_iou = box, iou_val

    if best is None or best_iou < LIVENESS_MIN_IOU:
        if ch.note_lost(now) > LIVENESS_LOST_TIMEOUT:
            return "aborted"
        status = ch.update(None, now)
        draw_liveness_overlay(img, ch, now)
        return "failed" if status == LV_FAILED else "running"

    ch.note_seen(best)
    metrics = measure_face(img, best)
    status = ch.update(metrics, now)
    draw_liveness_overlay(img, ch, now)

    # Identitas hanya dicek sekali di awal (face recognition sebelum sesi dimulai); wajah
    # dilacak lewat kotak yang tumpang tindih, jadi gerakan alami langsung membuka pintu.
    if status == LV_PASSED:
        return "passed"
    return "failed" if status == LV_FAILED else "running"


def load_faces_from_local() -> None:
    print(f"[INFO] Membaca wajah dari '{REG_DIR}/'...")
    os.makedirs(REG_DIR, exist_ok=True)
    for fn in os.listdir(REG_DIR):
        if not fn.lower().endswith((".jpg", ".png")):
            continue
        img = face_recognition.load_image_file(os.path.join(REG_DIR, fn))
        encs = face_recognition.face_encodings(img, model="small")
        if encs:
            name = fn.split(".")[0].upper()
            add_known_face(name, encs[0])
            print(f"[SUCCESS] Wajah '{name}' dipelajari.")


load_faces_from_local()


# ==========================================
# KAMERA & HEALTH LOOP
# ==========================================
cap = None
listeners = {}  # path -> ListenerRegistration aktif, dikelola cloud_loop


def close_listener(reg) -> None:
    try:
        reg.close()
    except Exception as e:
        print(f"[ERROR] Gagal menutup listener Firebase: {e}")


def cleanup():
    # Sinyal kedua tidak boleh memotong cleanup
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # 1. Relay dulu: tunggu thread buka pintu yang sedang jalan selesai (ia mematikan relay
    #    sendiri), lalu tahan lock agar tidak ada pembukaan baru, matikan & rilis.
    relay_lock.acquire(timeout=RELAY_HOLD_TIME + 2)
    if relay_pintu is not None:
        try:
            relay_pintu.off()
            relay_pintu.close()
            print("[INFO] Relay GPIO dimatikan dan dirilis.")
        except Exception as e:
            print(f"[ERROR] Gagal mematikan relay saat keluar: {e}")
    if cap is not None:
        cap.release()
    if SHOW_WINDOW:
        cv2.destroyAllWindows()
    for reg in list(listeners.values()):
        close_listener(reg)
    print("[SYSTEM] Program dihentikan. Sampai jumpa!")


def open_camera():
    """Cari /dev/video0..3 yang benar-benar memberi gambar; kembalikan VideoCapture atau None."""
    for i in range(4):
        temp_cap = cv2.VideoCapture(i, cv2.CAP_V4L2)
        if temp_cap.isOpened():
            temp_cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAMERA_WIDTH)
            temp_cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAMERA_HEIGHT)
            ret, _ = temp_cap.read()
            if ret:
                temp_cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                w = int(temp_cap.get(cv2.CAP_PROP_FRAME_WIDTH))
                h = int(temp_cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                print(f"[SUCCESS] Kamera aktif di /dev/video{i} ({w}x{h})!")
                return temp_cap
        temp_cap.release()
    return None


def wait_for_camera(timeout: float):
    """Coba open_camera() tiap detik sampai berhasil atau timeout (tanpa restart program)."""
    deadline = time.monotonic() + timeout
    while True:
        found = open_camera()
        if found is not None or time.monotonic() >= deadline:
            return found
        time.sleep(1)


try:
    print("[INFO] Mencari alamat kamera yang valid...")
    cap = wait_for_camera(CAMERA_RETRY_TIME)
    if cap is None:
        print("[ERROR] Tidak ada satupun kamera yang memberikan gambar. Periksa kabel USB!")
        sys.exit(1)

    print("[INFO] Sistem AI siap. Menunggu wajah atau QR Code...")


    LISTEN = {
        "registration_queue": handle_new_registration,
        "door_commands": handle_door_commands,
        LIVENESS_SETTING_PATH: handle_liveness_setting,
    }

    def cloud_loop():
        """Health ping + jaga listener + kirim ulang log offline.
        Tanpa internet, Face ID tetap jalan (QR & remote menolak). Saat online lagi,
        semua listener disambung ulang: koneksi lama bisa 'menggantung' tanpa error."""
        # ponytail: putus-sambung lebih singkat dari HEALTH_PING_INTERVAL tidak terdeteksi;
        # tambahkan timeout baca SSE jika listener terbukti macet setelah blip singkat.
        online = None  # None = belum pernah dicek
        while True:
            try:
                ref_health.set({
                    "last_seen": int(time.time() * 1000),
                    "camera_active": cap is not None and cap.isOpened(),
                    "relay_active": relay_pintu is not None,
                    "qr_enabled": QR_ENABLED,
                })
                if not online:
                    print("[CLOUD] 🌐 Terhubung ke Firebase.")
                    for path in list(listeners):
                        reg = listeners.pop(path)
                        threading.Thread(target=close_listener, args=(reg,), daemon=True).start()
                online = True
            except Exception as e:
                if online is not False:
                    print(f"[WARNING] 📴 Offline ({e}). Face ID tetap jalan; QR & remote nonaktif.")
                online = False

            if online:
                for path, callback in LISTEN.items():
                    reg = listeners.get(path)
                    if reg is None or not reg._thread.is_alive():
                        try:
                            listeners[path] = db_conn.reference(path).listen(callback)
                        except Exception as e:
                            print(f"[WARNING] Listener {path} gagal tersambung: {e}")
                flush_pending_logs()
            time.sleep(HEALTH_PING_INTERVAL)


    threading.Thread(target=cloud_loop, daemon=True).start()


    # ==========================================
    # STATE LOOP UTAMA
    # ==========================================
    cooldown = False
    cooldown_time = 0.0
    face_timers = {}
    frame_counter = 0
    qr_feedback = None
    liveness_session = None
    liveness_fail_times = []
    face_locked_until = 0.0
    cached_face_data = []
    face_tracks = []  # wajah yang dilacak antar-deteksi (lihat track_faces)
    granted_seen = {}  # nama -> terakhir terlihat setelah diberi akses (belum pergi)
    perf = Perf()

    while True:
        perf.start()
        # 1. BACA FRAME
        success, img = cap.read()
        if not success:
            # Gangguan singkat (USB / daya): coba buka ulang di dalam program dulu, agar tidak
            # restart penuh (muat ulang model, GPIO dilepas -> relay bisa berbunyi).
            print("[WARNING] Gagal membaca frame kamera. Mencoba membuka ulang...")
            cap.release()
            cap = None
            cap = wait_for_camera(CAMERA_RETRY_TIME)
            if cap is None:
                print(f"[ERROR] Kamera tidak kembali dalam {CAMERA_RETRY_TIME}s. Keluar...")
                sys.exit(1)
            continue
        frame_counter += 1
        perf.lap("read")

        # 2. INISIALISASI BENDERA AKSES
        perintah_buka = False
        metode_akses = ""
        nama_akses = ""
        koordinat_wajah = None
        qr_claim = None

        # 3. KONDISI A: PERINTAH BUKA DARI WEB
        if remote_open_ts:
            if time.time() - remote_open_ts > REMOTE_PENDING_MAX:
                print("[CLOUD] ⏭️  Perintah BUKA remote kedaluwarsa saat menunggu cooldown.")
                remote_open_ts = 0.0
            elif not cooldown:
                perintah_buka = True
                metode_akses = "Remote Web Override"
                nama_akses = remote_open_by
                remote_open_ts = 0.0

        # 4. KONDISI B: QR CODE
        try:
            ok, g_name, claim, bbox = qr_result_q.get_nowait()
        except queue.Empty:
            pass
        else:
            if ok and (cooldown or perintah_buka):
                print("[QR] ⚠️  Pintu sedang sibuk — klaim dibatalkan, silakan scan ulang.")
                threading.Thread(target=release_token, args=(claim,), daemon=True).start()
                qr_feedback = (bbox, "PINTU SIBUK", (0, 165, 255), time.time() + 2)
            elif ok:
                perintah_buka = True
                metode_akses = "QR Guest Pass"
                nama_akses = g_name
                qr_claim = claim
                qr_feedback = (bbox, f"VALID: {g_name}", (0, 255, 0), time.time() + 2)
            else:
                qr_feedback = (bbox, "AKSES DITOLAK", (0, 0, 255), time.time() + 2)

        if (
            not perintah_buka
            and not cooldown
            and QR_ENABLED
            and liveness_session is None  # tidak ada yang scan QR di tengah cek gerakan
            and frame_counter % QR_SCAN_EVERY == 0
        ):
            qr_token, qr_bbox = scan_qr_from_frame(img)
            if qr_token:
                print(f"\n[QR] 🔍 QR terdeteksi: '{qr_token}'")
                try:
                    qr_request_q.put_nowait((qr_token, qr_bbox))
                    qr_feedback = (qr_bbox, "Memvalidasi...", (255, 165, 0), time.time() + 10)
                except queue.Full:
                    print("[QR] ⏳ Masih memvalidasi QR sebelumnya, scan ulang sebentar lagi.")

        if qr_feedback and qr_feedback[0] and time.time() < qr_feedback[3]:
            x, y, w, h = qr_feedback[0]
            cv2.rectangle(img, (x, y), (x + w, y + h), qr_feedback[2], 3)
            cv2.putText(
                img,
                qr_feedback[1],
                (x, max(15, y - 10)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                qr_feedback[2],
                2,
            )

        perf.lap("qr")
        perf_mode = "liveness" if liveness_session is not None else "idle"

        # 5a. LIVENESS (CEK GERAKAN) — diproses setiap frame saat aktif
        if liveness_session is not None and (cooldown or perintah_buka):
            print("[LIVENESS] ⏹️  Cek gerakan dibatalkan (pintu sedang dipakai metode lain).")
            liveness_session = None
            face_timers.clear()

        if liveness_session is not None:
            outcome = process_liveness(img, liveness_session)
            if outcome == "passed":
                print(
                    f"[LIVENESS] ✅ Lolos ({liveness_session.passed_by}): {liveness_session.name}"
                )
                perintah_buka = True
                metode_akses = "Face ID + Liveness"
                nama_akses = liveness_session.name
                x1, y1, x2, y2 = liveness_session.box
                koordinat_wajah = (y1, x2, y2, x1)
                liveness_session = None
                face_timers.clear()
            elif outcome == "failed":
                tnow = time.time()
                x1, y1, x2, y2 = liveness_session.box
                print(
                    f"\n[LIVENESS] 🚨 GAGAL ({liveness_session.fail_reason}) — "
                    f"kemungkinan spoofing atas: {liveness_session.name}"
                )
                push_log_async({
                    "name": liveness_session.name,
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "method": "Liveness Failed",
                    "reason": liveness_session.fail_reason,
                    "snapshot": get_base64_face(img, y1, x2, y2, x1),
                })
                cooldown = True
                cooldown_time = tnow
                liveness_fail_times.append(tnow)
                liveness_fail_times[:] = [
                    t for t in liveness_fail_times if tnow - t <= LIVENESS_LOCK_WINDOW
                ]
                if len(liveness_fail_times) >= LIVENESS_MAX_FAILS:
                    face_locked_until = tnow + LIVENESS_LOCK_DURATION
                    liveness_fail_times.clear()
                    print(
                        f"[LIVENESS] 🔒 Face ID dikunci {LIVENESS_LOCK_DURATION}s "
                        "(terlalu banyak kegagalan). QR & remote tetap aktif."
                    )
                    push_log_async({
                        "name": "SYSTEM",
                        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "method": "Face Unlock Locked",
                        "reason": f"{LIVENESS_MAX_FAILS} liveness failures",
                        "snapshot": "",
                    })
                liveness_session = None
                face_timers.clear()
            elif outcome == "aborted":
                print("[LIVENESS] ⏹️  Wajah hilang — cek gerakan dibatalkan.")
                liveness_session = None
                face_timers.clear()

        perf.lap("liveness")

        # 5b. KONDISI C: FACE RECOGNITION
        if liveness_session is None and not perintah_buka and (frame_counter % FRAME_SKIP == 0):
            rgb, f = detect_input(img)
            face_tracks = track_faces(face_tracks, rgb, f, time.time())
            cached_face_data = [(t["name"], *t["box"]) for t in face_tracks]
            names_this_frame = [t["name"] for t in face_tracks]

            for n in [k for k in list(face_timers) if k not in names_this_frame]:
                face_timers.pop(n, None)

        perf.lap("recog")

        # 6. RENDER HASIL & KELOLA TIMER WAJAH
        # Orang yang baru diberi akses harus pergi dulu (tidak terlihat REARM_AWAY_TIME detik)
        # sebelum bisa membuka lagi; tanpa ini pintu terbuka berulang selama ia berdiri di depan kamera.
        tnow = time.time()
        for n in [k for k, t in granted_seen.items() if tnow - t > REARM_AWAY_TIME]:
            del granted_seen[n]

        names_in_frame = []
        for name, x1, y1, x2, y2 in (cached_face_data if liveness_session is None else []):
            names_in_frame.append(name)

            if name != "UNKNOWN":
                cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 0), 2)
                cv2.putText(
                    img, name, (x1, y1 - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2
                )
                if name in granted_seen:
                    granted_seen[name] = tnow
                    continue
                if name not in face_timers:
                    face_timers[name] = time.time()
                else:
                    elapsed = time.time() - face_timers[name]
                    cv2.putText(
                        img,
                        f"Auth: {elapsed:.1f}s / {HOLD_TIME}s",
                        (x1, y2 + 25),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.6,
                        (0, 255, 255),
                        2,
                    )
                    if (
                        elapsed >= HOLD_TIME
                        and not cooldown
                        and not perintah_buka
                        and liveness_session is None
                    ):
                        if not liveness_enabled:
                            perintah_buka = True
                            metode_akses = "Face ID"
                            nama_akses = name
                            koordinat_wajah = (y1, x2, y2, x1)
                        elif time.time() < face_locked_until:
                            cv2.putText(
                                img,
                                "FACE UNLOCK LOCKED - use QR",
                                (x1, y2 + 50),
                                cv2.FONT_HERSHEY_SIMPLEX,
                                0.6,
                                (0, 0, 255),
                                2,
                            )
                        else:
                            liveness_session = MotionCheck(
                                name=name,
                                box=(x1, y1, x2, y2),
                                now=time.time(),
                                timeout=LIVENESS_TIMEOUT,
                                calib_frames=LIVENESS_CALIB_FRAMES,
                                min_base_ear=LIVENESS_MIN_BASE_EAR,
                                blink_drop=LIVENESS_BLINK_DROP,
                                blink_min_frames=LIVENESS_BLINK_FRAMES,
                                motion_min_frames=LIVENESS_MOTION_FRAMES,
                                deltas=LIVENESS_DELTAS,
                            )
                            print(f"\n[LIVENESS] 👀 Cek gerakan alami untuk {name}...")
                            face_timers.pop(name, None)
            else:
                cv2.rectangle(img, (x1, y1), (x2, y2), (0, 0, 255), 2)
                cv2.putText(
                    img, "UNKNOWN", (x1, y1 - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 255), 2
                )
                if "UNKNOWN" not in face_timers:
                    face_timers["UNKNOWN"] = time.time()
                else:
                    elapsed = time.time() - face_timers["UNKNOWN"]
                    if elapsed >= INTRUDER_HOLD and not cooldown:
                        print("\n[WARNING] 🚨 Penyusup terdeteksi!")
                        push_log_async({
                            "name": "UNKNOWN",
                            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "method": "Intruder Alert",
                            "snapshot": get_base64_face(img, y1, x2, y2, x1),
                        })
                        cooldown = True
                        cooldown_time = time.time()
                        face_timers.pop("UNKNOWN", None)

        for n in [k for k in list(face_timers) if k not in names_in_frame]:
            face_timers.pop(n, None)

        # 7. EKSEKUSI AKSES
        if perintah_buka and not cooldown:
            print(f"\n[ACTION] Akses: {nama_akses} via {metode_akses}")
            if koordinat_wajah:
                y1, x2, y2, x1 = koordinat_wajah
                snapshot = get_base64_face(img, y1, x2, y2, x1)
            else:
                snapshot = get_base64_frame(img)
            open_door_async(nama_akses, metode_akses, snapshot, qr_claim)
            cooldown = True
            cooldown_time = time.time()
            face_timers.pop(nama_akses, None)
            if metode_akses.startswith("Face ID"):
                granted_seen[nama_akses] = cooldown_time
        elif perintah_buka and qr_claim:
            threading.Thread(target=release_token, args=(qr_claim,), daemon=True).start()

        # 8. COOLDOWN & HUD
        if cooldown and (time.time() - cooldown_time > COOLDOWN_DURATION):
            cooldown = False
            print("[SYSTEM] ✅ Siap memindai lagi.")

        mode_label = "Face ID + QR Pass" if QR_ENABLED else "Face ID"
        cv2.putText(
            img, f"MODE: {mode_label}", (10, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (200, 200, 200), 1
        )
        if cooldown:
            sisa = max(0, COOLDOWN_DURATION - (time.time() - cooldown_time))
            cv2.putText(
                img, f"COOLDOWN: {sisa:.1f}s", (10, 50), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 165, 255), 1
            )
        if time.time() < face_locked_until:
            cv2.putText(
                img,
                f"FACE UNLOCK LOCKED: {face_locked_until - time.time():.0f}s",
                (10, 75),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                (0, 0, 255),
                1,
            )

        perf.lap("hud")
        if SHOW_WINDOW:
            cv2.imshow("Smart Door Lock", img)
            if cv2.waitKey(1) & 0xFF == ord("q"):
                break
        perf.lap("show")
        perf.end(perf_mode)
finally:
    cleanup()
