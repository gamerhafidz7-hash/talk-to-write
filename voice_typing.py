import argparse
import ctypes
from ctypes import wintypes
from difflib import SequenceMatcher
import json
import logging
import os
import queue
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import wave
from collections import deque

import numpy as np
import pyperclip
import sounddevice as sd
from PIL import Image, ImageDraw
import pystray
from faster_whisper.vad import VadOptions, collect_chunks, get_speech_timestamps, get_vad_model

# =====================================================================
# KONFIGURASI UTAMA (v8: Silero VAD v6 + LocalAgreement-2 Live Stream)
# =====================================================================
BASE_DIR = r"d:\MY PROJECT\VoiceTyping"
LOG_PATH = os.path.join(BASE_DIR, "voice_typing.log")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
WORKER_SCRIPT = os.path.join(BASE_DIR, "whisper_worker.py")
WHISPER_CLI = r"C:\tools\whisper-cpp\whisper-cli.exe"
MODEL_PATH = r"C:\tools\whisper-models\ggml-large-v3-turbo-q5_0.bin"

WORKER_PORT = 38491
WORKER_IDLE_TIMEOUT = 300.0    # Tetap warm 5 menit, lalu 0 MB VRAM

SAMPLE_RATE = 16000
CHANNELS = 1
VAD_WINDOW_SAMPLES = 512       # 32 ms @ 16kHz (ukuran frame native Silero VAD v6)
VAD_CONTEXT_SAMPLES = 64

PRE_ROLL_FRAMES = 12           # ~384 ms lead-in sebelum suara terdeteksi
SPEECH_START_PROB = 0.38       # Probabilitas Silero untuk mulai segmen bicara
SPEECH_CONT_PROB = 0.24        # Probabilitas Silero untuk mempertahankan segmen bicara
PAUSE_FINALIZE_FRAMES = 20     # 20 * 32ms = 640 ms hening untuk menyelesaikan kalimat
MIN_SPEECH_FRAMES_FINAL = 4    # Minimal ~128 ms suara nyata untuk diproses saat Alt dilepas
MIN_SPEECH_FRAMES_LIVE = 12    # Minimal ~384 ms suara nyata sebelum live decode pertama
LIVE_STEP_INTERVAL_SEC = 0.85  # Interval live update LocalAgreement-2
LIVE_MIN_NEW_FRAMES = 7        # Minimal ~224 ms suara baru sejak live decode terakhir
MAX_UTTERANCE_SEC = 22.0       # Batas aman sebelum batas 30 detik Whisper
PAD_SILENCE_SECONDS = 0.20
MIN_HOLD_SECONDS = 0.18
LALT_HOLD_DELAY_SEC = 0.22

PROTECTED_CAPITAL_WORDS = {
    "Antigravity", "Windows", "PC", "Alt", "AI", "API", "ID", "EN",
    "WhatsApp", "CapCut", "Vulkan", "GPU", "CPU", "VRAM", "Python",
}

CUSTOM_REPLACEMENTS = (
    (re.compile(r"\banti\s*graffiti\b", re.IGNORECASE), "Antigravity"),
    (re.compile(r"\banti\s*gravitasi\b", re.IGNORECASE), "Antigravity"),
    (re.compile(r"\banti-gravity\b", re.IGNORECASE), "Antigravity"),
    (re.compile(r"\bvoice\s*typing\.log\b", re.IGNORECASE), "voice_typing.log"),
    (re.compile(r"\bALT\b"), "Alt"),
)

HALLUCINATION_EXACT = {
    "terima kasih.", "terima kasih", "terima kasih telah menonton.", "terima kasih telah menonton",
    "thank you.", "thank you", "thanks for watching.", "subtitles by", "amara.org",
    "selamat menonton.", "selamat menonton", "sampai jumpa di video berikutnya.",
    "mohon maaf lahir dan batin.", "halo, biasa.", "halo biasa.", "halo, biasa",
    "bersambung!", "bersambung", "bersamung!", "bersamung",
    "you", ".", "..", "..."
}

HALLUCINATION_PATTERNS = (
    re.compile(r"^(?:bersambung|bersamung)[!.?\s]*$", re.IGNORECASE),
    re.compile(r"^(?:terima kasih(?: telah menonton)?|thank you(?: for watching)?)[!.?\s]*$", re.IGNORECASE),
    re.compile(r"^(?:halo,?\s*biasa)[!.?\s]*$", re.IGNORECASE),
)

os.makedirs(BASE_DIR, exist_ok=True)
logging.basicConfig(
    filename=LOG_PATH,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    encoding="utf-8",
)

# =====================================================================
# WIN32 API DEFINITIONS (64-BIT SAFE)
# =====================================================================
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
gdi32 = ctypes.windll.gdi32

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105

WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E

VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_V = 0x56
VK_DUMMY = 0xE8

LLKHF_EXTENDED = 0x01
VTAI_EXTRA_INFO = 0x56544149

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008

HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

LRESULT = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", INPUT_UNION),
    ]


user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wintypes.LONG
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
user32.SetWindowLongW.restype = wintypes.LONG
gdi32.CreateRoundRectRgn.argtypes = [
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int
]
gdi32.CreateRoundRectRgn.restype = wintypes.HRGN
user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
user32.SetWindowRgn.restype = ctypes.c_int


def send_key_events(events):
    if not events:
        return 0
    arr = (INPUT * len(events))()
    for idx, (vk, is_keyup) in enumerate(events):
        arr[idx].type = INPUT_KEYBOARD
        arr[idx].union.ki.wVk = vk
        arr[idx].union.ki.wScan = 0
        arr[idx].union.ki.dwFlags = KEYEVENTF_KEYUP if is_keyup else 0
        arr[idx].union.ki.time = 0
        arr[idx].union.ki.dwExtraInfo = VTAI_EXTRA_INFO
    return user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


def ensure_single_instance():
    mutex = kernel32.CreateMutexW(None, False, "Global\\VoiceTypingAI_Alt_Mutex_v8")
    if kernel32.GetLastError() == 183:
        sys.exit(0)
    return mutex


def play_soft_chime(freq_hz: float, duration_sec: float = 0.045, volume: float = 0.08):
    def _play():
        try:
            sr = 24000
            t = np.linspace(0, duration_sec, int(sr * duration_sec), endpoint=False, dtype=np.float32)
            env = np.minimum(1.0, t / 0.008) * np.minimum(1.0, (duration_sec - t) / 0.012)
            wave_data = (np.sin(2.0 * np.pi * freq_hz * t) * env * volume).astype(np.float32)
            sd.play(wave_data, samplerate=sr, blocking=False)
        except Exception:
            pass

    threading.Thread(target=_play, daemon=True).start()


def translate_id_to_en(text: str) -> str:
    try:
        q = urllib.parse.quote(text)
        url = (
            "https://translate.googleapis.com/translate_a/single"
            f"?client=gtx&sl=id&tl=en&dt=t&q={q}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            translated = "".join(part[0] for part in data[0] if part[0])
            return translated.strip() or text
    except Exception as e:
        logging.warning("Translate fallback: %s", e)
        return text


def clean_transcript(text: str) -> str:
    text = re.sub(r"\[[^\]]*\]|\([^\)]*\)", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+([.,!?])", r"\1", text)
    # Pengaman anti-loop jika frasa pendek berulang >= 3x
    text = re.sub(r"(\b.{3,40}?[.!?]?\s*)\1{2,}", r"\1", text, flags=re.IGNORECASE).strip()
    if not text:
        return ""
    for pat, repl in CUSTOM_REPLACEMENTS:
        text = pat.sub(repl, text)
    low = text.lower()
    if low in HALLUCINATION_EXACT:
        return ""
    for pat in HALLUCINATION_PATTERNS:
        if pat.match(low):
            return ""
    return text


def smooth_chunk_case(text: str, prev_ended_sentence: bool) -> str:
    if prev_ended_sentence or not text:
        return text
    m = re.match(r"^([A-Za-z]+)(.*)$", text)
    if not m:
        return text
    first = m.group(1)
    if first in PROTECTED_CAPITAL_WORDS or first.isupper() or (len(first) == 1 and first == "I"):
        return text
    if first[0].isupper() and first[1:].islower():
        return first[0].lower() + first[1:] + m.group(2)
    return text


def norm_word(w: str) -> str:
    return re.sub(r"[^\w]", "", w).lower()


# =====================================================================
# LOCALAGREEMENT-2 STREAMING EMITTER (Adaptasi ufal/whisper_streaming)
# =====================================================================
class LocalAgreementEmitter:
    """
    Mengeluarkan kata-kata yang sudah stabil/disepakati oleh 2 iterasi berturut-turut
    tanpa pernah memotong audio di tengah kata atau memerlukan backspace.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.utterance_id = None
        self.committed_norm = []
        self.prev_words = []

    def _find_uncommitted_start(self, curr_norm: list) -> int:
        c_len = len(self.committed_norm)
        if c_len == 0:
            return 0
        if len(curr_norm) >= c_len and curr_norm[:c_len] == self.committed_norm:
            return c_len

        window = curr_norm[: min(len(curr_norm), c_len + 4)]
        sm = SequenceMatcher(None, self.committed_norm, window)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if i2 == c_len:
                if tag == "equal":
                    return j2
                if tag == "delete":
                    return j1
                if tag == "replace":
                    return min(len(window), j1 + (i2 - i1))
        return min(len(curr_norm), c_len)

    def update(self, utterance_id: int, raw_text: str, is_final: bool):
        if self.utterance_id != utterance_id:
            self.reset()
            self.utterance_id = utterance_id

        cleaned = clean_transcript(raw_text)
        if not cleaned:
            if is_final:
                self.reset()
            return "", "", False

        curr_words = [w for w in cleaned.split() if norm_word(w)]
        if not curr_words:
            if is_final:
                self.reset()
            return "", "", False

        curr_norm = [norm_word(w) for w in curr_words]
        start_idx = self._find_uncommitted_start(curr_norm)

        if is_final:
            end_idx = len(curr_words)
        else:
            prev_norm = [norm_word(w) for w in self.prev_words]
            agreed_end = start_idx
            if prev_norm:
                sm = SequenceMatcher(None, prev_norm, curr_norm)
                for tag, _, _, j1, j2 in sm.get_opcodes():
                    if tag == "equal" and j1 <= start_idx < j2:
                        agreed_end = j2
                        break
            # Tahan 1 kata paling ujung agar suku kata terakhir stabil lebih dulu
            end_idx = min(agreed_end, max(0, len(curr_words) - 1))

        self.prev_words = curr_words

        if end_idx > start_idx:
            delta_text = " ".join(curr_words[start_idx:end_idx])
            self.committed_norm = curr_norm[:end_idx]
        else:
            delta_text = ""

        tail_start = max(start_idx, end_idx)
        preview_tail = " ".join(curr_words[tail_start:])

        if is_final:
            self.reset()

        return delta_text, preview_tail, (start_idx == 0)


# =====================================================================
# SILERO VAD v6 SPEECH EXTRACTOR & STATEFUL STREAMING TRACKER
# =====================================================================
def extract_clean_speech(raw_audio: np.ndarray, vad_model=None):
    """
    Ekstrak hanya segmen suara manusia menggunakan Silero VAD v6, buang semua dead air,
    lalu normalisasi puncak hanya pada sinyal ucapan nyata.
    """
    if len(raw_audio) < int(SAMPLE_RATE * 0.16):
        return None, 0.0

    opts = VadOptions(
        threshold=0.30,
        neg_threshold=0.18,
        min_speech_duration_ms=100,
        min_silence_duration_ms=450,
        speech_pad_ms=220,
    )
    speeches = get_speech_timestamps(raw_audio, vad_options=opts, sampling_rate=SAMPLE_RATE)
    if not speeches:
        return None, 0.0

    chunks, _ = collect_chunks(raw_audio, speeches, sampling_rate=SAMPLE_RATE)
    speech_only = chunks[0] if chunks else np.array([], dtype=np.float32)
    if len(speech_only) < int(SAMPLE_RATE * 0.14):
        return None, 0.0

    speech_rms = float(np.sqrt(np.mean(speech_only ** 2)))
    speech_peak = float(np.max(np.abs(speech_only)))
    if speech_peak < 0.004:
        return None, speech_rms

    if speech_peak < 0.55:
        gain = min(8.0, 0.80 / speech_peak)
        speech_only = np.clip(speech_only * gain, -1.0, 1.0)

    pad = np.zeros(int(SAMPLE_RATE * PAD_SILENCE_SECONDS), dtype=np.float32)
    return np.concatenate([pad, speech_only, pad]).astype(np.float32), speech_rms


def recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("EOF")
        buf.extend(chunk)
    return bytes(buf)


# =====================================================================
# WARM WHISPER WORKER CLIENT (5m WARM, 0 MB IDLE VRAM)
# =====================================================================
class WarmWhisperClient:
    def __init__(self, port: int = WORKER_PORT, idle_timeout: float = WORKER_IDLE_TIMEOUT):
        self.port = port
        self.idle_timeout = idle_timeout
        self._lock = threading.Lock()
        self._proc = None

    def _is_port_open(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.15):
                return True
        except OSError:
            return False

    def _spawn_worker_locked(self):
        if self._proc is not None and self._proc.poll() is None:
            return
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self._proc = subprocess.Popen(
            [
                sys.executable,
                WORKER_SCRIPT,
                "--port", str(self.port),
                "--idle-timeout", str(self.idle_timeout),
                "--model", MODEL_PATH,
            ],
            cwd=BASE_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )

    def prewarm_async(self):
        def _run():
            with self._lock:
                if not self._is_port_open():
                    self._spawn_worker_locked()
        threading.Thread(target=_run, daemon=True).start()

    def ensure_ready(self, timeout_sec: float = 14.0) -> bool:
        if self._is_port_open():
            return True
        with self._lock:
            if self._is_port_open():
                return True
            self._spawn_worker_locked()

        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if self._is_port_open():
                return True
            time.sleep(0.06)
        return False

    def transcribe(self, audio_f32: np.ndarray, language: str = "id", no_speech_thold: float = 0.65):
        if not self.ensure_ready(timeout_sec=14.0):
            return None

        meta = json.dumps({"language": language, "no_speech_thold": no_speech_thold}).encode("utf-8")
        pcm = np.ascontiguousarray(audio_f32, dtype=np.float32).tobytes()
        packet = struct.pack("<I", len(meta)) + meta + struct.pack("<I", len(pcm)) + pcm

        with socket.create_connection(("127.0.0.1", self.port), timeout=25.0) as conn:
            conn.settimeout(25.0)
            conn.sendall(packet)
            (resp_len,) = struct.unpack("<I", recv_exact(conn, 4))
            resp = json.loads(recv_exact(conn, resp_len).decode("utf-8"))
        return resp


# =====================================================================
# COUCOU-STYLE ROUNDED PILL OVERLAY (LIVE PREVIEW + WAVEFORM)
# =====================================================================
class FloatingHUD:
    def __init__(self):
        self.mode = "hidden"     # hidden | recording | processing | notice
        self.label = ""
        self.accent = "#FF5A1F"
        self.level = 0.0
        self.notice_until = 0.0
        self._lock = threading.Lock()

    def set_state(self, mode: str, label: str = "", accent: str = "#FF5A1F", duration: float = 0.0):
        if len(label) > 42:
            label = "…" + label[-41:]
        with self._lock:
            self.mode = mode
            self.label = label
            self.accent = accent
            self.notice_until = (time.time() + duration) if duration > 0 else 0.0

    def set_preview(self, preview_text: str, accent: str = "#FF5A1F"):
        preview_text = preview_text.strip()
        if not preview_text:
            return
        if len(preview_text) > 42:
            preview_text = "…" + preview_text[-41:]
        with self._lock:
            if self.mode == "recording":
                self.label = preview_text
                self.accent = accent

    def set_level(self, rms: float):
        norm = min(1.0, max(0.0, (rms - 0.002) / 0.040))
        with self._lock:
            self.level = self.level * 0.35 + norm * 0.65

    def start_thread(self):
        threading.Thread(target=self._run_tk, daemon=True).start()

    def _run_tk(self):
        try:
            import tkinter as tk
        except Exception as e:
            logging.error("Tkinter init failed: %s", e)
            return

        root = tk.Tk()
        root.overrideredirect(True)
        root.wm_attributes("-topmost", True)
        try:
            root.wm_attributes("-alpha", 0.93)
        except Exception:
            pass

        bg_hex = "#121215"
        root.configure(bg=bg_hex)

        width, height = 400, 38
        cy = height // 2
        screen_w = root.winfo_screenwidth()
        screen_h = root.winfo_screenheight()
        pos_x = (screen_w - width) // 2
        pos_y = max(48, int(screen_h * 0.08))
        root.geometry(f"{width}x{height}+{pos_x}+{pos_y}")

        canvas = tk.Canvas(
            root, width=width, height=height, bg=bg_hex,
            highlightthickness=0, bd=0
        )
        canvas.pack(fill="both", expand=True)

        dot_id = canvas.create_oval(14, cy - 5, 24, cy + 5, fill="#FF5A1F", outline="")
        text_id = canvas.create_text(
            33, cy, anchor="w", text="", fill="#F4F4F5",
            font=("Segoe UI", 9, "bold")
        )

        bars = []
        bar_weights = [0.55, 0.85, 1.0, 0.75, 0.95, 0.65, 0.45]
        for i in range(7):
            bx = width - 56 + i * 6
            bar = canvas.create_rectangle(bx, cy - 1, bx + 4, cy + 1, fill="#3F3F46", outline="")
            bars.append(bar)

        root.update_idletasks()
        hwnd = None
        ex_flags = WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT | WS_EX_TOPMOST
        try:
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            rgn = gdi32.CreateRoundRectRgn(0, 0, width + 1, height + 1, height, height)
            user32.SetWindowRgn(hwnd, rgn, True)
            ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | ex_flags)
        except Exception as e:
            logging.warning("HUD window style warning: %s", e)

        root.withdraw()
        is_visible = False
        logging.info("FloatingHUD initialized cleanly (%dx%d at %d,%d)", width, height, pos_x, pos_y)

        def tick():
            nonlocal is_visible
            with self._lock:
                mode = self.mode
                label = self.label
                accent = self.accent
                level = self.level
                notice_until = self.notice_until

            if mode == "notice" and time.time() > notice_until:
                with self._lock:
                    if self.mode == "notice":
                        self.mode = "hidden"
                        mode = "hidden"

            if mode == "hidden":
                if is_visible:
                    root.withdraw()
                    is_visible = False
            else:
                canvas.itemconfig(dot_id, fill=accent)
                canvas.itemconfig(text_id, text=label)
                now = time.time()
                for idx, bar in enumerate(bars):
                    bx = width - 56 + idx * 6
                    if mode == "recording":
                        w = bar_weights[idx]
                        wave_amp = level * w
                        half_h = max(2.0, min(11.5, 2.0 + wave_amp * 10.5))
                        fill_c = accent if level > 0.020 else "#52525B"
                    elif mode == "processing":
                        phase = int((now * 14 + idx) % 7)
                        half_h = 8.0 if phase == idx else 2.0
                        fill_c = accent if phase == idx else "#3F3F46"
                    else:
                        half_h = 2.0
                        fill_c = "#27272A"
                    canvas.coords(bar, bx, cy - half_h, bx + 4, cy + half_h)
                    canvas.itemconfig(bar, fill=fill_c)

                if not is_visible:
                    if hwnd:
                        try:
                            cur_ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, cur_ex | ex_flags)
                            user32.SetWindowPos(
                                hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
                            )
                        except Exception:
                            root.deiconify()
                    else:
                        root.deiconify()
                    is_visible = True

            root.after(35, tick)

        root.after(35, tick)
        root.mainloop()


# =====================================================================
# APLIKASI UTAMA VOICE TYPING v8
# =====================================================================
class VoiceTypingApp:
    def __init__(self, debug_keys: bool = False):
        self.debug_keys = debug_keys
        self.is_recording = False
        self.record_trigger_key = None
        self.translate_en = False
        self.press_time = 0.0
        self.last_alt_event_time = 0.0

        self.physical_ctrl_down = False
        self.last_lctrl_time = 0
        self.last_lctrl_scancode = 0
        self.lalt_down = False
        self.ralt_down = False
        self.lalt_combo_used = False
        self.lalt_timer = None
        self.session_id = 0

        # Lock-free audio frame stream -> Stateful Silero VAD thread
        self.audio_frame_queue = queue.SimpleQueue()
        self.last_audio_cb_time = time.time()
        self.zero_frame_streak = 0
        self.force_audio_reconnect = threading.Event()
        self._stop_requested = False

        # Single-slot live snapshot + ordered final queue (zero backlog!)
        self.asr_lock = threading.Lock()
        self.asr_wakeup = threading.Event()
        self.live_snapshot = None        # (session_id, utterance_id, audio_np, translate_en)
        self.final_queue = deque()       # deque of (session_id, utterance_id, audio_np, translate_en)
        self.asr_in_flight = False

        self.emitter = LocalAgreementEmitter()
        self.prev_ended_sentence = True

        self.paste_lock = threading.Lock()
        self.paste_gen = 0
        self.saved_clipboard = None
        self.has_saved_clipboard = False

        self.tray_icon = None
        self._icon_cache = {}
        self.hook_id = None
        self.mouse_hook_id = None
        self._hook_proc_ref = None
        self._mouse_hook_proc_ref = None
        self.trigger_mode = self._load_trigger_mode()  # "both_alt" | "ralt_only" | "rctrl_only"
        self.hook_event_queue = queue.Queue()
        self.hud = FloatingHUD()
        self.worker_client = WarmWhisperClient()
        self.vad_model = get_vad_model()

    def _load_trigger_mode(self) -> str:
        try:
            if os.path.exists(CONFIG_PATH):
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    mode = json.load(f).get("trigger_mode", "both_alt")
                    if mode in ("both_alt", "ralt_only", "rctrl_only"):
                        return mode
        except Exception:
            pass
        return "both_alt"

    def set_trigger_mode(self, mode: str):
        self.trigger_mode = mode
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump({"trigger_mode": mode}, f)
        except Exception as e:
            logging.warning("Failed to save config: %s", e)
        labels = {
            "both_alt": "Tombol: Alt Kiri & Kanan",
            "ralt_only": "Tombol: Alt Kanan Saja",
            "rctrl_only": "Tombol: Right Ctrl",
        }
        self.hud.set_state("notice", labels.get(mode, mode), "#10B981", duration=1.8)
        logging.info("Trigger mode changed to: %s", mode)

    def _build_icon_cache(self):
        for color in ("#10B981", "#3B82F6", "#EF4444", "#FF6B35"):
            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            draw = ImageDraw.Draw(img)
            draw.ellipse((4, 4, 60, 60), fill=color)
            draw.rounded_rectangle((26, 15, 38, 36), radius=6, fill="white")
            draw.arc((19, 21, 45, 42), start=0, end=180, fill="white", width=3)
            draw.line((32, 42, 32, 50), fill="white", width=3)
            draw.line((25, 50, 39, 50), fill="white", width=3)
            self._icon_cache[color] = img

    def _is_asr_busy(self) -> bool:
        with self.asr_lock:
            return self.asr_in_flight or bool(self.final_queue)

    def update_tray_state(self):
        if not self.tray_icon:
            return
        busy = self._is_asr_busy()
        if self.is_recording:
            color = "#EF4444"
            status = "Merekam live... (Lepas Alt)"
        elif busy:
            color = "#FF6B35"
            status = "Memproses transkrip GPU..."
        elif self.translate_en:
            color = "#3B82F6"
            status = "Standby | Mode: Auto-Translate EN (Ctrl+Alt)"
        else:
            color = "#10B981"
            status = "Standby | Mode: Bahasa Indonesia (Ctrl+Alt)"

        self.tray_icon.icon = self._icon_cache.get(color)
        self.tray_icon.title = f"VoiceTyping AI - {status}"

    def toggle_translate(self, icon=None, item=None):
        self.translate_en = not self.translate_en
        self.update_tray_state()
        logging.info("Mode toggled: translate_en=%s", self.translate_en)
        if self.translate_en:
            play_soft_chime(980.0, 0.06)
            self.hud.set_state("notice", "Mode: ID → EN", "#3B82F6", duration=1.5)
        else:
            play_soft_chime(580.0, 0.06)
            self.hud.set_state("notice", "Mode: Bahasa ID", "#10B981", duration=1.5)

    def audio_callback(self, indata, frames, time_info, status):
        self.last_audio_cb_time = time.time()
        samples = indata[:, 0].copy()
        peak = float(np.max(np.abs(samples)))
        if peak == 0.0:
            self.zero_frame_streak += 1
        else:
            self.zero_frame_streak = 0
        if self.is_recording:
            rms = float(np.sqrt(np.mean(samples ** 2)))
            self.hud.set_level(rms)
        self.audio_frame_queue.put(("AUDIO", samples))

    def _refresh_audio_now(self, icon=None, item=None):
        self.force_audio_reconnect.set()
        self.hud.set_state("notice", "Menyegarkan Mikrofon...", "#10B981", duration=1.5)

    def _audio_supervisor_loop(self):
        """Pantau stream mikrofon; otomatis reconnect setelah Windows sleep/wake atau USB reset."""
        first_open = True
        while not self._stop_requested:
            stream = None
            try:
                if not first_open:
                    try:
                        sd._terminate()
                        time.sleep(0.25)
                        sd._initialize()
                    except Exception as e:
                        logging.warning("PortAudio re-init warning: %s", e)

                dev_info = sd.query_devices(kind="input")
                dev_name = dev_info.get("name", "default")
                self.last_audio_cb_time = time.time()
                self.zero_frame_streak = 0
                self.force_audio_reconnect.clear()

                stream = sd.InputStream(
                    samplerate=SAMPLE_RATE,
                    channels=CHANNELS,
                    dtype="float32",
                    blocksize=VAD_WINDOW_SAMPLES,
                    callback=self.audio_callback,
                )
                stream.start()
                logging.info("Audio InputStream active on %r (blocksize=%d)", dev_name, VAD_WINDOW_SAMPLES)

                if first_open:
                    first_open = False
                    self.hud.set_state("notice", "VoiceTyping v8 Siap · Tahan Alt", "#10B981", duration=2.5)
                    play_soft_chime(880.0, 0.05)

                while not self._stop_requested:
                    if self.force_audio_reconnect.wait(timeout=1.0):
                        logging.info("Manual audio stream refresh requested")
                        break
                    stale_sec = time.time() - self.last_audio_cb_time
                    if not stream.active or stale_sec > 2.5 or self.zero_frame_streak >= 100:
                        logging.warning(
                            "Audio stream dead/zombie (active=%s, stale=%.2fs, zero_streak=%d) -> reconnecting...",
                            stream.active, stale_sec, self.zero_frame_streak,
                        )
                        break
            except Exception as e:
                logging.error("Audio supervisor error: %s", e)
                time.sleep(2.0)
            finally:
                if stream is not None:
                    try:
                        stream.stop()
                        stream.close()
                    except Exception:
                        pass

    def _submit_live_snapshot(self, session_id: int, utterance_id: int, audio_np: np.ndarray, translate_en: bool):
        with self.asr_lock:
            self.live_snapshot = (session_id, utterance_id, audio_np, translate_en)
        self.asr_wakeup.set()

    def _submit_final_utterance(self, session_id: int, utterance_id: int, audio_np: np.ndarray, translate_en: bool):
        with self.asr_lock:
            if self.live_snapshot and self.live_snapshot[1] == utterance_id:
                self.live_snapshot = None
            self.final_queue.append((session_id, utterance_id, audio_np, translate_en))
        self.asr_wakeup.set()
        self.update_tray_state()

    def _vad_stream_loop(self):
        """
        Thread khusus Silero VAD v6 stateful (32ms per frame):
        mendeteksi ucapan manusia secara presisi tanpa terpengaruh volume mic kecil/hening panjang.
        """
        h = np.zeros((1, 1, 128), dtype=np.float32)
        c = np.zeros((1, 1, 128), dtype=np.float32)
        ctx = np.zeros((1, VAD_CONTEXT_SAMPLES), dtype=np.float32)

        lead_in = deque(maxlen=PRE_ROLL_FRAMES)
        recording_active = False
        cur_session = 0
        cur_translate = False

        utterance_active = False
        utterance_id = 0
        utterance_frames = []
        speech_frames = 0
        silence_frames = 0
        last_live_time = 0.0
        last_live_speech_frames = 0

        remainder = np.array([], dtype=np.float32)

        while True:
            msg_type, payload = self.audio_frame_queue.get()

            if msg_type == "START":
                cur_session, cur_translate = payload
                recording_active = True
                utterance_active = False
                utterance_frames = []
                speech_frames = 0
                silence_frames = 0
                last_live_time = time.time()
                last_live_speech_frames = 0
                continue

            if msg_type == "ABORT":
                recording_active = False
                utterance_active = False
                utterance_frames = []
                speech_frames = 0
                silence_frames = 0
                lead_in.clear()
                if not self._is_asr_busy():
                    self.hud.set_state("hidden")
                self.update_tray_state()
                continue

            if msg_type == "STOP":
                hold_duration = payload
                recording_active = False
                submitted_final = False
                if utterance_active and speech_frames >= MIN_SPEECH_FRAMES_FINAL:
                    utterance_audio = np.concatenate(utterance_frames)
                    if hold_duration >= MIN_HOLD_SECONDS or speech_frames >= 6:
                        self._submit_final_utterance(cur_session, utterance_id, utterance_audio, cur_translate)
                        submitted_final = True
                        self.hud.set_state("processing", "Memproses...", "#FF6B35")

                utterance_active = False
                utterance_frames = []
                speech_frames = 0
                silence_frames = 0

                if not submitted_final and not self._is_asr_busy():
                    self.hud.set_state("hidden")
                self.update_tray_state()
                continue

            # msg_type == "AUDIO"
            samples = payload
            if len(remainder) > 0:
                samples = np.concatenate([remainder, samples])

            n_full = len(samples) // VAD_WINDOW_SAMPLES
            if n_full == 0:
                remainder = samples
                continue

            remainder = samples[n_full * VAD_WINDOW_SAMPLES :]

            for idx in range(n_full):
                frame = samples[idx * VAD_WINDOW_SAMPLES : (idx + 1) * VAD_WINDOW_SAMPLES]
                frame_2d = frame.reshape(1, VAD_WINDOW_SAMPLES)
                inp = np.concatenate([ctx, frame_2d], axis=1)
                out, h, c = self.vad_model.session.run(None, {"input": inp, "h": h, "c": c})
                ctx = frame_2d[:, -VAD_CONTEXT_SAMPLES:]
                prob = float(out.flat[0])

                if not recording_active:
                    lead_in.append(frame)
                    continue

                if not utterance_active:
                    if prob >= SPEECH_START_PROB:
                        utterance_active = True
                        utterance_id += 1
                        utterance_frames = list(lead_in) + [frame]
                        lead_in.clear()
                        speech_frames = 1
                        silence_frames = 0
                        last_live_time = time.time()
                        last_live_speech_frames = 0
                    else:
                        lead_in.append(frame)
                else:
                    utterance_frames.append(frame)
                    if prob >= SPEECH_CONT_PROB:
                        speech_frames += 1
                        silence_frames = 0
                    else:
                        silence_frames += 1

                    utt_sec = (len(utterance_frames) * VAD_WINDOW_SAMPLES) / SAMPLE_RATE
                    now = time.time()

                    # 1. Selesaikan kalimat saat jeda hening >= 640ms atau durasi > 22s
                    if silence_frames >= PAUSE_FINALIZE_FRAMES or utt_sec >= MAX_UTTERANCE_SEC:
                        if speech_frames >= MIN_SPEECH_FRAMES_FINAL:
                            utterance_audio = np.concatenate(utterance_frames)
                            self._submit_final_utterance(cur_session, utterance_id, utterance_audio, cur_translate)
                        utterance_active = False
                        utterance_frames = []
                        speech_frames = 0
                        silence_frames = 0
                        lead_in.clear()
                        continue

                    # 2. Live streaming LocalAgreement-2 saat user sedang aktif berbicara
                    if (
                        (now - last_live_time) >= LIVE_STEP_INTERVAL_SEC
                        and speech_frames >= MIN_SPEECH_FRAMES_LIVE
                        and (speech_frames - last_live_speech_frames) >= LIVE_MIN_NEW_FRAMES
                    ):
                        utterance_audio = np.concatenate(utterance_frames)
                        self._submit_live_snapshot(cur_session, utterance_id, utterance_audio, cur_translate)
                        last_live_time = now
                        last_live_speech_frames = speech_frames

    def _transcribe_via_cli_fallback(self, audio_f32: np.ndarray) -> str:
        tmp_wav = None
        try:
            audio_int16 = np.clip(audio_f32 * 32767, -32768, 32767).astype(np.int16)
            fd, tmp_wav = tempfile.mkstemp(suffix=".wav", prefix="vt_")
            os.close(fd)
            with wave.open(tmp_wav, "wb") as wf:
                wf.setnchannels(CHANNELS)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(audio_int16.tobytes())

            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            res = subprocess.run(
                [
                    WHISPER_CLI,
                    "-m", MODEL_PATH,
                    "-l", "id",
                    "-f", tmp_wav,
                    "-nt",
                    "-np",
                    "-bo", "1",
                    "-bs", "1",
                    "-nth", "0.65",
                    "--suppress-nst",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=os.path.dirname(WHISPER_CLI),
                creationflags=creationflags,
                timeout=30,
            )
            return clean_transcript(res.stdout)
        finally:
            if tmp_wav and os.path.exists(tmp_wav):
                try:
                    os.remove(tmp_wav)
                except OSError:
                    pass

    def _run_whisper(self, speech_audio: np.ndarray):
        t0 = time.time()
        resp = self.worker_client.transcribe(speech_audio, language="id", no_speech_thold=0.65)
        if resp and resp.get("ok"):
            return resp.get("text", ""), True, float(resp.get("max_no_speech_prob", 0.0)), time.time() - t0
        if resp and not resp.get("ok"):
            logging.warning("Warm worker error, fallback to CLI: %s", resp.get("error"))
        txt = self._transcribe_via_cli_fallback(speech_audio)
        return txt, False, 0.0, time.time() - t0

    def _asr_worker_loop(self):
        while True:
            self.asr_wakeup.wait()

            job = None
            is_final = False
            with self.asr_lock:
                if self.final_queue:
                    job = self.final_queue.popleft()
                    is_final = True
                    self.asr_in_flight = True
                elif self.live_snapshot is not None:
                    job = self.live_snapshot
                    self.live_snapshot = None
                    is_final = False
                    self.asr_in_flight = True
                else:
                    self.asr_wakeup.clear()
                    continue

            session_id, utterance_id, raw_audio, translate_en = job
            try:
                speech_audio, speech_rms = extract_clean_speech(raw_audio, self.vad_model)
                if speech_audio is None:
                    if is_final:
                        self.emitter.reset()
                        logging.info("Utterance %d skipped by Silero VAD (no human speech)", utterance_id)
                else:
                    raw_text, used_warm, ns_prob, elapsed = self._run_whisper(speech_audio)
                    cleaned = clean_transcript(raw_text)

                    if translate_en:
                        # Mode ID -> EN: tampilkan preview live di HUD, paste terjemahan utuh saat kalimat selesai
                        if not is_final:
                            if cleaned:
                                self.hud.set_preview(cleaned, "#3B82F6")
                        else:
                            self.emitter.reset()
                            if cleaned:
                                out_en = translate_id_to_en(cleaned)
                                out_en = smooth_chunk_case(out_en, self.prev_ended_sentence)
                                logging.info(
                                    "FINAL [EN] utt=%d in %.2fs (warm=%s, rms=%.4f): %r",
                                    utterance_id, elapsed, used_warm, speech_rms, out_en,
                                )
                                if out_en:
                                    self.prev_ended_sentence = out_en[-1] in ".!?"
                                    self.paste_text(out_en)
                    else:
                        # Mode ID: LocalAgreement-2 live word-streaming + live HUD preview
                        delta_text, preview_tail, is_utt_start = self.emitter.update(
                            utterance_id, cleaned, is_final=is_final
                        )
                        if not is_final and cleaned:
                            self.hud.set_preview(cleaned, "#FF5A1F")

                        tag = "FINAL" if is_final else "LIVE"
                        logging.info(
                            "%s utt=%d in %.2fs (warm=%s, rms=%.4f, ns=%.2f) -> delta=%r tail=%r",
                            tag, utterance_id, elapsed, used_warm, speech_rms, ns_prob, delta_text, preview_tail,
                        )

                        if delta_text:
                            out_text = (
                                smooth_chunk_case(delta_text, self.prev_ended_sentence)
                                if is_utt_start
                                else delta_text
                            )
                            self.prev_ended_sentence = out_text[-1] in ".!?"
                            self.paste_text(out_text)
            except Exception as e:
                logging.error("ASR worker error: %s", e)
            finally:
                with self.asr_lock:
                    self.asr_in_flight = False
                    has_more = bool(self.final_queue) or (self.live_snapshot is not None)
                    if not has_more:
                        self.asr_wakeup.clear()

                if not self.is_recording and not self._is_asr_busy():
                    self.hud.set_state("hidden")
                    self._schedule_clipboard_restore()
                self.update_tray_state()

    def start_recording(self, trigger_key: str = "ALT"):
        if self.is_recording:
            return
        self.session_id += 1
        self.is_recording = True
        self.record_trigger_key = trigger_key
        now = time.time()
        self.press_time = now
        self.last_alt_event_time = now
        self.prev_ended_sentence = True
        self.emitter.reset()

        if (time.time() - self.last_audio_cb_time) > 2.0 or self.zero_frame_streak >= 100:
            self.force_audio_reconnect.set()

        self.worker_client.prewarm_async()
        self.audio_frame_queue.put(("START", (self.session_id, self.translate_en)))
        self.update_tray_state()

        mode_tag = "ID → EN" if self.translate_en else "LIVE ID"
        accent = "#3B82F6" if self.translate_en else "#FF5A1F"
        self.hud.set_state("recording", f"Mendengarkan · {mode_tag}", accent)
        play_soft_chime(820.0, 0.04)
        logging.info("Recording started via %s (session=%d, translate=%s)", trigger_key, self.session_id, self.translate_en)

    def stop_recording(self):
        if not self.is_recording:
            return
        hold_duration = time.time() - self.press_time
        self.is_recording = False
        self.record_trigger_key = None
        play_soft_chime(540.0, 0.04)
        self.audio_frame_queue.put(("STOP", hold_duration))
        logging.info("Recording stopped (hold=%.2fs)", hold_duration)

    def abort_recording(self):
        """Batalkan rekaman tanpa memproses/paste saat Alt+Scroll atau Alt+Click terdeteksi."""
        if not self.is_recording:
            return
        self.is_recording = False
        self.record_trigger_key = None
        self.emitter.reset()
        with self.asr_lock:
            self.live_snapshot = None
        self.audio_frame_queue.put(("ABORT", None))
        logging.info("Recording aborted (Alt + mouse/key combo detected)")

    def _schedule_clipboard_restore(self):
        with self.paste_lock:
            if not self.has_saved_clipboard:
                return
            gen = self.paste_gen
            saved = self.saved_clipboard

        def restore():
            time.sleep(0.35)
            with self.paste_lock:
                if self.is_recording or self._is_asr_busy() or self.paste_gen != gen or not self.has_saved_clipboard:
                    return
                self.has_saved_clipboard = False
                self.saved_clipboard = None
            if isinstance(saved, str) and saved:
                try:
                    pyperclip.copy(saved)
                except Exception:
                    pass

        threading.Thread(target=restore, daemon=True).start()

    def paste_text(self, text: str):
        with self.paste_lock:
            self.paste_gen += 1
            if not self.has_saved_clipboard:
                try:
                    self.saved_clipboard = pyperclip.paste()
                except Exception:
                    self.saved_clipboard = None
                self.has_saved_clipboard = True

            pyperclip.copy(text + " ")
            time.sleep(0.020)

            send_key_events([
                (VK_DUMMY, False),
                (VK_DUMMY, True),
                (VK_LMENU, True),
                (VK_RMENU, True),
                (VK_CONTROL, False),
                (VK_V, False),
                (VK_V, True),
                (VK_CONTROL, True),
            ])

        if not self.is_recording and not self._is_asr_busy():
            self._schedule_clipboard_restore()

    def _cancel_lalt_timer(self):
        if self.lalt_timer is not None:
            try:
                self.lalt_timer.cancel()
            except Exception:
                pass
            self.lalt_timer = None

    def _on_lalt_hold_timeout(self):
        if self.lalt_down and not self.lalt_combo_used and not self.is_recording:
            self.start_recording("LALT")

    def _hook_event_worker(self):
        while True:
            ev_type, payload = self.hook_event_queue.get()
            try:
                if ev_type == "LOG_KEY":
                    wParam, vk, scan, flags, ktime, tag = payload
                    msg = (
                        f"RAW_KEY [{tag}] wParam=0x{wParam:04X} vk=0x{vk:02X} "
                        f"scan=0x{scan:02X} flags=0x{flags:02X} time={ktime}"
                    )
                    if self.debug_keys:
                        print(msg, flush=True)
                    logging.info(msg)
                elif ev_type == "PREWARM":
                    self.worker_client.prewarm_async()
                elif ev_type == "START":
                    self.start_recording(payload)
                elif ev_type == "STOP":
                    self.stop_recording()
                elif ev_type == "TOGGLE_TRANSLATE":
                    self.toggle_translate()
                elif ev_type == "LALT_DOWN":
                    self.worker_client.prewarm_async()
                    self._cancel_lalt_timer()
                    self.lalt_timer = threading.Timer(
                        LALT_HOLD_DELAY_SEC, self._on_lalt_hold_timeout
                    )
                    self.lalt_timer.daemon = True
                    self.lalt_timer.start()
                elif ev_type == "LALT_UP":
                    self._cancel_lalt_timer()
                    if payload:
                        send_key_events([(VK_DUMMY, False), (VK_DUMMY, True)])
                        self.stop_recording()
                elif ev_type == "CANCEL_LALT_TIMER":
                    self._cancel_lalt_timer()
                elif ev_type == "ABORT_COMBO":
                    self._cancel_lalt_timer()
                    if self.is_recording and self.record_trigger_key == "LALT":
                        self.abort_recording()
            except Exception as e:
                logging.error("Hook event worker error (%s): %s", ev_type, e)
            finally:
                self.hook_event_queue.task_done()

    def _watchdog_loop(self):
        while True:
            time.sleep(0.15)
            if self.is_recording:
                now = time.time()
                trigger_vk = {
                    "RALT": VK_RMENU,
                    "RCTRL": VK_RCONTROL,
                }.get(self.record_trigger_key, VK_LMENU)
                key_held = bool(user32.GetAsyncKeyState(trigger_vk) & 0x8000)
                if (now - self.press_time) > 1.2 and (now - self.last_alt_event_time) > 1.2 and not key_held:
                    logging.warning("Watchdog auto-stop triggered (missed keyup)")
                    self.hook_event_queue.put_nowait(("STOP", self.record_trigger_key))

    def _start_keyboard_hook(self):
        def low_level_handler(nCode, wParam, lParam):
            try:
                if nCode == 0 and lParam:
                    kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    if kb.dwExtraInfo == VTAI_EXTRA_INFO:
                        return user32.CallNextHookEx(self.hook_id, nCode, wParam, lParam)

                    vk = kb.vkCode
                    scan = kb.scanCode
                    flags = kb.flags
                    is_keydown = wParam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    is_keyup = wParam in (WM_KEYUP, WM_SYSKEYUP)

                    is_right_alt = (
                        (vk == VK_RMENU)
                        or (vk == VK_MENU and bool(flags & LLKHF_EXTENDED))
                        or (scan == 0x38 and bool(flags & LLKHF_EXTENDED))
                    )
                    is_left_alt = (not is_right_alt) and (
                        (vk == VK_LMENU) or (vk == VK_MENU and not bool(flags & LLKHF_EXTENDED))
                    )

                    if vk in (VK_LCONTROL, VK_RCONTROL, VK_CONTROL):
                        is_right_ctrl = (vk == VK_RCONTROL) or (vk == VK_CONTROL and bool(flags & LLKHF_EXTENDED))
                        if self.trigger_mode == "rctrl_only" and is_right_ctrl:
                            if is_keydown:
                                self.last_alt_event_time = time.time()
                                if not self.is_recording:
                                    self.hook_event_queue.put_nowait(("START", "RCTRL"))
                                return 1
                            elif is_keyup:
                                if self.is_recording and self.record_trigger_key == "RCTRL":
                                    self.hook_event_queue.put_nowait(("STOP", "RCTRL"))
                                return 1
                        if is_keydown:
                            self.physical_ctrl_down = True
                            if vk == VK_LCONTROL:
                                self.last_lctrl_time = kb.time
                                self.last_lctrl_scancode = scan
                            if self.lalt_down and not self.lalt_combo_used and not self.is_recording:
                                self.lalt_combo_used = True
                                self.hook_event_queue.put_nowait(("CANCEL_LALT_TIMER", None))
                                self.hook_event_queue.put_nowait(("TOGGLE_TRANSLATE", None))
                        elif is_keyup:
                            self.physical_ctrl_down = False
                        return user32.CallNextHookEx(self.hook_id, nCode, wParam, lParam)

                    if is_right_alt and self.trigger_mode in ("both_alt", "ralt_only"):
                        if is_keydown:
                            self.last_alt_event_time = time.time()
                            if not self.ralt_down:
                                self.ralt_down = True
                                self.hook_event_queue.put_nowait(
                                    ("LOG_KEY", (wParam, vk, scan, flags, kb.time, "RALT_DOWN"))
                                )
                            is_altgr = (self.last_lctrl_scancode == 0x21D) or ((kb.time - self.last_lctrl_time) <= 25)
                            if self.physical_ctrl_down and not is_altgr:
                                if not self.is_recording:
                                    self.hook_event_queue.put_nowait(("TOGGLE_TRANSLATE", None))
                            else:
                                if not self.is_recording:
                                    self.hook_event_queue.put_nowait(("START", "RALT"))
                            return 1
                        elif is_keyup:
                            self.ralt_down = False
                            self.hook_event_queue.put_nowait(
                                ("LOG_KEY", (wParam, vk, scan, flags, kb.time, "RALT_UP"))
                            )
                            if self.is_recording and self.record_trigger_key == "RALT":
                                self.hook_event_queue.put_nowait(("STOP", "RALT"))
                            return 1

                    if is_left_alt and self.trigger_mode == "both_alt":
                        if is_keydown:
                            self.last_alt_event_time = time.time()
                            if self.physical_ctrl_down:
                                if not self.is_recording:
                                    self.hook_event_queue.put_nowait(("TOGGLE_TRANSLATE", None))
                                return 1
                            if self.is_recording and self.record_trigger_key == "LALT":
                                return 1
                            if not self.lalt_down:
                                self.lalt_down = True
                                self.lalt_combo_used = False
                                self.hook_event_queue.put_nowait(
                                    ("LOG_KEY", (wParam, vk, scan, flags, kb.time, "LALT_DOWN"))
                                )
                                self.hook_event_queue.put_nowait(("LALT_DOWN", None))
                        elif is_keyup:
                            self.lalt_down = False
                            self.hook_event_queue.put_nowait(
                                ("LOG_KEY", (wParam, vk, scan, flags, kb.time, "LALT_UP"))
                            )
                            was_recording_lalt = self.is_recording and self.record_trigger_key == "LALT"
                            self.hook_event_queue.put_nowait(("LALT_UP", was_recording_lalt))
                        return user32.CallNextHookEx(self.hook_id, nCode, wParam, lParam)

                    if self.lalt_down and is_keydown and vk != VK_DUMMY:
                        self.lalt_combo_used = True
                        self.hook_event_queue.put_nowait(("CANCEL_LALT_TIMER", None))

                    if self.debug_keys and (is_keydown or is_keyup):
                        self.hook_event_queue.put_nowait(
                            ("LOG_KEY", (wParam, vk, scan, flags, kb.time, "DEBUG"))
                        )

            except Exception:
                pass
            return user32.CallNextHookEx(self.hook_id, nCode, wParam, lParam)

        def low_level_mouse_handler(nCode, wParam, lParam):
            try:
                if nCode == 0 and wParam in (
                    WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN, WM_MOUSEWHEEL, WM_MOUSEHWHEEL
                ):
                    if self.lalt_down or (self.is_recording and self.record_trigger_key == "LALT"):
                        self.lalt_combo_used = True
                        self.hook_event_queue.put_nowait(("ABORT_COMBO", None))
            except Exception:
                pass
            return user32.CallNextHookEx(self.mouse_hook_id, nCode, wParam, lParam)

        self._hook_proc_ref = HOOKPROC(low_level_handler)
        self._mouse_hook_proc_ref = HOOKPROC(low_level_mouse_handler)
        kernel32.SetLastError(0)
        self.hook_id = user32.SetWindowsHookExW(
            WH_KEYBOARD_LL, self._hook_proc_ref, None, 0
        )
        err_code = kernel32.GetLastError()
        self.mouse_hook_id = user32.SetWindowsHookExW(
            WH_MOUSE_LL, self._mouse_hook_proc_ref, None, 0
        )
        logging.info(
            "Hooks registered: kbd=%s (err=%s), mouse=%s",
            self.hook_id, err_code, self.mouse_hook_id,
        )

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def quit_app(self, icon=None, item=None):
        if self.hook_id:
            user32.UnhookWindowsHookEx(self.hook_id)
        if self.mouse_hook_id:
            user32.UnhookWindowsHookEx(self.mouse_hook_id)
        if self.tray_icon:
            self.tray_icon.stop()
        os._exit(0)

    def run(self):
        logging.info("Starting VoiceTypingApp v8 (Silero VAD v6 + LocalAgreement-2 Live Stream)...")
        self._build_icon_cache()
        if (time.time() - self.last_audio_cb_time) > 2.0 or self.zero_frame_streak >= 100:
            self.force_audio_reconnect.set()

        self.worker_client.prewarm_async()
        self.hud.start_thread()
        threading.Thread(target=self._hook_event_worker, daemon=True).start()
        threading.Thread(target=self._vad_stream_loop, daemon=True).start()
        threading.Thread(target=self._asr_worker_loop, daemon=True).start()
        threading.Thread(target=self._start_keyboard_hook, daemon=True).start()
        threading.Thread(target=self._watchdog_loop, daemon=True).start()
        threading.Thread(target=self._audio_supervisor_loop, daemon=True).start()

        menu = pystray.Menu(
            pystray.MenuItem(
                "Auto-Translate ke Bahasa Inggris (Ctrl + Alt)",
                self.toggle_translate,
                checked=lambda item: self.translate_en,
            ),
            pystray.MenuItem(
                "Tombol Rekam",
                pystray.Menu(
                    pystray.MenuItem(
                        "Alt Kiri & Kanan (Anti Alt+Scroll)",
                        lambda icon, item: self.set_trigger_mode("both_alt"),
                        checked=lambda item: self.trigger_mode == "both_alt",
                    ),
                    pystray.MenuItem(
                        "Alt Kanan Saja (Alt Kiri Bebas)",
                        lambda icon, item: self.set_trigger_mode("ralt_only"),
                        checked=lambda item: self.trigger_mode == "ralt_only",
                    ),
                    pystray.MenuItem(
                        "Right Ctrl (Bebas Konflik App)",
                        lambda icon, item: self.set_trigger_mode("rctrl_only"),
                        checked=lambda item: self.trigger_mode == "rctrl_only",
                    ),
                ),
            ),
            pystray.MenuItem("Refresh Mikrofon", self._refresh_audio_now),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Keluar", self.quit_app),
        )
        self.tray_icon = pystray.Icon(
            "VoiceTypingAI",
            self._icon_cache["#10B981"],
            "VoiceTyping AI - Standby (Tahan Alt untuk bicara)",
            menu,
        )
        self.tray_icon.run()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--debug-keys", action="store_true")
    args, _ = parser.parse_known_args()

    _mutex = ensure_single_instance()
    try:
        VoiceTypingApp(debug_keys=args.debug_keys).run()
    except Exception as exc:
        logging.exception("Fatal startup error: %s", exc)
