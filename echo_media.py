# Echo - free game capture for Windows. https://github.com/Echocapture/echo
# Copyright (C) 2026 Echocapture and contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# This program is free software: you can redistribute it and/or modify it under the terms of
# the GNU General Public License as published by the Free Software Foundation, either version 3
# of the License, or (at your option) any later version. It comes WITHOUT ANY WARRANTY; see the
# LICENSE file for details.

"""Echo's media engine: recent captures, thumbnails, muted preview playback, trimming,
cover pictures (reading) and deleting to the Recycle Bin. No UI code lives here."""

import ctypes
import io
import logging
import os
import queue
import re
import subprocess
import threading
import time
from ctypes import wintypes
from pathlib import Path

from PIL import Image

log = logging.getLogger("Echo")
NO_WINDOW = 0x08000000
VIDEO_EXT = {".mp4"}
IMAGE_EXT = {".png", ".jpg", ".jpeg"}
THUMB_W = 480


def _ff(ff, args, timeout=60):
    return subprocess.run([ff, "-hide_banner", "-v", "error", *args], capture_output=True,
                          timeout=timeout, creationflags=NO_WINDOW)


def probe(ff, path):
    """Return (duration seconds, has cover picture, (width, height)) for a video."""
    r = subprocess.run([ff, "-hide_banner", "-i", str(path)], capture_output=True, timeout=20,
                       creationflags=NO_WINDOW)
    err = r.stderr.decode(errors="ignore")
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", err)
    dur = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0
    m = re.search(r"Video:[^\n]*?\b(\d{2,5})x(\d{2,5})\b", err)
    size = (int(m[1]), int(m[2])) if m else (1920, 1080)
    return dur, "(attached pic)" in err, size


def frame_at(ff, path, t, width=THUMB_W, cover=False):
    """One frame of a video as a PIL image (or its cover picture)."""
    if cover:
        args = ["-i", str(path), "-map", "0:v:1"]
    else:
        args = ["-ss", f"{max(0.0, t):.3f}", "-i", str(path), "-map", "0:v:0"]
    args += ["-frames:v", "1", "-vf", f"scale={width}:-2", "-f", "image2pipe", "-c:v", "png", "-"]
    r = _ff(ff, args, timeout=30)
    if not r.stdout:
        return None
    return Image.open(io.BytesIO(r.stdout)).convert("RGB")


def filmstrip(ff, path, dur, count, height):
    """`count` evenly spaced frames, as one wide image (for the trim timeline)."""
    if dur <= 0:
        return None
    rate = count / max(dur, 0.1)
    r = _ff(ff, ["-i", str(path), "-map", "0:v:0", "-an", "-vf",
                 f"fps={rate:.5f},scale=-2:{height},tile={count}x1", "-frames:v", "1",
                 "-f", "image2pipe", "-c:v", "png", "-"], timeout=120)
    return Image.open(io.BytesIO(r.stdout)).convert("RGB") if r.stdout else None


def image_thumb(path, width=THUMB_W):
    with Image.open(path) as im:
        im.draft("RGB", (width, width))
        im = im.convert("RGB")
        return im.resize((width, max(1, round(width * im.height / im.width))), Image.BILINEAR)


def encoder_args(enc, quality):
    """Encoder settings for a re-encode (trim). `enc` is the recorder's encoder: the way it
    captures (amf_direct, qsv_direct, nvenc_cuda...) doesn't matter here, only the brand. The
    graphics-card encoders all take nv12 (Intel's takes nothing else); the CPU one yuv420p."""
    q = str(quality)
    hw = {
        "nvenc": ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", q, "-b:v", "0"],
        "amf": ["-c:v", "h264_amf", "-rc", "cqp", "-qp_i", q, "-qp_p", q],
        "qsv": ["-c:v", "h264_qsv", "-global_quality", q],
    }.get(str(enc or "").split("_")[0])
    if hw:
        return hw + ["-pix_fmt", "nv12"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", q, "-pix_fmt", "yuv420p"]


def safe_replace(src, dst, tries=40):
    """os.replace that waits while another program briefly holds the file (NVIDIA's gallery,
    Windows Search and antivirus all open brand-new videos for a moment)."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.25)


def trim(ff, src, a, b, out, enc, quality):
    """Cut [a, b] seconds of src into a new file. Re-encodes so the cut is frame-exact."""
    tmp = out.with_name(out.name + ".part")

    def run(e):
        return _ff(ff, ["-y", "-ss", f"{a:.3f}", "-i", str(src), "-t", f"{b - a:.3f}",
                        "-map", "0:v:0", "-map", "0:a?", *encoder_args(e, quality),
                        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-f", "mp4", str(tmp)],
                   timeout=3600)
    r = run(enc)
    if (r.returncode != 0 or not tmp.exists()) and encoder_args(enc, quality) != encoder_args("cpu", quality):
        log.warning("trim with %s failed, using the CPU: %s", enc, r.stderr.decode(errors="ignore")[-300:])
        r = run("cpu")      # the graphics card's encoder said no (busy, or an old driver): still trim it
    if r.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise RuntimeError(r.stderr.decode(errors="ignore")[-300:] or "ffmpeg failed")
    safe_replace(tmp, out)


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort),
                ("fAnyOperationsAborted", wintypes.BOOL), ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wintypes.LPCWSTR)]


# FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI | FOF_WANTNUKEWARNING: to the Recycle
# Bin without questions - but if a drive has no Recycle Bin, Windows asks before deleting for good.
RECYCLE_FLAGS = 0x40 | 0x10 | 0x4 | 0x400 | 0x4000


class RecycleCancelled(RuntimeError):
    """The drive has no Recycle Bin, Windows asked to delete for good, and the answer was No."""


def recycle(path):
    """Move a file to the Recycle Bin (it can be restored from there)."""
    op = _SHFILEOPSTRUCTW(None, 3, str(path) + "\0", None, RECYCLE_FLAGS, False, None, None)
    res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if op.fAnyOperationsAborted:
        raise RecycleCancelled("Kept: you chose not to delete it for good.")
    if res != 0 or Path(path).exists():
        raise RuntimeError(f"Couldn't move it to the Recycle Bin (error {res}).")


class Capture:
    def __init__(self, path, mtime):
        self.path = path
        self.mtime = mtime
        self.kind = "video" if path.suffix.lower() in VIDEO_EXT else "image"
        self.dur = 0.0
        self.size = (1920, 1080)
        self.cover = False
        self.thumb = None
        self.ready = False
        self.busy = False      # its length and thumbnail are being read

    @property
    def title(self):
        return self.path.stem


class Gallery:
    """Knows the newest captures and makes their thumbnails in the background."""

    def __init__(self, ff, folders, on_change):
        self.ff = ff
        self.folders = folders  # callable -> list of folders to look in
        self.on_change = on_change
        self._cache = {}
        self._lock = threading.Lock()
        self._todo = queue.Queue()
        self._scan = None             # (when, [(mtime, path), ...]) newest first
        self._scanning = False
        self._gone = set()            # being deleted: already off the list, maybe still on the disk
        threading.Thread(target=self._worker, daemon=True, name="thumbs").start()
        self._rescan()                # know the latest captures before the menu is first opened

    def _scan_files(self):
        files = []
        exts = VIDEO_EXT | IMAGE_EXT

        def scan(folder, depth):
            try:
                with os.scandir(folder) as it:
                    for e in it:
                        if e.is_file() and os.path.splitext(e.name)[1].lower() in exts:
                            files.append((e.stat().st_mtime, Path(e.path)))
                        elif depth and e.is_dir():
                            scan(e.path, depth - 1)  # one level down: the per-game folders
            except OSError:
                pass

        for folder in {Path(f) for f in self.folders()}:
            scan(folder, 1)
        files.sort(reverse=True)
        return files

    def _rescan(self):
        """Walk the save folders in the background. A sleeping external drive can take seconds
        to spin up, and the menu must never wait for that: it shows what it knew, then updates."""
        with self._lock:
            if self._scanning:
                return
            self._scanning = True

        def run():
            try:
                files = self._scan_files()
            finally:
                with self._lock:
                    self._scanning = False
            with self._lock:
                self._gone &= {p for _, p in files}    # really gone now: nothing left to hide
                files = [f for f in files if f[1] not in self._gone]
                old = self._scan[1] if self._scan else None
                self._scan = (time.monotonic(), files)
            if old is None or old[:200] != files[:200]:   # first scan, or something changed
                self.on_change()
        threading.Thread(target=run, daemon=True, name="scan").start()

    def recent(self, n=6, load=True):
        """The newest `n` captures. Answers straight away from the last scan (never touching the
        disk on the UI thread); if that scan is more than a moment old, it's refreshed in the
        background. load=False (the preview's long list) reads no lengths or thumbnails ahead:
        each one is read when it's opened (ensure)."""
        cached = self._scan
        if not cached or time.monotonic() - cached[0] >= 1.5:
            self._rescan()
        files = cached[1] if cached else []
        out = []
        with self._lock:
            for mtime, p in files[:n]:
                c = self._cache.get(p)
                if c is None or c.mtime != mtime:
                    c = Capture(p, mtime)
                    if load:
                        self._cache[p] = c
                        self._todo.put(c)
                out.append(c)
            if len(self._cache) > 40:  # forget old entries so memory stays small
                keep = {c.path for c in out}
                for k in [k for k in self._cache if k not in keep][:len(self._cache) - 40]:
                    del self._cache[k]
        return out

    def prime(self, path, thumb, dur=0.0):
        """Called right after Echo saves something, so it shows up instantly."""
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return
        with self._lock:
            self._gone.discard(Path(path))
        cached = self._scan
        if cached:   # put it at the front of the known list (no need to walk the folders again)
            files = [(mtime, Path(path))] + [f for f in cached[1] if f[1] != Path(path)]
            self._scan = (cached[0], files)
        c = Capture(path, mtime)
        c.thumb, c.dur, c.ready = thumb, dur, thumb is not None
        with self._lock:
            self._cache[path] = c
        if c.ready and (c.kind == "image" or dur):
            c.sized = False    # its picture and length are known; only its size is still read
        self._todo.put(c)
        self.on_change()       # a menu that's open shows it as the latest straight away

    def hide(self, path):
        """You deleted this one: off the list at once, while the file is still being moved."""
        with self._lock:
            self._gone.add(path)
            if self._scan:
                self._scan = (self._scan[0], [f for f in self._scan[1] if f[1] != path])

    def unhide(self, path):
        """It couldn't be deleted (or you said No): back on the list."""
        with self._lock:
            self._gone.discard(path)
        self._rescan()

    def refresh(self, c):
        """Re-read one capture (after its cover changed or it was deleted)."""
        cached = self._scan
        if cached:
            files = []
            for mtime, p in cached[1]:
                if p == c.path:
                    try:
                        mtime = p.stat().st_mtime      # cover changed: new time
                    except OSError:
                        continue                       # deleted: drop it
                files.append((mtime, p))
            files.sort(key=lambda f: f[0], reverse=True)
            self._scan = (cached[0], files)
        with self._lock:
            self._cache.pop(c.path, None)
        self._rescan()

    def ensure(self, c):
        """Read this capture's length and thumbnail now, ahead of the queue (it's being opened)."""
        if not c.ready and not c.busy:
            c.busy = True
            threading.Thread(target=self._load, args=(c,), daemon=True, name="thumb-now").start()

    def _worker(self):
        while True:
            c = self._todo.get()
            if c.ready and not getattr(c, "sized", True):
                c.sized = True
                try:
                    if c.kind == "video":
                        c.size = probe(self.ff, c.path)[2]
                    else:
                        with Image.open(c.path) as im:
                            c.size = im.size
                except Exception:
                    pass
            elif not c.ready and not c.busy:
                c.busy = True
                self._load(c)

    def _load(self, c):
        try:
            if c.kind == "video":
                c.dur, c.cover, c.size = probe(self.ff, c.path)
                if c.thumb is None:
                    c.thumb = frame_at(self.ff, c.path, 0, cover=True) if c.cover else None
                    if c.thumb is None:
                        c.thumb = frame_at(self.ff, c.path, max(0.0, c.dur - 0.5))
            elif c.thumb is None:
                c.thumb = image_thumb(c.path)
                with Image.open(c.path) as im:
                    c.size = im.size
        except Exception:
            log.exception("thumbnail failed for %s", c.path)
        c.ready = True
        self.on_change()


# Clips are decoded on the processor for the preview: it starts twice as fast as the graphics
# card's decoder, and takes no graphics memory from a game that is still running (NVIDIA's took
# up to 1.5 GB while skipping). It stays out of the game's way on the processor, too.
SOFTWARE = ["-threads", str(max(1, min(4, (os.cpu_count() or 4) // 2)))]
BELOW_NORMAL = 0x00004000


class _Ahead:
    """The decoders for one spot in the clip, started before it's clicked: the first picture and
    the first bit of sound are ready, and the rest waits (a full pipe pauses ffmpeg)."""

    def __init__(self, player, t):
        self.player, self.t = player, t
        self.proc = self.aproc = self.buf = None
        self.sound = b""
        self.dead = False
        self.ready, self.sound_ready = threading.Event(), threading.Event()
        threading.Thread(target=self._video, daemon=True, name="ahead").start()
        if player.sound:
            threading.Thread(target=self._audio, daemon=True, name="ahead-sound").start()
        else:
            self.sound_ready.set()

    def _video(self):
        try:
            self.proc = p = self.player._open_video(self.t, None)
            buf = bytearray(self.player.size[0] * self.player.size[1] * 4)
            if not self.dead and self.player._read_into(p.stdout, buf):
                self.buf = buf
        except (OSError, ValueError):
            pass
        finally:
            if self.dead:
                self.cancel()
            self.ready.set()

    def _audio(self):
        try:
            self.aproc = p = self.player._open_audio(self.t, None)
            if not self.dead:
                self.sound = p.stdout.read(AUDIO_CHUNK) or b""
        except (OSError, ValueError):
            pass
        finally:
            if self.dead:
                self.cancel()
            self.sound_ready.set()

    def cancel(self):
        self.dead = True
        for p in (self.proc, self.aproc):
            if p and p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass


def write_sound(out, a):
    """Play float32 stereo frames on a soundcard player. Its own play() hands Windows the whole
    free buffer even when there is less to play, and the rest is leftover memory: a burst of
    static whenever sound starts. This writes exactly what there is."""
    import soundcard.mediafoundation as mf
    a = a.astype("float32", copy=False)
    while len(a):
        n = min(out._render_available_frames(), len(a))
        if n <= 0:
            time.sleep(0.001)
            continue
        data = a[:n].tobytes()
        buf = out._render_buffer(n)
        mf._ffi.memmove(buf[0], data, len(data))
        out._render_release(n)
        a = a[n:]


AUDIO_CHUNK = 4096 * 4      # ~85 ms of 48 kHz stereo 16-bit


class VideoPlayer:
    """Plays a clip muted as raw BGRA frames (decoded by ffmpeg in the background),
    looping between `a` and `b`. The UI reads `.frame` whenever `.frame_id` changes."""

    def __init__(self, ff, path, size, fps=60):
        self.ff, self.path, self.size, self.fps = ff, str(path), size, fps
        self.frame = None
        self.frame_id = 0
        self.pos = 0.0
        self.a, self.b = 0.0, None
        self.paused = False
        self._hold = False
        self._gen = 0
        self._proc = None
        self._aproc = None
        self.volume = 0.8      # 0..1, read live by the sound thread
        self.sound = True
        self._ahead = None
        self._soft = True      # decode on the processor (see SOFTWARE)

    def prepare(self, t, near=0.25):
        """Get ready to play from `t` (the mouse rests there on the seek bar), so a click carries
        on at once. None: not needed any more."""
        old = self._ahead
        if t is not None and old is not None and abs(old.t - t) <= near / 2:
            return
        self._ahead = _Ahead(self, t) if t is not None else None
        if old is not None:
            old.cancel()

    def play(self, a=0.0, b=None, start=None, hold=False, near=0.25):
        """Play from `start` (default `a`), looping between a and b. hold=True shows just the
        frame at `start` and stays paused there, silently (resume with play())."""
        self.a, self.b = a, b
        self.paused = False
        self._hold = hold
        self._gen += 1
        self._kill()
        t = a if start is None else start
        ahead, self._ahead = self._ahead, None
        if ahead is not None:
            if b is None and not hold and abs(ahead.t - t) <= near:
                t = ahead.t
            else:
                ahead.cancel()
                ahead = None
        self.pos = t        # the bar jumps there straight away
        threading.Thread(target=self._run, args=(self._gen, t, ahead), daemon=True, name="player").start()

    def stop(self):
        self.prepare(None)
        self._gen += 1
        self._kill()
        self.frame = None

    def _kill(self):
        for attr in ("_proc", "_aproc"):
            p = getattr(self, attr)
            setattr(self, attr, None)
            if p and p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass

    def _open_audio(self, t, dur):
        args = [self.ff, "-hide_banner", "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", self.path,
                "-map", "0:a:0", "-vn"]
        if dur is not None:
            args += ["-t", f"{max(0.2, dur):.3f}"]
        args += ["-f", "s16le", "-ac", "2", "-ar", "48000", "-"]
        return subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=NO_WINDOW, bufsize=0)

    def _open_video(self, t, dur):
        w, h = self.size
        args = [self.ff, "-hide_banner", "-v", "error", *(SOFTWARE if self._soft else ["-hwaccel", "auto"]),
                "-ss", f"{max(0.0, t):.3f}", "-i", self.path, "-map", "0:v:0", "-an"]
        if dur is not None:
            args += ["-t", f"{max(0.2, dur):.3f}"]
        args += ["-vf", f"fps={self.fps},scale={w}:{h}:force_original_aspect_ratio=decrease,"
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2", "-pix_fmt", "bgra", "-f", "rawvideo", "-"]
        return subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=NO_WINDOW | BELOW_NORMAL, bufsize=0)

    def _audio(self, gen, t, dur, go, ready, ahead=None):
        try:
            self._play_audio(gen, t, dur, go, ready, ahead)
        finally:
            ready.set()      # (no sound in the clip, or no speakers: the picture doesn't wait)

    def _play_audio(self, gen, t, dur, go, ready, ahead):
        """The clip's sound, started together with the first video frame. Pauses with the
        video and follows the volume live. Plays on the default speakers/headset."""
        import ctypes
        import numpy as np
        import soundcard as sc  # load before joining COM: soundcard's import treats that as an error
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            if ahead is not None:
                ahead.sound_ready.wait(10)
            proc = ahead.aproc if ahead is not None and ahead.sound else self._open_audio(t, dur)
        except OSError:
            return
        self._aproc = proc
        # sound gets first call on the CPU, so busy video drawing can't make it stutter
        ctypes.windll.kernel32.SetThreadPriority(ctypes.windll.kernel32.GetCurrentThread(), 2)
        chunk = AUDIO_CHUNK
        try:
            first = ahead.sound if ahead is not None and ahead.sound else proc.stdout.read(chunk)
            if not first:
                return  # the clip has no sound
            with sc.default_speaker().player(samplerate=48000, channels=2, blocksize=1440) as out:
                ready.set()
                while not go.wait(0.05):
                    if gen != self._gen:      # clicked somewhere else meanwhile
                        return
                if gen != self._gen:
                    return
                # 10 ms pieces; the volume glides within each one, so starting, pausing, skipping
                # and the volume bar never click
                size, pending, ended, gain = 480 * 4, first, False, 0.0
                while True:
                    if not ended and len(pending) < 4 * size:
                        more = proc.stdout.read(chunk)
                        ended = not more
                        pending += more or b""
                    piece = pending[:min(size, len(pending) - len(pending) % 4)]
                    if not piece:
                        break
                    live, paused = gen == self._gen, self.paused
                    if live and paused and gain == 0.0:
                        time.sleep(0.01)
                        continue
                    last = ended and len(pending) <= size
                    to = self.volume if live and not paused and not last else 0.0
                    a = np.frombuffer(piece, "<i2").reshape(-1, 2).astype(np.float32) / 32768.0
                    write_sound(out, a * np.linspace(gain, to, len(a), dtype=np.float32)[:, None])
                    gain = to
                    if not live:
                        break
                    if not paused:            # (a piece faded out by a pause is played again after it)
                        pending = pending[size:]
                end = time.monotonic() + 0.2  # let the last piece out before the speakers close
                while out.currentpadding and time.monotonic() < end:
                    time.sleep(0.002)
        except Exception:
            log.exception("preview sound failed")
        finally:
            try:
                proc.kill()
            except OSError:
                pass

    def _read_into(self, stream, buf):
        """Fill buf completely from the pipe; False at the end of the stream."""
        view, got = memoryview(buf), 0
        while got < len(buf):
            n = stream.readinto(view[got:])
            if not n:
                return False
            got += n
        return True

    def _run(self, gen, t, ahead=None):
        # precise timers while a video plays (Windows' default ticks are 15.6 ms, which makes
        # 60 fps frames land unevenly); switched back as soon as playback ends
        winmm = ctypes.windll.winmm
        winmm.timeBeginPeriod(1)
        try:
            self._play_loop(gen, t, ahead)
        finally:
            if ahead is not None and gen != self._gen:
                ahead.cancel()
            winmm.timeEndPeriod(1)

    def _play_loop(self, gen, t, ahead=None):
        w, h = self.size
        nbytes = w * h * 4
        # Three reusable frame buffers instead of a new 5 MB block per frame: the UI shows
        # one while the next is being filled, so memory stays flat during playback.
        bufs = [bytearray(nbytes) for _ in range(3)]
        k = 0
        while gen == self._gen:
            if ahead is not None:
                while not ahead.ready.wait(0.05) and gen == self._gen:
                    pass
                if gen != self._gen:
                    return
                if ahead.buf is None:      # that start failed: start again here
                    ahead.cancel()
                    ahead = None
            soft, dur = self._soft, None if self.b is None else self.b - t
            try:
                p = ahead.proc if ahead is not None else self._open_video(t, dur)
            except OSError:
                return
            self._proc = p
            go, sound_ready = threading.Event(), threading.Event()  # sound and picture start together
            hold, self._hold = getattr(self, "_hold", False), False
            if self.sound and not hold:
                threading.Thread(target=self._audio, daemon=True, name="preview-sound",
                                 args=(gen, t, dur, go, sound_ready, ahead)).start()
            else:
                sound_ready.set()
            start, n, behind = time.perf_counter(), 0, False
            while gen == self._gen:
                if ahead is not None:      # its first picture is here already
                    bufs[k], ahead = ahead.buf, None
                    got = True
                else:
                    got = False
                buf = bufs[k]
                k = (k + 1) % len(bufs)
                try:
                    if not got and not self._read_into(p.stdout, buf):
                        break
                except (OSError, ValueError):
                    break
                if n == 0:
                    sound_ready.wait(0.3)
                    start = time.perf_counter()
                    go.set()
                delay = start + n / self.fps - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
                elif delay < -0.5 and soft and n > 30 and not self.paused:
                    behind = True      # this processor can't keep up with this clip
                    break
                while self.paused and gen == self._gen:
                    time.sleep(0.03)
                    start += 0.03
                if gen != self._gen:
                    break
                self.frame, self.pos = buf, t + n / self.fps
                self.frame_id += 1
                n += 1
                if hold:            # show this one frame, then wait paused
                    hold = False
                    self.paused = True
            try:
                p.kill()
                p.stdout.close()
            except OSError:
                pass
            if behind and gen == self._gen:
                log.info("preview: the processor can't keep up, using the graphics card")
                self._soft = False
                if self._aproc:
                    self._aproc.kill()
                t = self.pos
                continue
            if n == 0 and gen == self._gen:
                if soft:
                    log.info("preview: couldn't decode on the processor, using the graphics card")
                    self._soft = False
                    self._hold = hold
                    continue
                time.sleep(0.3)  # nothing decoded: don't spin
            t = self.a  # loop back to the start of the range
