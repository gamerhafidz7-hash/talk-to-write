import argparse
import ctypes
import json
import os
import socket
import struct
import time
import numpy as np

WHISPER_DIR = r"C:\tools\whisper-cpp"
WHISPER_DLL = os.path.join(WHISPER_DIR, "whisper.dll")
DEFAULT_MODEL = r"C:\tools\whisper-models\ggml-large-v3-turbo-q5_0.bin"


class WhisperEngine:
    def __init__(self, model_path: str):
        os.add_dll_directory(WHISPER_DIR)
        self.lib = ctypes.CDLL(WHISPER_DLL)

        self.lib.whisper_context_default_params_by_ref.restype = ctypes.c_void_p
        self.lib.whisper_free_context_params.argtypes = [ctypes.c_void_p]
        self.lib.whisper_init_from_file_with_params.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
        self.lib.whisper_init_from_file_with_params.restype = ctypes.c_void_p
        self.lib.whisper_free.argtypes = [ctypes.c_void_p]

        self.lib.whisper_full_default_params_by_ref.argtypes = [ctypes.c_int]
        self.lib.whisper_full_default_params_by_ref.restype = ctypes.c_void_p
        self.lib.whisper_free_params.argtypes = [ctypes.c_void_p]

        self.lib.whisper_full.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_int,
        ]
        self.lib.whisper_full.restype = ctypes.c_int

        self.lib.whisper_full_n_segments.argtypes = [ctypes.c_void_p]
        self.lib.whisper_full_n_segments.restype = ctypes.c_int
        self.lib.whisper_full_get_segment_text.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.whisper_full_get_segment_text.restype = ctypes.c_char_p
        self.lib.whisper_full_get_segment_t0.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.whisper_full_get_segment_t0.restype = ctypes.c_int64
        self.lib.whisper_full_get_segment_t1.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.whisper_full_get_segment_t1.restype = ctypes.c_int64
        self.lib.whisper_full_get_segment_no_speech_prob.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.whisper_full_get_segment_no_speech_prob.restype = ctypes.c_float

        cparams = self.lib.whisper_context_default_params_by_ref()
        self.ctx = self.lib.whisper_init_from_file_with_params(model_path.encode("utf-8"), cparams)
        self.lib.whisper_free_context_params(cparams)
        if not self.ctx:
            raise RuntimeError(f"Failed to load whisper model: {model_path}")

        self.fparams = self.lib.whisper_full_default_params_by_ref(0)  # WHISPER_SAMPLING_GREEDY
        self._lang_buf = ctypes.create_string_buffer(b"id")

        # Verified whisper_full_params field offsets (whisper.cpp 1.9.6-dev x64)
        # Keep audio_ctx=0 (native 1500 frames) to prevent large-v3-turbo repetition loops!
        ctypes.c_ubyte.from_address(self.fparams + 21).value = 1      # no_context=1
        ctypes.c_ubyte.from_address(self.fparams + 22).value = 0      # no_timestamps=0 (enable t0/t1)
        ctypes.c_ubyte.from_address(self.fparams + 23).value = 0      # single_segment=0
        ctypes.c_ubyte.from_address(self.fparams + 25).value = 0      # print_progress=0
        ctypes.c_ubyte.from_address(self.fparams + 27).value = 0      # print_timestamps=0
        ctypes.c_int32.from_address(self.fparams + 56).value = 0      # audio_ctx=0 (native 1500)
        ctypes.c_uint64.from_address(self.fparams + 104).value = ctypes.addressof(self._lang_buf)
        ctypes.c_ubyte.from_address(self.fparams + 114).value = 1     # suppress_nst=1
        ctypes.c_float.from_address(self.fparams + 128).value = 0.0   # temperature_inc=0.0
        ctypes.c_float.from_address(self.fparams + 140).value = 0.65  # no_speech_thold=0.65
        ctypes.c_int32.from_address(self.fparams + 144).value = 1     # greedy.best_of=1

    def transcribe(self, audio_f32: np.ndarray, language: str = "id", no_speech_thold: float = 0.65):
        lang_bytes = language.encode("utf-8")
        if self._lang_buf.value != lang_bytes:
            self._lang_buf = ctypes.create_string_buffer(lang_bytes)
            ctypes.c_uint64.from_address(self.fparams + 104).value = ctypes.addressof(self._lang_buf)
        ctypes.c_float.from_address(self.fparams + 140).value = float(no_speech_thold)

        if not audio_f32.flags["C_CONTIGUOUS"] or audio_f32.dtype != np.float32:
            audio_f32 = np.ascontiguousarray(audio_f32, dtype=np.float32)

        t0 = time.time()
        ptr = audio_f32.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
        rc = self.lib.whisper_full(self.ctx, self.fparams, ptr, len(audio_f32))
        elapsed = time.time() - t0
        if rc != 0:
            return {"ok": False, "error": f"whisper_full rc={rc}", "elapsed": elapsed}

        n_seg = self.lib.whisper_full_n_segments(self.ctx)
        parts = []
        segments = []
        max_ns_prob = 0.0
        for i in range(n_seg):
            ns_prob = float(self.lib.whisper_full_get_segment_no_speech_prob(self.ctx, i))
            if ns_prob > max_ns_prob:
                max_ns_prob = ns_prob
            if ns_prob > 0.65:
                continue
            raw = self.lib.whisper_full_get_segment_text(self.ctx, i)
            if raw:
                txt = raw.decode("utf-8", errors="replace").strip()
                if txt:
                    seg_t0 = int(self.lib.whisper_full_get_segment_t0(self.ctx, i)) / 100.0
                    seg_t1 = int(self.lib.whisper_full_get_segment_t1(self.ctx, i)) / 100.0
                    parts.append(txt)
                    segments.append({
                        "text": txt,
                        "t0": round(seg_t0, 2),
                        "t1": round(seg_t1, 2),
                        "ns": round(ns_prob, 3),
                    })

        return {
            "ok": True,
            "text": " ".join(parts).strip(),
            "segments": segments,
            "elapsed": elapsed,
            "max_no_speech_prob": round(max_ns_prob, 3),
        }

    def close(self):
        if getattr(self, "fparams", None):
            self.lib.whisper_free_params(self.fparams)
            self.fparams = None
        if getattr(self, "ctx", None):
            self.lib.whisper_free(self.ctx)
            self.ctx = None


def recv_exact(conn: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = conn.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("EOF")
        buf.extend(chunk)
    return bytes(buf)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=38491)
    parser.add_argument("--idle-timeout", type=float, default=300.0)
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL)
    args = parser.parse_args()

    engine = WhisperEngine(args.model)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.port))
    srv.listen(4)
    srv.settimeout(1.0)

    print("READY", flush=True)
    last_active = time.time()

    try:
        while True:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                if (time.time() - last_active) >= args.idle_timeout:
                    break
                continue

            last_active = time.time()
            try:
                conn.settimeout(30.0)
                (meta_len,) = struct.unpack("<I", recv_exact(conn, 4))
                meta = json.loads(recv_exact(conn, meta_len).decode("utf-8"))
                (pcm_len,) = struct.unpack("<I", recv_exact(conn, 4))
                pcm_bytes = recv_exact(conn, pcm_len)
                audio_f32 = np.frombuffer(pcm_bytes, dtype=np.float32)

                res = engine.transcribe(
                    audio_f32,
                    language=meta.get("language", "id"),
                    no_speech_thold=meta.get("no_speech_thold", 0.65),
                )
            except Exception as e:
                res = {"ok": False, "error": str(e)}

            payload = json.dumps(res).encode("utf-8")
            try:
                conn.sendall(struct.pack("<I", len(payload)) + payload)
            except Exception:
                pass
            finally:
                conn.close()
            last_active = time.time()
    finally:
        srv.close()
        engine.close()


if __name__ == "__main__":
    main()
