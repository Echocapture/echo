"""The report file from Settings > System > "Save a report": one text file to send to whoever is
helping with a problem. It has the PC's parts, Echo's settings and logs, how smooth the newest
clips are, and the app crashes Windows noted this week. It is only saved on this PC: nothing is sent."""
import ctypes
import json
import os
import re
import shutil
import statistics
import subprocess
import time
import winreg
from pathlib import Path

NO_WINDOW = 0x08000000
DISPLAY_CLASS = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"


def _reg(path, name, default=""):
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return default


def _run(args, timeout=20):
    r = subprocess.run(args, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                       creationflags=NO_WINDOW)
    return r.stdout.decode("utf-8", errors="replace")


class _Memory(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32)] + [
        (n, ctypes.c_uint64) for n in ("total", "free", "page_total", "page_free", "v_total", "v_free", "ext")]


def pc_parts(screens, folder):
    nt = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
    out = [f"Windows:    build {_reg(nt, 'CurrentBuild')}.{_reg(nt, 'UBR')} ({_reg(nt, 'DisplayVersion')})",
           f"Processor:  {str(_reg(r'HARDWARE\DESCRIPTION\System\CentralProcessor\0', 'ProcessorNameString')).strip()}"
           f" ({os.cpu_count()} threads)"]
    m = _Memory(dwLength=ctypes.sizeof(_Memory))
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    gb = 1024 ** 3
    out.append(f"Memory:     {m.total / gb:.0f} GB, {m.free / gb:.1f} GB free now; "
               f"with the page file {m.page_total / gb:.0f} GB, {m.page_free / gb:.1f} GB free")
    for i in range(12):
        key = rf"{DISPLAY_CLASS}\{i:04d}"
        name = _reg(key, "DriverDesc")
        if name:
            size = _reg(key, "HardwareInformation.qwMemorySize", 0)
            size = f", {size / gb:.0f} GB" if isinstance(size, int) and size else ""
            out.append(f"Graphics:   {name}{size}, driver {_reg(key, 'DriverVersion')} ({_reg(key, 'DriverDate')})")
    sched = _reg(r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers", "HwSchMode", 0)
    out.append(f"GPU scheduling: {({1: 'off', 2: 'on'}).get(sched, 'default')}")
    smi = shutil.which("nvidia-smi")
    if smi:
        out.append("NVIDIA now: " + _run([smi, "--query-gpu=memory.used,memory.total,utilization.gpu,"
                                          "utilization.encoder,temperature.gpu", "--format=csv,noheader"]).strip())
    out.append("Screens:    " + ", ".join(f"{w}x{h}" for w, h in screens))
    kinds = {2: "removable", 3: "fixed", 4: "network"}
    for what, p in (("Clips go to", Path(folder)), ("Buffer is on", Path(os.environ.get("LOCALAPPDATA", "C:\\")))):
        try:
            kind = kinds.get(ctypes.windll.kernel32.GetDriveTypeW(p.anchor), "?")
            out.append(f"{what}: {p.anchor} ({kind} drive, {shutil.disk_usage(p.anchor).free / gb:.0f} GB free)")
        except OSError as e:
            out.append(f"{what}: {p.anchor} (can't be read: {e.strerror})")
    return "\n".join(out)


def clip_health(ff, path):
    """How evenly a clip's pictures and sound were recorded, from its packets (nothing is decoded)."""
    text = _run([ff, "-v", "error", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                 "-f", "framecrc", "-"], timeout=60)
    base, rows = {}, {0: [], 1: []}
    for line in text.splitlines():
        m = re.match(r"#tb (\d+): (\d+)/(\d+)", line)
        if m:
            base[int(m[1])] = int(m[2]) / int(m[3])
        elif line and line[0] != "#":
            f = [x.strip() for x in line.split(",")]
            if len(f) >= 5 and int(f[0]) in rows:
                rows[int(f[0])].append((int(f[2]) * base.get(int(f[0]), 0), int(f[4])))
    v = sorted(rows[0])
    if len(v) < 30:
        return "too short to check"
    gaps = [b[0] - a[0] for a, b in zip(v, v[1:])]
    length = v[-1][0] - v[0][0]
    usual = statistics.median(s for _, s in v)
    same = sum(s < usual * 0.04 for _, s in v) / len(v)     # tiny = the same picture again
    out = (f"{length:.0f} s, {len(v) / max(length, 0.1):.1f} pictures a second, "
           f"{same:.0%} of them repeats, longest wait {max(gaps) * 1000:.0f} ms, "
           f"{sum(g > 0.05 for g in gaps)} waits over 50 ms")
    a = sorted(rows[1])
    if a:
        ag = [y[0] - x[0] for x, y in zip(a, a[1:])] or [0]
        out += f"; sound: longest gap {max(ag) * 1000:.0f} ms, {sum(g > 0.03 for g in ag)} gaps over 30 ms"
    return out


def crashes():
    """App crashes and graphics driver resets Windows noted in the last 7 days."""
    week = "TimeCreated[timediff(@SystemTime) <= 604800000]"
    out = []
    for log, who, count in (
            ("Application", "Provider[@Name='Application Error' or @Name='Application Hang']", 15),
            ("System", "Provider[@Name='Display' or @Name='nvlddmkm' or @Name='amdkmdag' or @Name='amduw23g' "
                       "or @Name='igfx' or @Name='Microsoft-Windows-WHEA-Logger' "
                       "or @Name='Microsoft-Windows-Resource-Exhaustion-Detector']", 15)):
        xml = _run(["wevtutil", "qe", log, f"/q:*[System[{who} and {week}]]", f"/c:{count}", "/rd:true", "/f:xml"])
        for ev in re.findall(r"<Event .*?</Event>", xml, re.S):
            when = re.search(r"SystemTime=['\"]([^'\"]+)", ev)
            name = re.search(r"Provider Name=['\"]([^'\"]+)", ev)
            num = re.search(r"<EventID[^>]*>(\d+)", ev)
            data = [d.strip() for d in re.findall(r"<Data[^>]*>([^<]*)</Data>", ev) if d.strip()]
            out.append(f"{when[1][:19] if when else '?'} UTC  {name[1] if name else '?'} "
                       f"{num[1] if num else ''}: {' | '.join(data)[:400]}")
    return "\n".join(out) or "none"


def _tail(path, size):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            start = max(0, f.tell() - size)
            f.seek(start)
            text = f.read().decode("utf-8", errors="replace").replace("\r\n", "\n")
        return text.partition("\n")[2] if start else text
    except OSError as e:
        return f"(not there: {e.strerror})"


def private(text):
    """Take the Windows user name and the PC's name out."""
    home = str(Path.home())
    for p in (home, home.replace("\\", "/"), home.replace("\\", "\\\\")):
        text = re.sub(re.escape(p), lambda _: "<user folder>", text, flags=re.I)
    for name, to in ((os.environ.get("USERNAME", ""), "<user>"), (os.environ.get("COMPUTERNAME", ""), "<pc>")):
        if len(name) > 2:
            text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", lambda _, to=to: to, text, flags=re.I)
    return text


def make(out, version, cfg, data, ff, screens, folder, clips, state):
    """Write the report to `out`. A part that fails says so, and the rest is still there."""
    def clip_lines():
        return "\n".join(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(Path(c).stat().st_mtime))}  "
                         f"{Path(c).name}\n    {clip_health(ff, c)}" for c in clips) or "no clips"
    parts = [("PC", lambda: pc_parts(screens, folder)),
             ("ECHO NOW", lambda: state),
             ("SETTINGS", lambda: json.dumps(cfg, indent=1, ensure_ascii=False, default=str)),
             ("NEWEST CLIPS", clip_lines),
             ("CRASHES THIS WEEK (Windows)", crashes),
             ("ECHO LOG", lambda: _tail(Path(data) / "log.txt", 600_000)),
             ("CAPTURE LOG", lambda: _tail(Path(data) / "ffmpeg.log", 100_000))]
    text = [f"Echo report, Echo {version}, {time.strftime('%Y-%m-%d %H:%M:%S')}",
            "Saved on this PC only. It has your PC's parts, Echo's settings and logs, and app crashes "
            "Windows noted this week."]
    for title, get in parts:
        try:
            body = get()
        except Exception as e:
            body = f"(couldn't be read: {type(e).__name__}: {e})"
        text.append(f"\n===== {title} =====\n{body}")
    Path(out).write_text(private("\n".join(text)) + "\n", encoding="utf-8-sig")
    return Path(out)
