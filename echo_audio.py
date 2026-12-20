# Echo - free game capture for Windows. https://github.com/Echocapture/echo
# Copyright (C) 2026 Echocapture and contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# This program is free software: you can redistribute it and/or modify it under the terms of
# the GNU General Public License as published by the Free Software Foundation, either version 3
# of the License, or (at your option) any later version. It comes WITHOUT ANY WARRANTY; see the
# LICENSE file for details.

"""Echo's audio engine.

Sources
  - SystemLoopback:  everything you hear (the default speakers or headset)
  - ProcessLoopback: everything you hear EXCEPT one app, or ONLY one app, using the
                     Windows 10 2004+ process-loopback API (used to leave Discord out)
  - Microphone:      your default microphone
A mixer blends them into one steady 48 kHz stereo stream for ffmpeg, paced by the
clock so the sound stays in sync with the video.
"""

import collections
import ctypes
import logging
import threading
import time
import uuid
from ctypes import wintypes

import numpy as np

log = logging.getLogger("Echo")
RATE = 48000
CHUNK = 960            # 20 ms per mixer step
CUSHION = 0.04         # seconds of buffering so small device hiccups never click
LAG = 0.05             # how old sound is when it's mixed (cushion + Windows); taken back out of the clip
FADE = 120             # frames (2.5 ms) to blend over where sound starts, stops or skips
_RAMP = np.linspace(0, 1, FADE, dtype=np.float32)[:, None]
VOICE_APPS = ("discord.exe", "discordptb.exe", "discordcanary.exe")


# ----------------------------------------------------------------------------
# Buffers
# ----------------------------------------------------------------------------
class Ring:
    """Thread-safe float32 stereo buffer. It is kept short, so a device whose clock runs
    a little fast can never push the sound out of sync with the video. Where sound is missing
    or has to be skipped, the edges are blended so it never clicks."""

    def __init__(self):
        self.parts = collections.deque()
        self.n = 0
        self.lock = threading.Lock()
        self.ready = False                           # a cushion has built up
        self.last = np.zeros(2, np.float32)          # the last frame handed out

    def push(self, a):
        with self.lock:
            self.parts.append(a)
            self.n += len(a)

    def take(self, n):
        out = np.zeros((n, 2), np.float32)
        with self.lock:
            if not self.ready and self.n < max(n, int(RATE * CUSHION)):
                return out                           # wait for a full cushion, not for a trickle
            fade_in, self.ready = not self.ready, True
            if fade_in:                              # start from the newest sound, so it's in sync
                extra = self.n - max(n, int(RATE * CUSHION))
                if extra > 0:
                    q = np.concatenate(self.parts)[extra:]
                    self.parts, self.n = collections.deque([q]), len(q)
            got = 0
            while got < n and self.parts:
                a = self.parts[0]
                k = min(n - got, len(a))
                out[got:got + k] = a[:k]
                got += k
                if k < len(a):
                    self.parts[0] = a[k:]
                else:
                    self.parts.popleft()
                self.n -= k
            if fade_in:
                out[:FADE] *= _RAMP
            if got < n:                              # ran dry: let the sound die away
                self.ready = False
                k = min(FADE, n - got)
                out[got:got + k] = (out[got - 1] if got else self.last) * _RAMP[::-1][:k]
            self.last = out[-1].copy()
            # drift control: if more than ~120 ms piled up, drop back to the cushion
            if self.n > RATE * (CUSHION + 0.08):
                q = np.concatenate(self.parts)
                keep = q[len(q) - int(RATE * CUSHION):].copy()
                keep[:FADE] = q[:FADE] * (1 - _RAMP) + keep[:FADE] * _RAMP
                self.parts = collections.deque([keep])
                self.n = len(keep)
        return out

    def clear(self):
        with self.lock:
            self.parts.clear()
            self.n = 0
            self.ready = False


class Limiter:
    """Game, friends and microphone together can be louder than a clip can hold. Cutting the
    tops off sounds harsh, so the volume dips for that moment instead and then comes back.
    Sound that fits is passed through untouched."""
    STEP = 120                                       # 2.5 ms

    def __init__(self):
        self.gain = 1.0

    def __call__(self, x):
        peak = float(np.abs(x).max())
        if self.gain == 1.0 and peak <= 1.0:
            return x
        need = np.minimum(1.0, 0.99 / np.maximum(np.abs(x).reshape(-1, self.STEP * 2).max(axis=1), 1e-9))
        g = [min(self.gain, need[0])]                # the volume at the edges of each 2.5 ms step
        for i in range(len(need)):                   # down at once, gently back up (~0.3 s)
            g.append(min(need[i:i + 2].min(), g[-1] + (1.0 - g[-1]) * 0.01 + 0.0005))
        curve = np.interp(np.arange(len(x)), np.arange(len(g)) * self.STEP, g).astype(np.float32)
        if g[0] < self.gain:                         # a peak right at the start: dip over 0.5 ms
            curve[:24] = np.minimum(np.linspace(self.gain, g[0], 24), 1.0)
        self.gain = min(1.0, g[-1])
        return np.clip(x * curve[:, None], -1.0, 1.0)


def _stereo(a):
    a = np.asarray(a, np.float32)
    if a.ndim == 1:
        return np.column_stack([a, a])
    if a.shape[1] == 1:
        return np.repeat(a, 2, axis=1)
    return a[:, :2]


def audio_priority():
    """Let Windows run this thread on time even while a game uses the whole CPU. Windows only
    keeps ~30 ms of per-app sound for Echo: a thread that comes late loses some of it."""
    try:
        task = wintypes.DWORD()
        fn = ctypes.WinDLL("avrt").AvSetMmThreadCharacteristicsW
        fn.restype = wintypes.HANDLE
        if not fn(ctypes.c_wchar_p("Pro Audio"), ctypes.byref(task)):
            k32 = ctypes.WinDLL("kernel32")
            k32.GetCurrentThread.restype = wintypes.HANDLE
            k32.SetThreadPriority(wintypes.HANDLE(k32.GetCurrentThread()), 15)   # time critical
    except Exception:
        log.exception("couldn't raise the audio priority")


# ----------------------------------------------------------------------------
# Finding voice-chat apps
# ----------------------------------------------------------------------------
class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


def processes():
    """{pid: (exe name lowercased, parent pid)} for every running process."""
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    out = {}
    e = _PROCESSENTRY32W()
    e.dwSize = ctypes.sizeof(e)
    ok = k32.Process32FirstW(snap, ctypes.byref(e))
    while ok:
        out[e.th32ProcessID] = (e.szExeFile.lower(), e.th32ParentProcessID)
        ok = k32.Process32NextW(snap, ctypes.byref(e))
    k32.CloseHandle(wintypes.HANDLE(snap))
    return out


def voice_app_pid():
    """The top process of a running voice-chat app (its children carry the audio), or None."""
    procs = processes()
    roots = [pid for pid, (name, parent) in procs.items()
             if name in VOICE_APPS and procs.get(parent, ("", 0))[0] not in VOICE_APPS]
    return min(roots) if roots else None


# ----------------------------------------------------------------------------
# Process loopback (WASAPI, called through raw COM)
# ----------------------------------------------------------------------------
class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def of(cls, s):
        return cls.from_buffer_copy(uuid.UUID(s).bytes_le)


IID_IUnknown = _GUID.of("00000000-0000-0000-C000-000000000046")
IID_IAgileObject = _GUID.of("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90")
IID_IActivateCompletion = _GUID.of("41D949AB-9862-444A-80F6-C261334DA5EB")
IID_IAudioClient = _GUID.of("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
IID_IAudioCaptureClient = _GUID.of("C8ADBD64-E71E-48a0-A4DE-185C395CD317")


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD), ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD), ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


class _LoopbackParams(ctypes.Structure):
    _fields_ = [("ActivationType", ctypes.c_int), ("TargetProcessId", wintypes.DWORD),
                ("ProcessLoopbackMode", ctypes.c_int)]


class _BLOB(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.ULONG), ("pBlobData", ctypes.c_void_p)]


class _PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                ("r3", ctypes.c_ushort), ("blob", _BLOB)]


_QI = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
_REF = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
_DONE = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)


class _HandlerVtbl(ctypes.Structure):
    _fields_ = [("QueryInterface", _QI), ("AddRef", _REF), ("Release", _REF), ("ActivateCompleted", _DONE)]


class _HandlerObj(ctypes.Structure):
    _fields_ = [("lpVtbl", ctypes.POINTER(_HandlerVtbl))]


class _CompletionHandler:
    """A minimal COM object Windows calls back when the audio client is ready."""

    def __init__(self):
        self.done = threading.Event()
        known = {bytes(g) for g in (IID_IUnknown, IID_IAgileObject, IID_IActivateCompletion)}

        def qi(this, riid, ppv):
            if bytes(riid.contents) in known:
                ppv[0] = this
                return 0
            ppv[0] = None
            return -2147467262  # E_NOINTERFACE

        def done(this, op):
            self.done.set()
            return 0

        self._fns = (_QI(qi), _REF(lambda this: 1), _REF(lambda this: 1), _DONE(done))
        self._vtbl = _HandlerVtbl(*self._fns)
        self._obj = _HandlerObj(ctypes.pointer(self._vtbl))

    @property
    def ptr(self):
        return ctypes.addressof(self._obj)


def _method(ptr, index, *argtypes):
    """Call method number `index` of a COM interface pointer."""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtbl[index])

    def call(*args):
        hr = fn(ptr, *args)
        if hr < 0:
            raise OSError(f"COM call {index} failed: 0x{hr & 0xFFFFFFFF:08X}")
        return hr
    return call


def _release(ptr):
    if ptr:
        vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])(ptr)


class ProcessLoopback:
    """Capture what one app plays (include=True) or everything except that app (include=False).
    The app's child processes count too."""

    def __init__(self, pid, include):
        self.pid, self.include = pid, include
        self.client = self.capture = None
        self.event = None

    def open(self):
        params = _LoopbackParams(1, self.pid, 0 if self.include else 1)  # PROCESS_LOOPBACK
        pv = _PROPVARIANT()
        pv.vt = 65  # VT_BLOB
        pv.blob.cbSize = ctypes.sizeof(params)
        pv.blob.pBlobData = ctypes.addressof(params)
        handler = _CompletionHandler()
        op = ctypes.c_void_p()
        activate = ctypes.WinDLL("Mmdevapi").ActivateAudioInterfaceAsync
        activate.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_GUID), ctypes.POINTER(_PROPVARIANT),
                             ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        activate.restype = ctypes.c_long
        hr = activate("VAD\\Process_Loopback", ctypes.byref(IID_IAudioClient), ctypes.byref(pv),
                      handler.ptr, ctypes.byref(op))
        if hr < 0:
            raise OSError(f"ActivateAudioInterfaceAsync failed: 0x{hr & 0xFFFFFFFF:08X}")
        try:
            if not handler.done.wait(5):
                raise OSError("Windows did not finish opening the audio stream")
            act_hr, unk = ctypes.c_long(), ctypes.c_void_p()
            _method(op, 3, ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_void_p))(
                ctypes.byref(act_hr), ctypes.byref(unk))
            if act_hr.value < 0:
                raise OSError(f"process loopback unavailable: 0x{act_hr.value & 0xFFFFFFFF:08X}")
        finally:
            _release(op)
        client = ctypes.c_void_p()
        _method(unk, 0, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
            ctypes.byref(IID_IAudioClient), ctypes.byref(client))
        _release(unk)
        self._start(client, 0x00020000)  # LOOPBACK

    def _start(self, client, extra_flags):
        """Run an audio client as a 48 kHz 16-bit stereo capture stream (Windows converts
        from whatever the device itself uses)."""
        self.client = client
        fmt = _WAVEFORMATEX(1, 2, RATE, RATE * 4, 4, 16, 0)  # 16-bit stereo PCM
        flags = extra_flags | 0x00040000 | 0x80000000 | 0x08000000  # EVENTCALLBACK | AUTOCONVERTPCM | good resampling
        _method(client, 3, ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong,
                ctypes.POINTER(_WAVEFORMATEX), ctypes.c_void_p)(0, flags, 2_000_000, 0, ctypes.byref(fmt), None)
        k32 = ctypes.windll.kernel32
        k32.CreateEventW.restype = wintypes.HANDLE
        self.event = k32.CreateEventW(None, False, False, None)
        _method(client, 13, wintypes.HANDLE)(self.event)
        cap = ctypes.c_void_p()
        _method(client, 14, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
            ctypes.byref(IID_IAudioCaptureClient), ctypes.byref(cap))
        self.capture = cap
        self._next = _method(cap, 5, ctypes.POINTER(ctypes.c_uint32))
        self._get = _method(cap, 3, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32),
                            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.c_void_p)
        self._rel = _method(cap, 4, ctypes.c_uint32)
        _method(client, 10)()  # Start

    def read(self, timeout_ms=100):
        """All audio available right now, as float32 stereo frames (may be empty)."""
        ctypes.windll.kernel32.WaitForSingleObject(wintypes.HANDLE(self.event), timeout_ms)
        chunks = []
        n = ctypes.c_uint32()
        while True:
            self._next(ctypes.byref(n))
            if n.value == 0:
                break
            data, frames, flags = ctypes.c_void_p(), ctypes.c_uint32(), wintypes.DWORD()
            self._get(ctypes.byref(data), ctypes.byref(frames), ctypes.byref(flags), None, None)
            f = frames.value
            if flags.value & 0x2 or not data.value:  # AUDCLNT_BUFFERFLAGS_SILENT
                chunks.append(np.zeros((f, 2), np.float32))
            else:
                raw = np.frombuffer(ctypes.string_at(data.value, f * 4), np.int16)
                chunks.append(raw.reshape(-1, 2).astype(np.float32) / 32768.0)
            self._rel(f)
        return np.concatenate(chunks) if chunks else None

    def close(self):
        try:
            if self.client:
                _method(self.client, 11)()  # Stop
        except OSError:
            pass
        _release(self.capture)
        _release(self.client)
        self.capture = self.client = None
        if self.event:
            ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(self.event))
            self.event = None


class DeviceCapture(ProcessLoopback):
    """Capture from a recording device through Echo's own WASAPI code. Any device format works
    (soundcard only takes 32-bit float ones), and Windows holds 200 ms for us instead of 21, so
    a busy moment doesn't cost any sound."""

    def __init__(self, device):
        super().__init__(0, False)
        self.device = device

    def open(self):
        from soundcard import mediafoundation as mf
        pp = self.device._audio_client()          # we own this reference; close() releases it
        client = ctypes.c_void_p(int(mf._ffi.cast("uintptr_t", pp[0])))
        try:
            self._start(client, 0)
        except Exception:
            self.close()
            raise


class _SoundcardMic:
    def __init__(self, device):
        self.rec = device.recorder(samplerate=RATE, channels=1, blocksize=1024)
        self.rec.__enter__()

    def read(self, timeout_ms=0):
        a = self.rec.record(numframes=None)
        return _stereo(a) if a is not None and len(a) else None

    def close(self):
        try:
            self.rec.__exit__(None, None, None)
        except Exception:
            pass


def open_mic(device):
    """An open stream from this microphone with read() -> float32 stereo frames or None, and
    close(). Tries Echo's own WASAPI code first, then soundcard."""
    cap = DeviceCapture(device)
    try:
        cap.open()
        return cap
    except Exception as e:
        log.info("microphone %r: Echo's own audio code can't open it (%s: %s); trying soundcard",
                 device.name, type(e).__name__, e)
    return _SoundcardMic(device)


# ----------------------------------------------------------------------------
# Source threads
# ----------------------------------------------------------------------------
class Source:
    def __init__(self, ring, stop):
        self.ring, self.stop = ring, stop
        self.alive = threading.Event()
        self.thread = threading.Thread(target=self._guarded, daemon=True, name=type(self).__name__)

    def start(self):
        self.thread.start()
        return self

    def _guarded(self):
        # Every audio thread joins COM itself, so it keeps working after the thread that
        # first loaded soundcard has gone (e.g. when recording restarts after a settings change).
        ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        audio_priority()
        while not self.stop.is_set():
            try:
                self.run()
            except Exception:
                log.exception("%s failed; retrying", type(self).__name__)
            if self.stop.wait(1.0):
                break


class SystemLoopback(Source):
    """Everything playing on the default speakers/headset."""

    def run(self):
        import soundcard as sc
        spk = sc.default_speaker()
        dev = sc.get_microphone(spk.id, include_loopback=True)
        with dev.recorder(samplerate=RATE, channels=2, blocksize=1024) as rec:
            last_check = time.monotonic()
            while not self.stop.is_set():
                data = rec.record(numframes=None)
                if data is not None and len(data):
                    self.ring.push(_stereo(data))
                else:
                    time.sleep(0.015)
                if time.monotonic() - last_check > 2:
                    last_check = time.monotonic()
                    if sc.default_speaker().id != spk.id:
                        log.info("default speaker changed")
                        return


class AppLoopback(Source):
    """Everything except one app (include=False) or only that app (include=True), from EVERY
    output device (the normal loopback only hears the default speakers/headset)."""

    def __init__(self, ring, stop, pid, include):
        super().__init__(ring, stop)
        self.pid, self.include = pid, include
        self.failures = 0

    def run(self):
        cap = ProcessLoopback(self.pid, self.include)
        try:
            cap.open()
        except OSError:
            self.failures += 1
            if not self.include and self.failures >= 2:
                # Windows too old for per-app capture: fall back to the default speakers
                log.warning("per-app capture unavailable; recording the default speakers instead")
                return SystemLoopback.run(self)
            raise
        log.info("process loopback %s pid %s", "including" if self.include else "excluding", self.pid)
        try:
            while not self.stop.is_set():
                time.sleep(0.02)           # Windows delivers 10 ms packets; take two per wake-up
                a = cap.read(0)
                if a is not None and len(a):
                    self.ring.push(a)
        finally:
            cap.close()


class Microphone(Source):
    def __init__(self, ring, stop, name=""):
        super().__init__(ring, stop)
        self.name = name

    def _device(self, sc):
        if self.name:
            for m in sc.all_microphones():
                if m.name == self.name:
                    return m
            log.info("microphone %r not found; using the Windows default", self.name)
        return sc.default_microphone()

    def run(self):
        import soundcard as sc
        mic = self._device(sc)
        # the chosen mic was missing (unplugged, or resetting for a moment): the Windows default
        # stands in, and the chosen one takes over again as soon as it's back
        standin = bool(self.name) and mic.name != self.name
        stream = open_mic(mic)
        try:
            last_check = time.monotonic()
            while not self.stop.is_set():
                data = stream.read(0)
                if data is not None and len(data):
                    self.ring.push(data)
                else:
                    time.sleep(0.015)
                if time.monotonic() - last_check > 2:
                    last_check = time.monotonic()
                    if (not self.name or standin) and sc.default_microphone().id != mic.id:
                        log.info("default microphone changed")
                        return
                    if standin and any(m.name == self.name for m in sc.all_microphones()):
                        log.info("microphone %r is back", self.name)
                        return
        finally:
            stream.close()


class MicMeter:
    """Live input level of a microphone, for the meter in Settings (nothing is kept)."""

    def __init__(self, name=""):
        self.name = name
        self.level = 0.0
        self.stop = threading.Event()
        threading.Thread(target=self._run, daemon=True, name="micmeter").start()

    def _run(self):
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            import soundcard as sc
            mic = Microphone(None, None, self.name)._device(sc)
            stream = open_mic(mic)
            try:
                got, last = [], time.monotonic()
                while not self.stop.is_set():
                    a = stream.read(0)
                    if a is not None and len(a):
                        got.append(a)
                    if time.monotonic() - last < 0.05:  # one meter step per 50 ms
                        time.sleep(0.01)
                        continue
                    last = time.monotonic()
                    a = np.concatenate(got) if got else np.zeros((0, 2), np.float32)
                    got = []
                    rms = float(np.sqrt(np.mean(np.square(a)))) if len(a) else 0.0
                    db = 20 * np.log10(max(rms, 1e-6))          # -120 .. 0 dB
                    target = min(1.0, max(0.0, (db + 60) / 60))  # -60 dB -> 0, 0 dB -> 1
                    self.level = max(target, self.level * 0.8)   # quick rise, gentle fall
            finally:
                stream.close()
        except Exception:
            log.exception("mic meter failed")
            self.level = -1.0  # shown as "can't open this mic"

    def close(self):
        self.stop.set()


# ----------------------------------------------------------------------------
# The engine
# ----------------------------------------------------------------------------
class _Channel:
    """One input of the mix whose source can be swapped while recording (e.g. when Discord
    starts or quits)."""

    def __init__(self, engine, name):
        self.engine, self.name = engine, name
        self.ring = Ring()
        self.key = None
        self._stop = None

    def set(self, key):
        if key == self.key:
            return
        if self._stop:
            self._stop.set()
        self.ring.clear()
        self.key = key
        self._stop = threading.Event()
        stop = _Either(self.engine.stop, self._stop)
        kind = key[0]
        if kind == "system":
            SystemLoopback(self.ring, stop).start()
        elif kind in ("exclude", "include"):
            AppLoopback(self.ring, stop, key[1], kind == "include").start()
        elif kind == "mic":
            Microphone(self.ring, stop, key[1]).start()
        log.info("audio %s: %s", self.name, key)

    def close(self):
        if self._stop:
            self._stop.set()


class AudioEngine:
    """Mixes up to three channels into one stream for ffmpeg:
         game    - everything you hear except voice-chat apps (from every output device)
         friends - only the voice-chat app (Discord), whichever output it uses
         mic     - your microphone
    Runs until `stop` is set or ffmpeg stops reading. `write` receives raw s16le stereo."""

    def __init__(self, write, stop, game=True, friends=False, mic=False, mic_gain=1.0, mic_name="",
                 start=None):
        self.write, self.stop = write, stop
        self.start = start     # time.monotonic() the sound counts from (else: when ffmpeg first reads)
        self.use_game, self.use_friends, self.use_mic = game, friends, mic
        self.mic_gain, self.mic_name = mic_gain, mic_name
        self.game = _Channel(self, "game")
        self.friends = _Channel(self, "friends")
        self.mic = _Channel(self, "mic")
        self.own_pid = ctypes.windll.kernel32.GetCurrentProcessId()

    def _update(self):
        if self.use_game:
            # everything you hear, voice chat included, from every output device; excluding
            # Echo itself (which plays nothing) is what makes Windows capture all devices
            self.game.set(("exclude", self.own_pid))
        if self.use_friends:
            pid = voice_app_pid()
            self.friends.set(("include", pid) if pid else ("none",))

    def run(self):
        # Sync: this write only returns once ffmpeg reads audio, which is when its video
        # starts too. Sources open after that, so start-up delay can't shift the sound.
        self.write(bytes(8192))
        # Load soundcard here, on a thread that has not joined COM yet (soundcard's import
        # treats "already joined" as an error), before any source thread uses it.
        import soundcard  # noqa: F401
        audio_priority()
        self._update()
        limit = Limiter()
        if self.use_mic:
            self.mic.set(("mic", self.mic_name))
        t0 = time.monotonic() if self.start is None else self.start
        produced = 0 if self.start is None else 8192 // 4    # (that first silence counts from start)
        last_check = t0
        try:
            while not self.stop.is_set():
                now = time.monotonic()
                due = int((now - t0 - CUSHION - LAG) * RATE)
                while produced + CHUNK <= due:
                    out = np.zeros((CHUNK, 2), np.float32)
                    if self.use_game:
                        out += self.game.ring.take(CHUNK)
                    if self.use_friends:
                        out += self.friends.ring.take(CHUNK)
                    if self.use_mic:
                        out += self.mic.ring.take(CHUNK) * self.mic_gain
                    self.write((limit(out) * 32767).astype("<i2").tobytes())
                    produced += CHUNK
                if now - last_check > 3:      # Discord started or quit: switch sources
                    last_check = now
                    self._update()
                # sleep until the next piece is due (instead of waking every few ms)
                wait = t0 + CUSHION + LAG + (produced + CHUNK) / RATE - time.monotonic()
                time.sleep(min(0.02, max(0.002, wait)))
        finally:
            for ch in (self.game, self.friends, self.mic):
                ch.close()


class _Either:
    """Looks like a threading.Event that is set when either of two events is set."""

    def __init__(self, a, b):
        self.a, self.b = a, b

    def is_set(self):
        return self.a.is_set() or self.b.is_set()

    def wait(self, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.is_set():
                return True
            time.sleep(0.05)
        return self.is_set()


def microphone_names():
    """Names of all recording devices, for the Settings list."""
    try:
        import soundcard as sc
        return [m.name for m in sc.all_microphones()]
    except Exception:
        log.exception("could not list microphones")
        return []
