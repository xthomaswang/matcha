"""Read-only macOS counters. One sampler serves both the page and menu bar."""
from __future__ import annotations

import ctypes
import datetime as dt
import json
import logging
import math
import os
import re
import struct
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, NamedTuple


def run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def parse_gpu(text: str) -> tuple[int | None, float | None]:
    use = re.search(r'"Device Utilization %"=(\d+)', text)
    mem = re.search(r'"In use system memory"=(\d+)', text)
    return (int(use.group(1)) if use else None), (round(int(mem.group(1)) / 2**30, 1) if mem else None)


HOST_CPU_LOAD_INFO = 3
HOST_CPU_LOAD_INFO_COUNT = 4
_libsystem = None
_prev_cpu_ticks: tuple[int, int, int, int] | None = None


def _mach_host_statistics() -> Any:
    global _libsystem
    if _libsystem is None:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        lib.mach_host_self.restype = ctypes.c_uint32
        lib.host = lib.mach_host_self()
        lib.host_statistics.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        lib.host_statistics.restype = ctypes.c_int
        _libsystem = lib
    return _libsystem


def _read_cpu_ticks() -> tuple[int, int, int, int] | None:
    try:
        lib = _mach_host_statistics()
        info = (ctypes.c_uint32 * HOST_CPU_LOAD_INFO_COUNT)()
        count = ctypes.c_uint32(HOST_CPU_LOAD_INFO_COUNT)
        rc = lib.host_statistics(lib.host, HOST_CPU_LOAD_INFO, info, ctypes.byref(count))
        if rc != 0:
            return None
        return (int(info[0]), int(info[1]), int(info[2]), int(info[3]))
    except (OSError, AttributeError):
        return None


def cpu_pct_from_ticks(prev: tuple[int, int, int, int], cur: tuple[int, int, int, int]) -> float | None:
    d = [((c - p) & 0xFFFFFFFF) for p, c in zip(prev, cur)]
    total = sum(d)
    if total <= 0:
        return None
    return round(100.0 * (total - d[2]) / total, 1)


def sample_cpu() -> float | None:
    global _prev_cpu_ticks
    cur = _read_cpu_ticks()
    if cur is None:
        return None
    if _prev_cpu_ticks is None:
        _prev_cpu_ticks = cur
        time.sleep(0.2)
        cur = _read_cpu_ticks()
        if cur is None:
            return None
    pct = cpu_pct_from_ticks(_prev_cpu_ticks, cur)
    _prev_cpu_ticks = cur
    return pct


# --- power, no root: IOReport (CPU, GPU, ANE) + SMC (DRAM, whole machine) through ctypes ---
# macOS 27 gates the per-block "Energy Model" counters (CPU, ANE, DRAM read 0 for a process without the entitlement; only
# "GPU Energy" flows). So CPU watts come from the PMP "Energy" histograms (as mactop does), DRAM and the whole machine from
# SMC keys (PZDn, PSTR), and the Neural Engine, which has no watts channel left, from its PMP "AF BW" memory-traffic histograms.
_CF = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_IOREPORT, _IOKIT = "/usr/lib/libIOReport.dylib", "/System/Library/Frameworks/IOKit.framework/IOKit"
_V, _U32 = ctypes.c_void_p, ctypes.c_uint32
_ENERGY_UNITS = {"mJ": 1e-3, "uJ": 1e-6, "nJ": 1e-9}


class _SMCData(ctypes.Structure):  # AppleSMC's SMCKeyData_t (80 bytes); vers, plimit and attr are padding for us
    _fields_ = [("key", _U32), ("vers", ctypes.c_char * 8), ("plimit", ctypes.c_char * 16), ("size", _U32), ("type", _U32),
                ("attr", ctypes.c_char * 4), ("result", ctypes.c_uint8), ("status", ctypes.c_uint8), ("cmd", ctypes.c_uint8),
                ("index", _U32), ("bytes", ctypes.c_ubyte * 32)]


def _lib(path: str, protos: dict[str, tuple[Any, list[Any]]]) -> Any:
    lib = ctypes.CDLL(path)
    for name, (res, args) in protos.items():
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = res, args
    return lib


class Power:
    """IOReport subscription made once; each read() is the delta since the previous read (the first one waits 0.2 s)."""

    def __init__(self) -> None:
        self.cf = _lib(_CF, {
            "CFStringCreateWithCString": (_V, [_V, ctypes.c_char_p, _U32]), "CFDictionaryGetValue": (_V, [_V, _V]),
            "CFDictionaryCreateMutableCopy": (_V, [_V, ctypes.c_long, _V]), "CFArrayGetCount": (ctypes.c_long, [_V]),
            "CFArrayGetValueAtIndex": (_V, [_V, ctypes.c_long]), "CFRelease": (None, [_V]),
            "CFStringGetCString": (ctypes.c_bool, [_V, ctypes.c_char_p, ctypes.c_long, _U32])})
        self.ior = _lib(_IOREPORT, {
            "IOReportCopyChannelsInGroup": (_V, [_V, _V, ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint64]),
            "IOReportMergeChannels": (None, [_V, _V, _V]),
            "IOReportCreateSubscription": (_V, [_V, _V, ctypes.POINTER(_V), ctypes.c_uint64, _V]),
            "IOReportCreateSamples": (_V, [_V, _V, _V]), "IOReportCreateSamplesDelta": (_V, [_V, _V, _V]),
            "IOReportChannelGetGroup": (_V, [_V]), "IOReportChannelGetSubGroup": (_V, [_V]),
            "IOReportChannelGetChannelName": (_V, [_V]), "IOReportChannelGetUnitLabel": (_V, [_V]),
            "IOReportSimpleGetIntegerValue": (ctypes.c_int64, [_V, ctypes.c_int32]),
            "IOReportStateGetCount": (ctypes.c_int32, [_V]), "IOReportStateGetNameForIndex": (_V, [_V, ctypes.c_int32]),
            "IOReportStateGetResidency": (ctypes.c_int64, [_V, ctypes.c_int32])})
        self.channels_key = self._str("IOReportChannels")
        want = [("Energy Model", None)] + [(f"PMP{d}", s) for d in ("", *range(8)) for s in ("Energy", "AF BW")]
        merged = None
        for group, sub in want:  # PMP is split per die on big chips: PMP0, PMP1, ...; absent ones come back empty
            group_key = self._str(group)
            sub_key = self._str(sub) if sub else None
            chans = self.ior.IOReportCopyChannelsInGroup(group_key, sub_key, 0, 0, 0)
            self.cf.CFRelease(group_key)
            if sub_key:
                self.cf.CFRelease(sub_key)
            if chans:
                arr = self.cf.CFDictionaryGetValue(chans, self.channels_key)
                if arr and self.cf.CFArrayGetCount(arr):
                    if merged is None:
                        merged = self.cf.CFDictionaryCreateMutableCopy(None, 0, chans)
                    else:
                        self.ior.IOReportMergeChannels(merged, chans, None)
                self.cf.CFRelease(chans)
        self.subbed = _V()
        self.sub = self.ior.IOReportCreateSubscription(None, merged, ctypes.byref(self.subbed), 0, None) if merged else None
        if merged:
            self.cf.CFRelease(merged)
        if not self.sub or not self.subbed:
            raise OSError("IOReport subscription failed")
        self.prev: Any = None
        self.prev_at = 0.0
        self.gated = False  # latched once the Energy Model's per-block counters read 0 beside live PMP CPU power
        self.smc = self._smc_open()

    def _str(self, text: str) -> Any:
        return self.cf.CFStringCreateWithCString(None, text.encode(), 0x08000100)

    def _py(self, ref: Any) -> str:
        buf = ctypes.create_string_buffer(128)
        return buf.value.decode() if ref and self.cf.CFStringGetCString(ref, buf, 128, 0x08000100) else ""

    def _smc_open(self) -> Any:
        try:
            iok = _lib(_IOKIT, {"IOServiceMatching": (_V, [ctypes.c_char_p]), "IOServiceGetMatchingService": (_U32, [_U32, _V]),
                                "IOServiceOpen": (ctypes.c_int, [_U32, _U32, _U32, ctypes.POINTER(_U32)]),
                                "IOConnectCallStructMethod": (ctypes.c_int, [_U32, _U32, _V, ctypes.c_size_t, _V, ctypes.POINTER(ctypes.c_size_t)])})
            libsys = _lib("/usr/lib/libSystem.B.dylib", {"mach_task_self": (_U32, [])})
            conn = _U32()
            if iok.IOServiceOpen(iok.IOServiceGetMatchingService(0, iok.IOServiceMatching(b"AppleSMC")), libsys.mach_task_self(), 0, ctypes.byref(conn)):
                return None
            return iok, conn.value
        except (OSError, AttributeError):
            return None

    def smc_watts(self, key: str) -> float | None:
        """One SMC float key in watts, or None (no SMC, key missing, not a float, implausible)."""
        if not self.smc:
            return None
        iok, conn = self.smc

        def call(cmd: int, size: int = 0) -> _SMCData | None:
            req, out, n = _SMCData(key=int.from_bytes(key.encode(), "big"), cmd=cmd, size=size), _SMCData(), ctypes.c_size_t(ctypes.sizeof(_SMCData))
            rc = iok.IOConnectCallStructMethod(conn, 2, ctypes.byref(req), ctypes.sizeof(req), ctypes.byref(out), ctypes.byref(n))
            return None if rc or out.result else out

        info = call(9)  # key info (type, size), then the bytes
        data = info and info.type == int.from_bytes(b"flt ", "big") and call(5, info.size)
        w = struct.unpack("<f", bytes(data.bytes[:4]))[0] if data else None
        return w if w is not None and 0 < w <= 1000 else None

    def read(self) -> dict[str, Any]:
        """{"cpu","gpu","ane","dram","system": watts or None, "ane_gbs": Neural Engine memory traffic or None}."""
        ior, cf = self.ior, self.cf
        cur, at = ior.IOReportCreateSamples(self.sub, self.subbed, None), time.monotonic()
        if not cur:
            raise OSError("IOReport sample unavailable")
        if self.prev is None:
            self.prev, self.prev_at = cur, at
            time.sleep(0.2)
            cur, at = ior.IOReportCreateSamples(self.sub, self.subbed, None), time.monotonic()
        if not cur:
            raise OSError("IOReport sample unavailable")
        delta = ior.IOReportCreateSamplesDelta(self.prev, cur, None)
        secs = max(at - self.prev_at, 0.05)
        cf.CFRelease(self.prev)
        self.prev, self.prev_at = cur, at
        if not delta:
            raise OSError("IOReport delta unavailable")
        try:
            return self._watts(delta, secs)
        finally:
            cf.CFRelease(delta)

    def _watts(self, delta: Any, secs: float) -> dict[str, Any]:
        ior, cf = self.ior, self.cf
        arr = cf.CFDictionaryGetValue(delta, self.channels_key)
        if not arr:
            raise OSError("IOReport counters unavailable")
        em: dict[str, float] = {}
        pmp_cpu = 0.0
        ane_gbs = None
        for i in range(cf.CFArrayGetCount(arr)):
            ch = cf.CFArrayGetValueAtIndex(arr, i)
            group, name = self._py(ior.IOReportChannelGetGroup(ch)), self._py(ior.IOReportChannelGetChannelName(ch))
            if group == "Energy Model":
                key = ("cpu_typed" if re.search(r"[EPMepm]CPUs? Energy", name) else "cpu") if "CPU Energy" in name \
                    else "gpu" if name == "GPU Energy" else "ane" if "ANE" in name else "dram" if name.startswith("DRAM") else None
                if key:
                    unit = _ENERGY_UNITS.get(self._py(ior.IOReportChannelGetUnitLabel(ch)), 1e-6)
                    em[key] = em.get(key, 0.0) + ior.IOReportSimpleGetIntegerValue(ch, 0) * unit / secs
                continue
            sub = self._py(ior.IOReportChannelGetSubGroup(ch))
            cpu_chan = sub == "Energy" and re.fullmatch(r"[A-Z]ACC\d*( SRAM)?", name)
            if cpu_chan or (sub == "AF BW" and name.startswith("ANE") and name.endswith("RD+WR")):
                # residency-weighted mean of the histogram bins ("  14W", " 2GB/s"); the lowest bin is the floor and counts 0
                rows = [(ior.IOReportStateGetNameForIndex(ch, s), ior.IOReportStateGetResidency(ch, s)) for s in range(ior.IOReportStateGetCount(ch))]
                total = sum(r for _, r in rows)
                mean = sum(float(re.match(r"\s*[\d.]+", self._py(n)).group()) * r for n, r in rows[1:]) / total if total > 0 else 0.0
                if cpu_chan:
                    pmp_cpu += mean
                else:
                    ane_gbs = (ane_gbs or 0) + mean
        # The Energy Model's per-block counters read 0, but advance over odd partial windows while an entitled sampler runs (Activity
        # Monitor open: one sample read CPU 2900 W), so once seen the gate stays shut, as in mactop.
        self.gated = self.gated or em.get("cpu", em.get("cpu_typed", 0.0)) <= 0 < pmp_cpu
        gated = self.gated
        dram = sum(w for w in (self.smc_watts(f"PZD{n}") for n in range(1, 9)) if w) if gated else em.get("dram")
        watts = {"cpu": pmp_cpu if gated else em.get("cpu") or em.get("cpu_typed"), "gpu": em.get("gpu"),
                 "ane": None if gated else em.get("ane"), "dram": dram or None, "system": self.smc_watts("PSTR")}
        return {**{k: None if v is None or v < 0 or not math.isfinite(v) else round(v, 2) for k, v in watts.items()},
                "ane_gbs": None if ane_gbs is None else round(ane_gbs, 2)}


_power: Power | None = None
_power_unavailable = False
NO_POWER: dict[str, Any] = {k: None for k in ("cpu", "gpu", "ane", "dram", "system", "ane_gbs")}


def sample_power() -> dict[str, Any]:
    """Power readings since the previous call; all None when IOReport is unavailable. Never raises."""
    global _power, _power_unavailable
    if _power_unavailable:
        return dict(NO_POWER)
    try:
        if _power is None:
            _power = Power()
        return _power.read()
    except (OSError, AttributeError, ValueError, TypeError, ctypes.ArgumentError):
        _power_unavailable = _power is None
        return dict(NO_POWER)


class Process(NamedTuple):
    parent: int
    app: str  # the program at the top of its process tree, below launchd; for a service, the one that asked for it
    groups: tuple[int, ...]  # its process group, those of its ancestors, then the ones it has left
    seconds: float  # CPU time used, with that of its children that have ended


_rusage = None


def _cpu_seconds(pid: int) -> float | None:
    """CPU time of a process and its ended children, or None: it has ended or belongs to another user."""
    global _rusage
    if _rusage is None:
        lib = _lib("/usr/lib/libSystem.B.dylib", {"proc_pid_rusage": (ctypes.c_int, [ctypes.c_int, ctypes.c_int, _V]),
                                                  "mach_timebase_info": (ctypes.c_int, [_V])})
        base = (_U32 * 2)()
        lib.mach_timebase_info(base)
        _rusage = lib.proc_pid_rusage, base[0] / base[1] / 1e9
    call, tick = _rusage
    info = (ctypes.c_uint64 * 18)()  # rusage_info_v1: own user and system time at 2 and 3, the children's at 12 and 13
    return None if call(pid, 1, info) else (info[2] + info[3] + info[12] + info[13]) * tick


_ask = None


def _responsible(pid: int) -> int:
    """The process macOS started this one for, such as the program that opened a virtual machine; itself or -1 if none."""
    global _ask
    if _ask is None:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        _ask = getattr(lib, "responsibility_get_pid_responsible_for_pid", lambda pid: -1)  # not a public call
    return int(_ask(pid))


def _seconds(clock: str) -> float:
    days, _, clock = clock.rpartition("-")
    total = 0.0
    for part in clock.split(":"):
        total = total * 60 + float(part)
    return total + 86400 * int(days or 0)


def parse_ps(text: str, before: dict[int, Process]) -> dict[int, Process]:
    """The processes in `ps -Ao pid=,ppid=,pgid=,time=,comm=`; `before` is the previous reading."""
    rows = {int(f[0]): f for f in (line.split(None, 4) for line in text.splitlines()) if len(f) == 5}
    alive = {int(f[2]) for f in rows.values()}
    found: dict[int, Process] = {}

    def add(pid: int) -> Process:
        if pid not in found:
            _, parent, group, clock, command = rows[pid]
            left = [g for g in before[pid].groups if g in alive] if pid in before else []
            used = _cpu_seconds(pid)
            alone = Process(int(parent), Path(command).name, tuple(dict.fromkeys([int(group), *left])),
                            _seconds(clock) if used is None else used)
            found[pid] = alone  # ends the search if two processes lead to each other
            above = int(parent) if int(parent) > 1 else _responsible(pid)
            if above in rows and above not in (pid, 1):
                owner = add(above)
                found[pid] = alone._replace(app=owner.app, groups=tuple(dict.fromkeys([int(group), *owner.groups, *left])))
        return found[pid]

    for pid in rows:
        add(pid)
    return found


def cpu_use(before: dict[int, Process], now: dict[int, Process], secs: float) -> list[tuple[str, tuple[int, ...], float]]:
    """Cores in use between two readings, by program and process groups."""
    used = {pid: p.seconds - (before[pid].seconds if pid in before else 0) for pid, p in now.items()}
    for pid, p in before.items():
        if pid not in now:  # ended: its whole time moved to the parent, which must not count the part from before again
            heir = p.parent
            while heir not in now and heir in before:
                heir = before[heir].parent
            if heir > 1 and heir in now:
                used[heir] -= p.seconds
    total: dict[tuple[str, tuple[int, ...]], float] = {}
    for pid, s in used.items():
        if s > 0:
            key = now[pid].app, now[pid].groups
            total[key] = total.get(key, 0) + s / secs
    return [(*key, cores) for key, cores in total.items()]


def credit_simulators(now: dict[int, Process]) -> None:
    """Count an iOS simulator for the job with a command that names its device: macOS does not record who asked for it.
    Once found, `parse_ps` keeps the link while the job lives."""
    commands = {int(pid): text for pid, text in re.findall(r"^ *(\d+) (.+)$", run(["ps", "-Ao", "pid=,command="]), re.M)}
    for sim, command in commands.items():
        device = re.match(r"launchd_sim .*/Devices/([0-9A-F-]{36})/", command)
        if device and sim in now:
            inside = [pid for pid, p in now.items() if now[sim].groups[0] in p.groups]
            asked = [g for pid, text in commands.items() if device[1] in text and pid in now and pid not in inside
                     for g in now[pid].groups]
            for pid in inside:
                now[pid] = now[pid]._replace(groups=tuple(dict.fromkeys([*now[pid].groups, *asked])))


_processes: tuple[float, dict[int, Process]] | None = None


def sample_processes() -> tuple[list[tuple[str, tuple[int, ...], float]] | None, dict[int, Process]]:
    """CPU use since the last reading and the processes that run now. The use is None on the first and on a failed
    reading; the one after a failed reading covers both intervals."""
    global _processes
    at, before = _processes or (0, {})
    text, clock = run(["ps", "-Ao", "pid=,ppid=,pgid=,time=,comm="]), time.monotonic()
    now = parse_ps(text, before)
    if not now:
        return None, now
    if "launchd_sim" in text:
        credit_simulators(now)
    _processes = clock, now
    return cpu_use(before, now, clock - at) if before else None, now


ANE_CLIENT = re.compile(r'"IOUserClientCreator" = "pid (\d+), ([^"]+)"')


def sample_ane_clients(processes: dict[int, Process]) -> list[dict[str, Any]]:
    """The process groups link a Neural Engine client to a job in the current queue."""
    found = {int(p): n for p, n in ANE_CLIENT.findall(run(["ioreg", "-r", "-c", "H1xANELoadBalancerDirectPathClient", "-w", "0"]))}
    return [{"name": Path(found[p]).name, "groups": processes[p].groups if p in processes else ()} for p in sorted(found)]


def sample() -> dict[str, Any]:
    gpu, gb = parse_gpu(run(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "AGXAccelerator"]))
    power = sample_power()
    traffic = power.pop("ane_gbs")
    parts = [v for k, v in power.items() if k != "system" and v is not None]
    total = power["system"] if power["system"] is not None else (round(sum(parts), 2) if parts else None)
    mem = re.search(r"free percentage: (\d+)%", run(["memory_pressure"]))
    use, processes = sample_processes()
    return {
        "at": time.time(), "cpu": sample_cpu(), "gpu": gpu, "gpu_gb": gb,
        "memory_free_pct": int(mem.group(1)) if mem else None,
        "power_w": power, "total_w": total, "ane_gbs": traffic,
        "use": use, "ane_clients": sample_ane_clients(processes),
    }


INTERVAL = 5
_history: deque[dict[str, Any]] = deque(maxlen=600 // INTERVAL)


def collect(stop: threading.Event, log_dir: Path | None) -> None:
    while not stop.is_set():
        start = time.monotonic()
        try:
            row = sample()
            _history.append(row)
            if log_dir:
                path = log_dir / f"usage-{dt.date.today()}.jsonl"
                counters = {k: v for k, v in row.items() if k not in ("use", "ane_clients")}
                with path.open("a", encoding="utf-8") as f:
                    print(json.dumps(counters), file=f)
        except Exception:
            logging.getLogger(__name__).exception("Failed to sample or log hardware usage")
        stop.wait(max(1, INTERVAL - (time.monotonic() - start)))


def snapshot(jobs: list[dict[str, Any]]) -> dict[str, Any] | None:
    now = time.time()
    rows = [r for r in list(_history) if r["at"] >= now - 600]
    if not rows or now - rows[-1]["at"] > 3 * INTERVAL:
        return None

    def mean(key: str) -> float | None:
        values = [r[key] for r in rows if r["at"] >= now - 60 and r[key] is not None]
        return round(sum(values) / len(values), 1) if values else None

    groups = {j["pgid"]: j for j in jobs if j.get("pgid")}

    def job_of(process_groups: tuple[int, ...]) -> dict[str, Any]:
        return next((groups[g] for g in process_groups if g in groups), {})  # the nearest one

    last = rows[-1].copy()
    last.pop("use")
    use = next((r["use"] for r in reversed(rows) if r["use"] is not None and now - r["at"] <= 3 * INTERVAL), None)
    cores = {} if use is None else {
        j["id"]: 0.0 for j in groups.values()
        if j["state"] in ("RUNNING", "COMPLETING") and (j.get("started_at") or 0) <= last["at"]}
    apps: dict[str, float] = {}  # what runs outside the jobs, each program with everything it started
    for app, process_groups, c in use or ():
        job = job_of(process_groups).get("id")
        if job is None:
            apps[app] = apps.get(app, 0) + c
        elif job in cores:
            cores[job] = round(cores[job] + c, 3)
    top = [{"name": a, "cores": round(c, 2)} for a, c in sorted(apps.items(), key=lambda x: -x[1])[:5]]
    clients = []
    for c in last["ane_clients"]:
        job = job_of(c["groups"])
        clients.append({"name": c["name"], "job": job.get("id"), "job_name": job.get("name")})
    watts = last["power_w"]["ane"] is not None
    return {
        **last, "job_cores": cores, "top": top, "cores": os.cpu_count(), "cpu_1m": mean("cpu"), "gpu_1m": mean("gpu"),
        "ane_clients": clients,
        "hist": [[r["cpu"], r["gpu"], r["power_w"]["ane"] if watts else r["ane_gbs"], r["total_w"], r["memory_free_pct"]]
                 for r in rows],
    }
