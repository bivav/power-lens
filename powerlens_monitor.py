#!/usr/bin/env python3
"""
Powerlens monitor: see where your Mac's power goes, app by app, and how much
energy really reaches the battery while charging. It feeds the Powerlens desktop
widget and also serves its own detailed dashboard in the browser.

Usage
  sudo python3 powerlens_monitor.py       Full detail (adds CPU/GPU power via powermetrics)
  python3 powerlens_monitor.py            No sudo: battery, charger and per-app Energy Impact
  python3 powerlens_monitor.py --demo     Simulated data, to preview the dashboard anywhere

Then open http://localhost:8765 in your browser. Press Ctrl+C to stop.
Data is logged to ./power_data/ next to this script (samples.csv, sessions.json),
or to --data-dir if given.

Only Python 3's standard library is used. Nothing is sent anywhere: the
dashboard is served on 127.0.0.1 only.
"""

import argparse
import csv
import json
import math
import os
import plistlib
import random
import re
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HISTORY_SECONDS = 8 * 3600
MAX_POINTS_SENT = 900
W_PER_100_IMPACT = 1.5   # rough: watts for 100 Energy Impact points without sudo
APPS_EVERY_S = 15        # per-app scan (runs `top`, the costly part) every 15 s; battery stays every interval
BASE_SYSTEM_W = 2.0      # screen and system share that is never given to apps


# ---------------------------------------------------------------- helpers

def run(cmd, timeout=20):
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout).stdout
    except Exception:
        return b""


def signed64(v):
    """ioreg reports negative currents as huge unsigned 64-bit numbers."""
    if isinstance(v, int) and v >= 2 ** 63:
        return v - 2 ** 64
    return v


def mw(v):
    v = signed64(v)
    return None if v is None else v / 1000.0


def percentile(values, p):
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1)))))
    return s[k]


def app_name_from_path(path, fallback):
    """Group helper processes under their .app bundle, like Activity Monitor."""
    m = re.search(r"/([^/]+)\.app/", path + "/")
    if m:
        return m.group(1)
    base = os.path.basename(path.strip()) if path else ""
    return base or fallback


# ---------------------------------------------------------------- real Mac data

class MacSource:
    def __init__(self):
        self.is_root = hasattr(os, "geteuid") and os.geteuid() == 0
        self._apps_cache, self._apps_t = [], 0.0
        self._self_last = None

    def apps_cached(self):
        """Re-scan apps only every APPS_EVERY_S; reuse the last scan in between."""
        if not self._apps_cache or time.time() - self._apps_t >= APPS_EVERY_S - 1:   # 1 s slack so a 15 s interval rescans every time
            started = time.time()            # time the scan from its start, so 15 s intervals line up
            self._apps_cache, self._apps_t = self.apps(), started
        return [dict(a) for a in self._apps_cache]

    def battery(self):
        raw = run(["ioreg", "-rn", "AppleSmartBattery", "-a"])
        if not raw:
            return None
        try:
            data = plistlib.loads(raw)
        except Exception:
            return None
        if isinstance(data, list):
            if not data:
                return None
            data = data[0]
        g = data.get

        voltage_mv = g("Voltage") or g("AppleRawBatteryVoltage") or 0
        amperage = signed64(g("Amperage", 0)) or 0          # mA, + charging, - draining
        batt_w = voltage_mv * amperage / 1e6

        tele = g("PowerTelemetryData") or {}
        in_w = mw(tele.get("SystemPowerIn"))
        load_w = mw(tele.get("SystemLoad"))
        loss_w = mw(tele.get("AdapterEfficiencyLoss"))
        external = bool(g("ExternalConnected"))

        if load_w is None:
            if not external:
                load_w = max(-batt_w, 0.0)
            elif in_w is not None:
                load_w = max(in_w - batt_w, 0.0)
        if not external:
            in_w = 0.0 if in_w is None else in_w

        bd = g("BatteryData") or {}       # newer macOS keeps the mAh figures in here
        raw_cur = g("AppleRawCurrentCapacity") or bd.get("RemainingCapacity") or None
        raw_max = (g("AppleRawMaxCapacity") or g("NominalChargeCapacity")
                   or bd.get("NominalChargeCapacity") or bd.get("FullChargeCapacity") or None)
        design = g("DesignCapacity") or bd.get("DesignCapacity") or None
        pct = g("CurrentCapacity")
        max_cap = g("MaxCapacity")
        if pct is not None and max_cap and max_cap > 100:   # Intel Macs report mAh here
            pct = 100.0 * pct / max_cap
        if pct is None and raw_cur and raw_max:
            pct = 100.0 * raw_cur / raw_max

        def minutes(key):
            v = g(key)
            return v if isinstance(v, int) and 0 < v < 65535 else None

        temp = g("Temperature")
        adapter = g("AdapterDetails") or {}
        adapter_name = adapter.get("Name") or adapter.get("Description") or ""
        adapter_w = adapter.get("Watts")

        return {
            "pct": pct,
            "external": external,
            "charging": bool(g("IsCharging")),
            "full": bool(g("FullyCharged")),
            "voltage_v": voltage_mv / 1000.0 if voltage_mv else None,
            "amperage_ma": amperage,
            "batt_w": batt_w,
            "in_w": in_w,
            "load_w": load_w,
            "loss_w": loss_w,
            "raw_cur_mah": raw_cur,
            "raw_max_mah": raw_max,
            "design_mah": design,
            "full_charge_mah": bd.get("FullChargeCapacity") or raw_max,   # what a full charge holds today
            "full_wh": (raw_max * voltage_mv / 1e6) if raw_max and voltage_mv else None,
            "cycles": g("CycleCount"),
            "temp_c": temp / 100.0 if isinstance(temp, int) and temp > 0 else None,
            "adapter_name": adapter_name,
            "adapter_rated_w": adapter_w,
            "minutes_to_full": minutes("AvgTimeToFull"),
            "minutes_to_empty": minutes("AvgTimeToEmpty"),
            "telemetry": bool(tele),
        }

    def apps(self):
        out = run(["top", "-l", "2", "-s", "1", "-o", "power", "-n", "60",
                   "-stats", "pid,cpu,power,command"]).decode("utf-8", "replace")
        block = out.split("Processes:")[-1]     # second sample has real deltas
        procs, seen_header = [], False
        for line in block.splitlines():
            s = line.strip()
            if s.startswith("PID"):
                seen_header = True
                continue
            if not seen_header or not s:
                continue
            m = re.match(r"^(\d+)\S*\s+([\d.]+)\s+([\d.]+)\s+(.*)$", s)
            if m:
                procs.append({"pid": int(m.group(1)), "cpu": float(m.group(2)),
                              "impact": float(m.group(3)), "cmd": m.group(4).strip()})
        if not procs:
            return []

        paths = {}
        ps = run(["ps", "-o", "pid=,comm=", "-p", ",".join(str(p["pid"]) for p in procs)])
        for line in ps.decode("utf-8", "replace").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[0].isdigit():
                paths[int(parts[0])] = parts[1]

        grouped = {}
        me = os.getpid()
        for p in procs:
            path = paths.get(p["pid"], "")
            if p["pid"] == me or path == "/usr/bin/top" or (not path and p["cmd"].startswith("top")):
                continue      # this monitor's own cost is measured exactly below instead
            name = app_name_from_path(path, p["cmd"])
            is_app = bool(re.search(r"\.app/", path + "/"))
            # Electron helpers can rename themselves ("Cursor Helper (Plugin): ..."); group them under the app
            h = re.match(r"^(.+?) Helper\b", name)
            if h and not is_app:
                name, is_app = h.group(1), True
            # background parts of macOS ship as .app bundles in /System/Library; count them as services
            if path.startswith("/System/Library/") and name not in ("Finder", "Spotlight"):
                is_app = False
            a = grouped.setdefault(name, {"name": name, "impact": 0.0, "cpu": 0.0, "procs": 0, "is_app": is_app})
            a["is_app"] = a["is_app"] or is_app
            a["impact"] += p["impact"]
            a["cpu"] += p["cpu"]
            a["procs"] += 1

        # The monitor's own cost, measured exactly: CPU time of this Python process plus every
        # command it ran (top, ioreg, ps), over the time since the last scan. `top` can't see
        # this properly because most of it is kernel time spent on its behalf.
        t = os.times()
        cpu_s, wall = t.user + t.system + t.children_user + t.children_system, time.time()
        if self._self_last:
            pct = (cpu_s - self._self_last[0]) / max(wall - self._self_last[1], 0.1) * 100
            a = grouped.setdefault("Powerlens", {"name": "Powerlens", "impact": 0.0, "cpu": 0.0, "procs": 0, "is_app": True})
            a["impact"] += pct
            a["cpu"] += pct
            a["procs"] += 1
        self._self_last = (cpu_s, wall)
        return list(grouped.values())

    def chip(self):
        if not self.is_root:
            return None
        out = run(["powermetrics", "-i", "1000", "-n", "1",
                   "--samplers", "cpu_power,gpu_power", "-f", "plist"], timeout=15)
        out = out.replace(b"\x00", b"").strip()
        if not out:
            return None
        try:
            d = plistlib.loads(out)
        except Exception:
            return None
        p = d.get("processor", {}) or {}
        gpu_d = d.get("gpu", {}) or {}

        def first(*vals):
            for v in vals:
                if isinstance(v, (int, float)):
                    return v
            return None

        cpu = first(p.get("cpu_power"))
        gpu = first(p.get("gpu_power"), gpu_d.get("gpu_power"))
        ane = first(p.get("ane_power"))
        combined = first(p.get("combined_power"))
        if combined is None and cpu is not None:
            combined = cpu + (gpu or 0) + (ane or 0)
        if combined is None:
            pkg = first(p.get("package_watts"))          # Intel
            if pkg is not None:
                return {"chip_w": pkg, "cpu_w": pkg, "gpu_w": None, "ane_w": None}
            return None
        return {"chip_w": combined / 1000.0,
                "cpu_w": cpu / 1000.0 if cpu is not None else None,
                "gpu_w": gpu / 1000.0 if gpu is not None else None,
                "ane_w": ane / 1000.0 if ane is not None else None}

    def sample(self):
        chip_result = {}
        th = threading.Thread(target=lambda: chip_result.update(v=self.chip()))
        th.start()
        b = self.battery()
        a = self.apps_cached()
        th.join()
        return b, a, chip_result.get("v")


# ---------------------------------------------------------------- simulated data

class DemoSource:
    """Simulates: a weak 20 W power bank, then battery, then a 67 W adapter."""

    def __init__(self):
        self.t0 = time.time()
        self.last = time.time()
        self.pct = 46.0
        self.full_wh = 54.8
        self.is_root = True

    def sample(self):
        now = time.time()
        dt = now - self.last
        self.last = now
        phase_t = (now - self.t0) % 540
        if phase_t < 200:
            ext, rated, name = True, 20, "USB-C power bank"
        elif phase_t < 340:
            ext, rated, name = False, None, ""
        else:
            ext, rated, name = True, 67, "67W USB-C Power Adapter"

        burst = 1.0 if (now // 40) % 3 == 0 else 0.25
        apps = [
            {"name": "Cursor", "impact": max(0, random.gauss(1000, 180)), "cpu": random.gauss(240, 30), "procs": 14},
            {"name": "Claude", "impact": max(0, random.gauss(600 * burst, 60)), "cpu": random.gauss(110 * burst, 10), "procs": 6},
            {"name": "Google Chrome", "impact": max(0, random.gauss(28, 6)), "cpu": random.gauss(9, 2), "procs": 22},
            {"name": "WindowServer", "impact": max(0, random.gauss(16, 3)), "cpu": random.gauss(7, 1), "procs": 1},
            {"name": "NordVPN", "impact": max(0, random.gauss(12, 2)), "cpu": random.gauss(2, .5), "procs": 3},
            {"name": "kernel_task", "impact": max(0, random.gauss(8, 2)), "cpu": random.gauss(5, 1), "procs": 1},
            {"name": "Calendar", "impact": max(0, random.gauss(4, 1)), "cpu": 1.0, "procs": 2},
            {"name": "Spotlight", "impact": max(0, random.gauss(1.5, .5)), "cpu": .4, "procs": 2},
        ]
        total_imp = sum(a["impact"] for a in apps)
        cpu_w = 1.2 + total_imp * 0.0085
        gpu_w = 0.6 + total_imp * 0.002
        chip_w = cpu_w + gpu_w
        load_w = chip_w + 4.3          # display, SSD, Wi-Fi, memory, etc.

        if ext:
            in_w = min(rated * 0.93, load_w + 28) if rated > 30 else rated * 0.82
            loss_w = in_w * 0.07
            batt_w = in_w - loss_w - load_w
        else:
            in_w, loss_w, batt_w = 0.0, None, -load_w
        self.pct = max(1.0, min(100.0, self.pct + batt_w * dt / 3600 / self.full_wh * 100))
        v = 12.6
        return ({
            "pct": self.pct, "external": ext, "charging": ext and batt_w > 0, "full": self.pct >= 100,
            "voltage_v": v, "amperage_ma": int(batt_w / v * 1000), "batt_w": batt_w,
            "in_w": in_w, "load_w": load_w, "loss_w": loss_w,
            "raw_cur_mah": int(4350 * self.pct / 100), "raw_max_mah": 4350, "design_mah": 4563,
            "full_wh": self.full_wh, "cycles": 187, "temp_c": 31.4 + random.random(),
            "adapter_name": name, "adapter_rated_w": rated,
            "minutes_to_full": None, "minutes_to_empty": None, "telemetry": True,
        }, apps, {"chip_w": chip_w, "cpu_w": cpu_w, "gpu_w": gpu_w, "ane_w": 0.0})


# ---------------------------------------------------------------- monitor

class Monitor:
    def __init__(self, source, interval, data_dir, demo):
        self.source = source
        self.interval = interval
        self.demo = demo
        self.data_dir = data_dir
        self.lock = threading.Lock()
        self.history = deque(maxlen=max(10, HISTORY_SECONDS // interval))
        self.recent_loads = deque(maxlen=max(10, 3600 // interval))
        self.apps_now = []
        self.app_totals = {}
        self.battery = {}
        self.chip = None
        self.started = time.time()
        self.last_t = None
        self.consumed_wh = 0.0
        self.current_session = None
        self.method = None
        self.error = None
        data_dir.mkdir(parents=True, exist_ok=True)
        self._fix_owner(data_dir)
        self.sessions_file = data_dir / "sessions.json"
        self.csv_file = data_dir / ("samples_demo.csv" if demo else "samples.csv")
        self.sessions = []
        if self.sessions_file.exists() and not demo:
            try:
                self.sessions = json.loads(self.sessions_file.read_text())
            except Exception:
                self.sessions = []

    def _fix_owner(self, path):
        """When run with sudo, keep log files owned by the real user."""
        uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
        if uid and gid:
            try:
                os.chown(path, int(uid), int(gid))
            except Exception:
                pass

    def loop(self):
        while True:
            t0 = time.time()
            try:
                self.step()
                self.error = None
            except Exception as e:      # keep running; show the problem in the UI
                self.error = f"{type(e).__name__}: {e}"
            time.sleep(max(0.5, self.interval - (time.time() - t0)))

    def step(self):
        b, apps, chip = self.source.sample()
        t = time.time()
        if b is None:
            raise RuntimeError("No battery data from ioreg. This needs a Mac laptop.")
        dt = 0.0 if self.last_t is None else min(t - self.last_t, self.interval * 3)
        self.last_t = t
        h = dt / 3600.0

        chip_w = chip.get("chip_w") if chip else None
        load_w = b.get("load_w")
        if load_w is not None:
            self.recent_loads.append(load_w)

        # How much power can be split between apps
        if chip_w is not None:
            attrib, self.method = chip_w, "chip"
        elif load_w is not None:
            # No chip measurement (needs sudo): model app power from Energy Impact, roughly
            # 1.5 W per 100 points (about one busy CPU core on Apple silicon), capped so apps
            # never get more than the Mac is drawing minus a small screen/system base.
            total_imp_now = sum(a["impact"] for a in apps)
            model_w = total_imp_now / 100.0 * W_PER_100_IMPACT
            attrib, self.method = min(model_w, max(load_w - BASE_SYSTEM_W, 0.0)), "model"
        else:
            attrib, self.method = None, None

        total_imp = sum(a["impact"] for a in apps)
        for a in apps:
            a["share"] = a["impact"] / total_imp if total_imp > 0 else 0.0
            a["est_w"] = attrib * a["share"] if attrib is not None else None
        apps.sort(key=lambda a: a["impact"], reverse=True)

        with self.lock:
            self.battery = b
            self.chip = chip
            self.apps_now = apps
            for a in apps:
                tot = self.app_totals.setdefault(a["name"], {
                    "name": a["name"], "impact_s": 0.0, "est_wh": 0.0, "cpu_s": 0.0,
                    "peak_impact": 0.0, "seconds": 0.0, "is_app": a.get("is_app", True)})
                tot["impact_s"] += a["impact"] * dt
                tot["cpu_s"] += a["cpu"] * dt
                tot["seconds"] += dt
                tot["peak_impact"] = max(tot["peak_impact"], a["impact"])
                if a["est_w"] is not None:
                    tot["est_wh"] += a["est_w"] * h
            if load_w is not None:
                self.consumed_wh += load_w * h

            rec = {"t": t, "pct": b.get("pct"), "in_w": b.get("in_w"), "load_w": load_w,
                   "batt_w": b.get("batt_w"), "chip_w": chip_w, "ext": b.get("external")}
            self.history.append(rec)
            self._update_session(b, apps, t, h)

        self._log_csv(rec, apps)

    def _update_session(self, b, apps, t, h):
        ext = b.get("external")
        s = self.current_session
        if ext and s is None:
            s = self.current_session = {
                "start_t": t, "end_t": t, "start_pct": b.get("pct"), "end_pct": b.get("pct"),
                "start_mah": b.get("raw_cur_mah"),
                "adapter": b.get("adapter_name") or "Unknown charger",
                "adapter_rated_w": b.get("adapter_rated_w"),
                "adapter_in_wh": 0.0, "has_in": False, "batt_in_wh": 0.0, "batt_out_wh": 0.0,
                "load_wh": 0.0, "peak_in_w": 0.0, "apps_wh": {}, "full_wh": b.get("full_wh")}
        if s is None:
            return
        s["end_t"] = t
        s["end_pct"] = b.get("pct")
        if ext:
            bw = b.get("batt_w") or 0.0
            if bw >= 0:
                s["batt_in_wh"] += bw * h
            else:
                s["batt_out_wh"] += -bw * h
            if b.get("in_w") is not None:
                s["adapter_in_wh"] += b["in_w"] * h
                s["has_in"] = True
                s["peak_in_w"] = max(s["peak_in_w"], b["in_w"])
            if b.get("load_w") is not None:
                s["load_wh"] += b["load_w"] * h
            for a in apps[:15]:
                if a.get("est_w") is not None:
                    s["apps_wh"][a["name"]] = s["apps_wh"].get(a["name"], 0.0) + a["est_w"] * h
        else:
            self.sessions.append(self._finish(s))
            self.sessions = self.sessions[-200:]
            self.current_session = None
            if not self.demo:
                try:
                    self.sessions_file.write_text(json.dumps(self.sessions, indent=1))
                    self._fix_owner(self.sessions_file)
                except Exception:
                    pass

    def _finish(self, s):
        out = {k: v for k, v in s.items() if k != "apps_wh"}
        top = sorted(s["apps_wh"].items(), key=lambda kv: kv[1], reverse=True)[:5]
        out["top_apps"] = [{"name": n, "wh": w} for n, w in top]
        return out

    def _log_csv(self, rec, apps):
        new = not self.csv_file.exists()
        try:
            with open(self.csv_file, "a", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["time", "battery_pct", "charger_in_w", "mac_load_w", "battery_w",
                                "chip_w", "plugged_in", "top_app", "top_app_impact", "top_app_est_w"])
                top = apps[0] if apps else {}
                r = lambda v: "" if v is None else round(v, 3)
                w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(rec["t"])),
                            r(rec["pct"]), r(rec["in_w"]), r(rec["load_w"]), r(rec["batt_w"]),
                            r(rec["chip_w"]), int(bool(rec["ext"])), top.get("name", ""),
                            r(top.get("impact")), r(top.get("est_w"))])
            if new:
                self._fix_owner(self.csv_file)
        except Exception:
            pass

    def state(self):
        with self.lock:
            hist = list(self.history)
            if len(hist) > MAX_POINTS_SENT:
                step = math.ceil(len(hist) / MAX_POINTS_SENT)
                hist = hist[::step]
            totals = sorted(self.app_totals.values(),
                            key=lambda a: (a["est_wh"], a["impact_s"]), reverse=True)[:150]
            cur = self._finish(self.current_session) if self.current_session else None
            return {
                "now": self.battery,
                "chip": self.chip,
                "apps_now": self.apps_now[:80],
                "app_totals": totals,
                "history": hist,
                "current_session": cur,
                "sessions": list(reversed(self.sessions[-30:])),
                "consumed_wh": self.consumed_wh,
                "started": self.started,
                "server_time": time.time(),
                "interval": self.interval,
                "method": self.method,
                "caps": {"chip": self.chip is not None,
                         "root": getattr(self.source, "is_root", False),
                         "telemetry": bool(self.battery.get("telemetry")),
                         "demo": self.demo},
                "error": self.error,
                "csv_path": str(self.csv_file),
            }


# ---------------------------------------------------------------- web server

def make_handler(monitor):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/":
                self._send(200, PAGE, "text/html; charset=utf-8")
            elif path == "/api/state":
                self._send(200, json.dumps(monitor.state()), "application/json")
            elif path == "/api/export.csv":
                try:
                    self._send(200, monitor.csv_file.read_bytes(), "text/csv")
                except Exception:
                    self._send(404, "No samples logged yet.", "text/plain")
            else:
                self._send(404, "Not found", "text/plain")

        def log_message(self, *args):
            pass
    return Handler


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Powerlens</title>
<style>
:root{
  --bg:#ECEFF3; --panel:#FFFFFF; --ink:#17202B; --muted:#5A6573; --line:#D3D9E1; --track:#E3E7ED;
  --source:#2D63E8; --use:#E08A0B; --sys:#8A96A6; --batt:#0E9A84; --loss:#D2453F; --chip:#7656E8;
  --app1:#E08A0B; --app2:#EBA53C; --app3:#F1BD6B; --app4:#F5CF94; --app5:#F8DFB9; --apps-other:#D9C2A0;
}
@media (prefers-color-scheme: dark){
  :root{
    color-scheme: dark;
    --bg:#13171C; --panel:#1B2128; --ink:#E6EBF1; --muted:#97A3B1; --line:#2C3540; --track:#252D36;
    --source:#5B8BFF; --use:#F2A33A; --sys:#6F7B8B; --batt:#2CC2A8; --loss:#F06A63; --chip:#9D86FF;
    --app1:#F2A33A; --app2:#D98F2A; --app3:#BB7A24; --app4:#9C661F; --app5:#7E531A; --apps-other:#6A5A45;
  }
}
*{box-sizing:border-box}
html,body{margin:0}
body{background:var(--bg);color:var(--ink);
  font:15px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text","Helvetica Neue",Arial,sans-serif;
  font-variant-numeric:tabular-nums;-webkit-font-smoothing:antialiased}
main{max-width:1180px;margin:0 auto;padding:28px 24px 60px}
h1{font-size:28px;line-height:1.15;font-weight:700;letter-spacing:-.01em;margin:0}
h2{font-size:17px;font-weight:650;margin:0 0 4px}
p{margin:0}
.muted{color:var(--muted)}
.small{font-size:13px}
header{display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap;margin-bottom:22px}
.status{font-size:17px;margin-top:6px}
.notes{display:flex;gap:8px;flex-wrap:wrap}
.note{font-size:12.5px;padding:4px 10px;border-radius:999px;background:var(--panel);border:1px solid var(--line);color:var(--muted)}
.note.warn{color:var(--loss);border-color:color-mix(in srgb,var(--loss) 40%,var(--line))}
a{color:var(--source)}

/* The flow strip: the one bold element */
.flow{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:22px 22px 18px;margin-bottom:18px}
.flow-head{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:14px}
.flow-total{font-size:44px;font-weight:700;letter-spacing:-.02em;line-height:1}
.flow-src{display:flex;align-items:stretch;gap:10px}
.src-bar{width:14px;border-radius:7px;background:var(--source)}
.strip{flex:1;display:flex;height:64px;border-radius:10px;overflow:hidden;background:var(--track)}
.seg{position:relative;min-width:2px;display:flex;align-items:flex-end;padding:0 8px 7px;color:#fff;font-size:12px;font-weight:600;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;transition:flex-grow .6s ease}
.seg + .seg{border-left:2px solid var(--panel)}
.legend{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:6px 20px;margin-top:14px}
.lg{display:flex;align-items:center;gap:8px;font-size:13.5px;min-width:0}
.sw{width:10px;height:10px;border-radius:3px;flex:none}
.lg .n{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lg .v{font-weight:600}
.flow-foot{margin-top:12px}

.readouts{display:grid;grid-template-columns:repeat(6,1fr);background:var(--panel);border:1px solid var(--line);border-radius:14px;margin-bottom:18px}
.ro{padding:14px 16px;border-left:1px solid var(--line)}
.ro:first-child{border-left:0}
.ro .k{font-size:12.5px;color:var(--muted)}
.ro .v{font-size:22px;font-weight:650;margin-top:2px;line-height:1.2}
.ro .s{font-size:12px;color:var(--muted)}

.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:18px 20px;margin-bottom:18px}
.panel-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;margin-bottom:12px}
.seg-ctl{display:inline-flex;background:var(--track);border-radius:8px;padding:2px}
.seg-ctl button{border:0;background:transparent;color:var(--ink);font:inherit;font-size:13px;padding:4px 11px;border-radius:6px;cursor:pointer}
.seg-ctl button[aria-pressed="true"]{background:var(--panel);box-shadow:0 0 0 1px var(--line)}
button:focus-visible,input:focus-visible,select:focus-visible,a:focus-visible{outline:2px solid var(--source);outline-offset:2px}
.chart-wrap{position:relative;height:260px}
canvas{width:100%;height:100%;display:block}
.keys{display:flex;gap:16px;flex-wrap:wrap;font-size:13px;margin-top:10px}
.keys span{display:inline-flex;align-items:center;gap:6px}
.keys i{width:16px;height:3px;border-radius:2px;display:inline-block}

.cols{display:grid;grid-template-columns:1.45fr 1fr;gap:18px}
.cols .panel{margin-bottom:0}
.tbl-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13.5px}
th{font-weight:600;color:var(--muted);text-align:right;padding:6px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:7px 8px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
th:first-child,td:first-child{text-align:left}
tr:last-child td{border-bottom:0}
.bar{display:inline-block;height:6px;border-radius:3px;background:var(--use);vertical-align:middle;margin-left:8px}
.appname{display:inline-block;max-width:190px;overflow:hidden;text-overflow:ellipsis;vertical-align:bottom}
dl{display:grid;grid-template-columns:auto 1fr;gap:6px 16px;margin:0;font-size:14px}
dt{color:var(--muted)}
dd{margin:0;text-align:right;font-weight:550}

.calc{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px;margin:10px 0 14px}
label{display:flex;flex-direction:column;gap:4px;font-size:12.5px;color:var(--muted)}
input,select{font:inherit;font-size:14px;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:7px 9px;width:100%}
.answer{font-size:15.5px;line-height:1.6;max-width:78ch}
.answer b{font-weight:650}
.waterfall{display:flex;height:22px;border-radius:6px;overflow:hidden;background:var(--track);margin-top:12px;max-width:780px}
.waterfall div{min-width:2px}
.explain{columns:2;column-gap:32px;font-size:14px;color:var(--muted)}
.explain p{break-inside:avoid;margin-bottom:10px}
.explain b{color:var(--ink);font-weight:600}
.empty{color:var(--muted);font-size:14px;padding:6px 0}

@media (max-width:980px){
  .readouts{grid-template-columns:repeat(3,1fr)}
  .ro:nth-child(4){border-left:0}
  .ro:nth-child(n+4){border-top:1px solid var(--line)}
  .cols{grid-template-columns:1fr}
  .calc{grid-template-columns:repeat(2,1fr)}
  .explain{columns:1}
}
@media (max-width:560px){
  main{padding:18px 14px 40px}
  .readouts{grid-template-columns:repeat(2,1fr)}
  .ro{border-left:0;border-top:1px solid var(--line)}
  .ro:nth-child(odd){border-right:1px solid var(--line)}
  .ro:nth-child(-n+2){border-top:0}
  .flow-total{font-size:36px}
}
@media (prefers-reduced-motion: reduce){ .seg{transition:none} }
</style>
</head>
<body>
<main>
  <header>
    <div>
      <h1>Where your Mac’s power goes</h1>
      <p class="status" id="status">Reading the battery…</p>
    </div>
    <div class="notes" id="notes"></div>
  </header>

  <section class="flow" aria-labelledby="flow-title">
    <div class="flow-head">
      <span class="flow-total" id="flow-total">—</span>
      <span id="flow-title" class="muted">coming in right now</span>
    </div>
    <div class="flow-src">
      <div class="src-bar" id="src-bar" title="Power source"></div>
      <div class="strip" id="strip" role="img" aria-label="Breakdown of current power"></div>
    </div>
    <div class="legend" id="legend"></div>
    <p class="flow-foot small muted" id="flow-foot"></p>
  </section>

  <section class="readouts" id="readouts" aria-label="Live readings"></section>

  <section class="panel" aria-labelledby="chart-title">
    <div class="panel-head">
      <div>
        <h2 id="chart-title">Power over time</h2>
        <p class="small muted">Positive battery flow means it is charging; negative means it is draining.</p>
      </div>
      <div class="seg-ctl" role="group" aria-label="Time range" id="range">
        <button data-r="300">5 min</button><button data-r="1800" aria-pressed="true">30 min</button>
        <button data-r="7200">2 hr</button><button data-r="0">All</button>
      </div>
    </div>
    <div class="chart-wrap"><canvas id="chart"></canvas></div>
    <div class="keys" id="keys"></div>
  </section>

  <div class="cols">
    <section class="panel" aria-labelledby="apps-title">
      <div class="panel-head">
        <div>
          <h2 id="apps-title">Apps</h2>
          <p class="small muted" id="apps-sub">Helper processes are grouped under their app.</p>
        </div>
        <div class="seg-ctl" role="group" aria-label="App view" id="appview">
          <button data-v="now" aria-pressed="true">Right now</button><button data-v="total">Since started</button>
        </div>
      </div>
      <div class="tbl-wrap"><table id="apps"></table></div>
    </section>

    <section class="panel" aria-labelledby="batt-title">
      <h2 id="batt-title">Battery and charger</h2>
      <p class="small muted" style="margin-bottom:12px">Straight from the battery’s own controller.</p>
      <dl id="battery"></dl>
    </section>
  </div>

  <section class="panel" style="margin-top:18px" aria-labelledby="sess-title">
    <h2 id="sess-title">Charging sessions</h2>
    <p class="small muted" style="margin-bottom:10px">A session starts when you plug in and ends when you unplug, while this monitor is running.</p>
    <div class="tbl-wrap"><table id="sessions"></table></div>
  </section>

  <section class="panel" aria-labelledby="pb-title">
    <h2 id="pb-title">Power bank check</h2>
    <p class="small muted">Your Mac can’t see inside a power bank, so enter what its display showed. The result compares what the bank gave up with what the Mac received and stored.</p>
    <div class="calc">
      <label>Capacity (mAh)<input id="pb-mah" type="number" value="12000" min="0"></label>
      <label>Cell voltage (V)<input id="pb-v" type="number" value="3.7" step="0.05" min="0"></label>
      <label>Bank started at (%)<input id="pb-start" type="number" value="100" min="0" max="100"></label>
      <label>Bank ended at (%)<input id="pb-end" type="number" value="60" min="0" max="100"></label>
      <label>Charging session<select id="pb-sess"></select></label>
    </div>
    <p class="answer" id="pb-answer"></p>
    <div class="waterfall" id="pb-bar" aria-hidden="true"></div>
    <div class="keys" id="pb-keys"></div>
  </section>

  <section class="panel" aria-labelledby="ex-title">
    <h2 id="ex-title" style="margin-bottom:10px">How to read this</h2>
    <div class="explain">
      <p><b>Coming in</b> is the power your Mac draws from the charger after the cable, measured by the Mac’s power controller. It isn’t the charger’s rating, and it’s after the power bank’s own conversion losses.</p>
      <p><b>Mac is using</b> is everything needed to keep the Mac running: chip, screen, storage, memory, Wi-Fi and speakers.</p>
      <p><b>Into battery</b> is what’s left over and actually stored. If the Mac uses more than the charger supplies, the battery drains even while plugged in.</p>
      <p><b>Energy Impact</b> is Apple’s unitless score per app, the same one Activity Monitor shows. It blends CPU, GPU, disk, network and wake-ups.</p>
      <p><b>Estimated watts per app</b> splits measured power between apps by their share of Energy Impact. With sudo, it splits the chip’s measured CPU+GPU power; without it, it splits power above your Mac’s idle level. Screen and other hardware aren’t assigned to apps.</p>
      <p><b>Wh (watt-hours)</b> is energy: 1 W for 1 hour. A typical MacBook battery holds 50–100 Wh. A 12,000 mAh power bank holds about 44 Wh at its 3.7 V cell voltage.</p>
    </div>
  </section>

  <p class="small muted" id="foot"></p>
</main>

<script>
const $ = id => document.getElementById(id);
let S = null, range = 1800, appView = "now";

const fmtW = v => v == null || isNaN(v) ? "—" : (Math.abs(v) < 10 ? v.toFixed(2) : v.toFixed(1)) + " W";
const fmtWh = v => v == null || isNaN(v) ? "—" : (Math.abs(v) < 10 ? v.toFixed(2) : v.toFixed(1)) + " Wh";
const fmtPct = v => v == null || isNaN(v) ? "—" : Math.round(v) + "%";
const fmtNum = (v, d = 1) => v == null || isNaN(v) ? "—" : Number(v).toLocaleString(undefined, {minimumFractionDigits: d, maximumFractionDigits: d});
const fmtDur = s => { if (s == null) return "—"; s = Math.round(s); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60); return h ? `${h} h ${m} min` : m ? `${m} min` : `${s} s`; };
const fmtTime = t => new Date(t * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});
const fmtDate = t => new Date(t * 1000).toLocaleString([], {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"});
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

function segments(s) {
  const n = s.now || {}, segs = [];
  const apps = (s.apps_now || []).filter(a => a.est_w != null);
  let appsW = 0;
  apps.slice(0, 5).forEach((a, i) => { segs.push({label: a.name, w: a.est_w, c: `--app${i + 1}`}); appsW += a.est_w; });
  const other = apps.slice(5).reduce((x, a) => x + a.est_w, 0);
  if (other > 0.02) { segs.push({label: "Other apps", w: other, c: "--apps-other"}); appsW += other; }
  if (n.load_w != null) {
    const rest = n.load_w - appsW;
    if (rest > 0.02) segs.push({label: apps.length ? "Screen, storage, radios, idle" : "Running the Mac", w: rest, c: "--sys"});
  }
  if (n.external) {
    if ((n.batt_w || 0) > 0.02) segs.push({label: "Stored in battery", w: n.batt_w, c: "--batt"});
    let loss = n.loss_w;
    if (loss == null && n.in_w != null && n.load_w != null) loss = n.in_w - n.load_w - Math.max(n.batt_w || 0, 0);
    if (loss != null && loss > 0.05) segs.push({label: "Lost as heat in charging", w: loss, c: "--loss"});
  }
  return segs;
}

function renderFlow(s) {
  const n = s.now || {};
  const segs = segments(s);
  const strip = $("strip"), legend = $("legend");
  const total = segs.reduce((x, g) => x + g.w, 0);
  let headline, title, foot = "";
  if (n.external) {
    headline = n.in_w != null ? n.in_w : total;
    title = "coming in from " + (n.adapter_name ? esc(n.adapter_name) : "the charger");
    if ((n.batt_w || 0) < -0.1) {
      foot = `The charger can’t keep up: the battery is also supplying ${fmtW(-n.batt_w)}, so it’s draining while plugged in.`;
      $("src-bar").style.background = `linear-gradient(var(--source) 60%, var(--batt) 60%)`;
    } else {
      $("src-bar").style.background = "var(--source)";
    }
  } else {
    headline = n.load_w != null ? n.load_w : total;
    title = "coming out of the battery";
    $("src-bar").style.background = "var(--batt)";
  }
  if (s.method === "model") foot += (foot ? " " : "") + "App watts are estimates from each app’s Energy Impact. Run with sudo for chip-level measurements.";
  if (s.method === "chip") foot += (foot ? " " : "") + "App shares split the chip’s measured CPU and GPU power by Energy Impact.";
  $("flow-total").textContent = fmtW(headline);
  $("flow-title").innerHTML = title;
  $("flow-foot").textContent = foot;

  strip.innerHTML = segs.map(g => {
    const pct = total > 0 ? g.w / total * 100 : 0;
    const label = pct > 9 ? esc(g.label) : "";
    return `<div class="seg" style="flex-grow:${g.w};background:var(${g.c})" title="${esc(g.label)}: ${fmtW(g.w)}">${label}</div>`;
  }).join("") || "";
  strip.setAttribute("aria-label", segs.map(g => `${g.label} ${fmtW(g.w)}`).join(", "));
  legend.innerHTML = segs.map(g => `<div class="lg"><span class="sw" style="background:var(${g.c})"></span><span class="n">${esc(g.label)}</span><span class="v">${fmtW(g.w)}</span></div>`).join("")
    || `<p class="empty">Waiting for the first full reading…</p>`;
}

function renderReadouts(s) {
  const n = s.now || {}, c = s.chip || {};
  let ttl = "—", ttlSub = "";
  if (n.external && (n.batt_w || 0) > 0.2) {
    let m = n.minutes_to_full;
    if (m == null && n.raw_max_mah && n.raw_cur_mah != null && n.amperage_ma > 0) m = (n.raw_max_mah - n.raw_cur_mah) / n.amperage_ma * 60;
    ttl = m != null ? fmtDur(m * 60) : "—"; ttlSub = "until full at this rate";
  } else if ((n.batt_w || 0) < -0.2) {
    let m = n.minutes_to_empty;
    if (m == null && n.raw_cur_mah && n.amperage_ma < 0) m = n.raw_cur_mah / -n.amperage_ma * 60;
    ttl = m != null ? fmtDur(m * 60) : "—"; ttlSub = "until empty at this rate";
  } else if (n.full) { ttl = "Full"; }
  const battWh = n.full_wh && n.pct != null ? n.full_wh * n.pct / 100 : null;
  const items = [
    ["Battery", fmtPct(n.pct), battWh != null ? `${fmtWh(battWh)} of ${fmtWh(n.full_wh)}` : ""],
    ["Coming in", n.external ? fmtW(n.in_w) : "0 W", n.external ? (n.adapter_rated_w ? `charger rated ${n.adapter_rated_w} W` : "charger connected") : "unplugged"],
    ["Mac is using", fmtW(n.load_w), "whole system"],
    [(n.batt_w || 0) >= 0 ? "Into battery" : "Out of battery", fmtW(Math.abs(n.batt_w ?? NaN)), n.voltage_v ? `${fmtNum(n.voltage_v, 2)} V × ${fmtNum(Math.abs(n.amperage_ma || 0) / 1000, 2)} A` : ""],
    ["Chip (CPU + GPU)", s.caps.chip ? fmtW(c.chip_w) : "—", s.caps.chip ? `CPU ${fmtW(c.cpu_w)}, GPU ${fmtW(c.gpu_w)}` : "needs sudo"],
    ["Time left", ttl, ttlSub],
  ];
  $("readouts").innerHTML = items.map(([k, v, sub]) => `<div class="ro"><div class="k">${k}</div><div class="v">${v}</div><div class="s">${sub || "&nbsp;"}</div></div>`).join("");
}

function renderStatus(s) {
  const n = s.now || {};
  let t;
  if (!s.now || n.pct == null) t = "Reading the battery…";
  else if (n.external && (n.batt_w || 0) > 0.1) t = `Charging at ${fmtW(n.batt_w)}, ${fmtPct(n.pct)} full.`;
  else if (n.external && (n.batt_w || 0) < -0.1) t = `Plugged in but draining at ${fmtW(-n.batt_w)}, ${fmtPct(n.pct)} left.`;
  else if (n.external) t = `Plugged in and holding at ${fmtPct(n.pct)}.`;
  else t = `On battery, using ${fmtW(n.load_w)}, ${fmtPct(n.pct)} left.`;
  $("status").textContent = t;
  const notes = [];
  if (s.caps.demo) notes.push(["Simulated data", "warn"]);
  if (!s.caps.root && !s.caps.demo) notes.push(["Run with sudo for chip power", "warn"]);
  if (!s.caps.telemetry && !s.caps.demo && s.now) notes.push(["Charger input not reported by this Mac", "warn"]);
  if (s.error) notes.push([s.error, "warn"]);
  notes.push([`Sampling every ${s.interval} s`, ""]);
  $("notes").innerHTML = notes.map(([t, c]) => `<span class="note ${c}">${esc(t)}</span>`).join("");
}

const SERIES = [
  {k: "in_w", name: "Coming in", c: "--source"},
  {k: "load_w", name: "Mac is using", c: "--use"},
  {k: "batt_w", name: "Battery flow", c: "--batt"},
  {k: "chip_w", name: "Chip", c: "--chip"},
];

function drawChart(s) {
  const cv = $("chart"), dpr = window.devicePixelRatio || 1;
  const W = cv.clientWidth, H = cv.clientHeight;
  cv.width = W * dpr; cv.height = H * dpr;
  const ctx = cv.getContext("2d"); ctx.scale(dpr, dpr); ctx.clearRect(0, 0, W, H);
  let pts = s.history || [];
  const tEnd = s.server_time;
  if (range > 0) pts = pts.filter(p => p.t >= tEnd - range);
  const series = SERIES.filter(se => pts.some(p => p[se.k] != null));
  $("keys").innerHTML = series.map(se => `<span><i style="background:var(${se.c})"></i>${se.name}</span>`).join("");
  ctx.font = "12px -apple-system, BlinkMacSystemFont, sans-serif";
  if (pts.length < 2) { ctx.fillStyle = css("--muted"); ctx.fillText("Collecting data. The chart fills in after a few readings.", 8, 24); return; }
  let lo = 0, hi = 1;
  pts.forEach(p => series.forEach(se => { const v = p[se.k]; if (v != null) { lo = Math.min(lo, v); hi = Math.max(hi, v); } }));
  const pad = (hi - lo) * 0.08; hi += pad; if (lo < 0) lo -= pad;
  const L = 46, R = 10, T = 8, B = 24;
  const t0 = range > 0 ? Math.max(tEnd - range, pts[0].t) : pts[0].t, t1 = tEnd;
  const x = t => L + (t - t0) / Math.max(1, t1 - t0) * (W - L - R);
  const y = v => T + (hi - v) / (hi - lo) * (H - T - B);
  const step = niceStep((hi - lo) / 5);
  ctx.strokeStyle = css("--line"); ctx.fillStyle = css("--muted"); ctx.lineWidth = 1;
  for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) {
    const yy = Math.round(y(v)) + .5;
    ctx.beginPath(); ctx.moveTo(L, yy); ctx.lineTo(W - R, yy); ctx.stroke();
    ctx.fillText(`${+v.toFixed(1)} W`, 2, yy + 4);
  }
  if (lo < 0) { ctx.strokeStyle = css("--muted"); ctx.beginPath(); ctx.moveTo(L, y(0)); ctx.lineTo(W - R, y(0)); ctx.stroke(); }
  ctx.fillStyle = css("--muted");
  for (let i = 0; i <= 4; i++) { const t = t0 + (t1 - t0) * i / 4; const lbl = t1 - t0 < 600 ? new Date(t * 1000).toLocaleTimeString([], {hour: "numeric", minute: "2-digit", second: "2-digit"}) : fmtTime(t); const tw = ctx.measureText(lbl).width; ctx.fillText(lbl, Math.min(W - R - tw, Math.max(L, x(t) - tw / 2)), H - 6); }
  // shade unplugged periods
  ctx.fillStyle = css("--track");
  for (let i = 1; i < pts.length; i++) if (!pts[i].ext) { ctx.globalAlpha = .55; ctx.fillRect(x(pts[i - 1].t), T, x(pts[i].t) - x(pts[i - 1].t), H - T - B); }
  ctx.globalAlpha = 1;
  series.forEach(se => {
    ctx.strokeStyle = css(se.c); ctx.lineWidth = se.k === "load_w" ? 2.2 : 1.7; ctx.lineJoin = "round";
    ctx.beginPath(); let pen = false, prevT = null;
    pts.forEach(p => {
      const v = p[se.k];
      const gap = prevT != null && p.t - prevT > s.interval * 4;
      if (v == null || gap) pen = false;
      if (v != null) { if (!pen) { ctx.moveTo(x(p.t), y(v)); pen = true; } else ctx.lineTo(x(p.t), y(v)); }
      prevT = p.t;
    });
    ctx.stroke();
  });
}
function niceStep(raw) { const p = Math.pow(10, Math.floor(Math.log10(raw || 1))); const f = raw / p; return (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * p; }

function renderApps(s) {
  const t = $("apps");
  if (appView === "now") {
    const apps = (s.apps_now || []).slice(0, 15);
    const max = Math.max(1, ...apps.map(a => a.impact));
    $("apps-sub").textContent = "Energy Impact from the last second, helpers grouped under their app.";
    t.innerHTML = `<thead><tr><th>App</th><th>Energy Impact</th><th>Share</th><th>CPU %</th><th>Est. power</th></tr></thead><tbody>` +
      (apps.map(a => `<tr><td><span class="appname" title="${esc(a.name)}">${esc(a.name)}</span> <span class="muted small">${a.procs > 1 ? a.procs + " procs" : ""}</span></td>
        <td>${fmtNum(a.impact)}<span class="bar" style="width:${Math.max(2, a.impact / max * 70)}px"></span></td>
        <td>${fmtPct(a.share * 100)}</td><td>${fmtNum(a.cpu)}</td><td>${fmtW(a.est_w)}</td></tr>`).join("")
       || `<tr><td colspan="5" class="empty">Waiting for the first reading…</td></tr>`) + "</tbody>";
  } else {
    const apps = (s.app_totals || []).slice(0, 15);
    const max = Math.max(0.0001, ...apps.map(a => a.est_wh));
    $("apps-sub").textContent = `Totals since the monitor started ${fmtDur(s.server_time - s.started)} ago.`;
    t.innerHTML = `<thead><tr><th>App</th><th>Est. energy</th><th>Avg impact</th><th>Peak impact</th><th>Avg CPU %</th></tr></thead><tbody>` +
      (apps.map(a => `<tr><td><span class="appname" title="${esc(a.name)}">${esc(a.name)}</span></td>
        <td>${fmtWh(a.est_wh)}<span class="bar" style="width:${Math.max(2, a.est_wh / max * 70)}px"></span></td>
        <td>${fmtNum(a.seconds ? a.impact_s / a.seconds : 0)}</td><td>${fmtNum(a.peak_impact)}</td><td>${fmtNum(a.seconds ? a.cpu_s / a.seconds : 0)}</td></tr>`).join("")
       || `<tr><td colspan="5" class="empty">Totals appear after a few readings.</td></tr>`) + "</tbody>";
  }
}

function renderBattery(s) {
  const n = s.now || {};
  const health = n.raw_max_mah && n.design_mah ? n.raw_max_mah / n.design_mah * 100 : null;
  const rows = [
    ["Charge", n.raw_cur_mah != null ? `${fmtNum(n.raw_cur_mah, 0)} of ${fmtNum(n.raw_max_mah, 0)} mAh` : "—"],
    ["Full capacity", n.full_wh ? fmtWh(n.full_wh) : "—"],
    ["Health", health != null ? `${fmtPct(health)} of original ${fmtNum(n.design_mah, 0)} mAh` : "—"],
    ["Cycle count", n.cycles ?? "—"],
    ["Temperature", n.temp_c != null ? `${fmtNum(n.temp_c)} °C` : "—"],
    ["Voltage", n.voltage_v ? `${fmtNum(n.voltage_v, 2)} V` : "—"],
    ["Current", n.amperage_ma != null ? `${n.amperage_ma > 0 ? "+" : ""}${fmtNum(n.amperage_ma, 0)} mA` : "—"],
    ["Charger", n.external ? (n.adapter_name || "Connected") : "Not connected"],
    ["Charger rating", n.external && n.adapter_rated_w ? `${n.adapter_rated_w} W` : "—"],
    ["Mac used since start", fmtWh(s.consumed_wh)],
  ];
  $("battery").innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("");
}

function allSessions(s) {
  const list = [];
  if (s.current_session) list.push({...s.current_session, live: true});
  return list.concat(s.sessions || []);
}

function renderSessions(s) {
  const list = allSessions(s);
  const t = $("sessions");
  if (!list.length) { t.innerHTML = `<tbody><tr><td class="empty">Plug in a charger or power bank to record a session.</td></tr></tbody>`; return; }
  t.innerHTML = `<thead><tr><th>Started</th><th>Length</th><th>Charger</th><th>Battery</th><th>Received</th><th>Mac used</th><th>Stored</th><th>Stored of received</th><th>Biggest user</th></tr></thead><tbody>` +
    list.map(x => {
      const eff = x.has_in && x.adapter_in_wh > 0.01 ? x.batt_in_wh / x.adapter_in_wh * 100 : null;
      const top = x.top_apps && x.top_apps[0];
      const dp = x.end_pct != null && x.start_pct != null ? x.end_pct - x.start_pct : null;
      return `<tr><td>${fmtDate(x.start_t)}${x.live ? ' <span class="muted small">now</span>' : ""}</td><td>${fmtDur(x.end_t - x.start_t)}</td>
        <td>${esc(x.adapter)}${x.adapter_rated_w ? ` <span class="muted small">${x.adapter_rated_w} W</span>` : ""}</td>
        <td>${fmtPct(x.start_pct)} → ${fmtPct(x.end_pct)} <span class="muted small">${dp != null ? (dp >= 0 ? "+" : "") + Math.round(dp) + "%" : ""}</span></td>
        <td>${x.has_in ? fmtWh(x.adapter_in_wh) : "—"}</td><td>${fmtWh(x.load_wh)}</td><td>${fmtWh(x.batt_in_wh - x.batt_out_wh)}</td>
        <td>${eff != null ? fmtPct(eff) : "—"}</td><td>${top ? `${esc(top.name)} <span class="muted small">${fmtWh(top.wh)}</span>` : "—"}</td></tr>`;
    }).join("") + "</tbody>";
}

function renderSessionPicker(s) {
  const sel = $("pb-sess"), keep = sel.value;
  const list = allSessions(s);
  sel.innerHTML = list.map((x, i) => `<option value="${x.start_t}">${x.live ? "Current" : fmtDate(x.start_t)} (${fmtPct(x.start_pct)} → ${fmtPct(x.end_pct)})</option>`).join("")
    || `<option value="">No sessions yet</option>`;
  if ([...sel.options].some(o => o.value === keep)) sel.value = keep;
}

function renderCalc() {
  if (!S) return;
  const mah = +$("pb-mah").value, v = +$("pb-v").value, a = +$("pb-start").value, b = +$("pb-end").value;
  const bankWh = mah * v / 1000 * Math.max(0, a - b) / 100;
  const sess = allSessions(S).find(x => String(x.start_t) === $("pb-sess").value);
  const out = $("pb-answer"), bar = $("pb-bar"), keys = $("pb-keys");
  if (!sess) {
    out.innerHTML = `The bank gave up about <b>${fmtWh(bankWh)}</b>. Record a charging session with the monitor running to see where it went.`;
    bar.innerHTML = ""; keys.innerHTML = ""; return;
  }
  const received = sess.has_in ? sess.adapter_in_wh : null;
  const stored = Math.max(0, sess.batt_in_wh - sess.batt_out_wh);
  const used = sess.load_wh;
  const gained = sess.end_pct - sess.start_pct;
  let txt = `The bank gave up about <b>${fmtWh(bankWh)}</b> (${fmtNum(mah, 0)} mAh × ${v} V × ${Math.max(0, a - b)}%). `;
  if (received != null && bankWh > 0) {
    const lost = Math.max(0, bankWh - received);
    txt += `Your Mac received <b>${fmtWh(received)}</b>, so about <b>${fmtWh(lost)}</b> (${fmtPct(lost / bankWh * 100)}) was lost inside the bank and cable as heat. `;
    txt += `The Mac spent <b>${fmtWh(used)}</b> running itself and stored <b>${fmtWh(stored)}</b> in the battery, a ${gained >= 0 ? "gain" : "change"} of ${Math.round(gained)}%. `;
    txt += `Overall, <b>${fmtPct(stored / bankWh * 100)}</b> of the bank’s energy ended up in your battery.`;
    const parts = [
      {w: lost, c: "--loss", n: "Lost in bank and cable"},
      {w: Math.max(0, received - used - stored), c: "--sys", n: "Lost in Mac’s charging circuit"},
      {w: used, c: "--use", n: "Used running the Mac"},
      {w: stored, c: "--batt", n: "Stored in battery"},
    ].filter(p => p.w > 0.01);
    const tot = parts.reduce((x, p) => x + p.w, 0);
    bar.innerHTML = parts.map(p => `<div style="flex-grow:${p.w};background:var(${p.c})" title="${p.n}: ${fmtWh(p.w)}"></div>`).join("");
    keys.innerHTML = parts.map(p => `<span><i style="background:var(${p.c});height:10px;width:10px;border-radius:3px"></i>${p.n} ${fmtWh(p.w)} (${fmtPct(p.w / tot * 100)})</span>`).join("");
  } else {
    txt += `This Mac doesn’t report charger input, but it stored <b>${fmtWh(stored)}</b> (${fmtPct(bankWh ? stored / bankWh * 100 : null)} of what the bank gave up) and used about <b>${fmtWh(used)}</b> running itself.`;
    bar.innerHTML = ""; keys.innerHTML = "";
  }
  out.innerHTML = txt;
}

function render() {
  if (!S) return;
  renderStatus(S); renderFlow(S); renderReadouts(S); drawChart(S);
  renderApps(S); renderBattery(S); renderSessions(S); renderSessionPicker(S); renderCalc();
  $("foot").textContent = `Samples are logged to ${S.csv_path}. `;
  const a = document.createElement("a"); a.href = "/api/export.csv"; a.textContent = "Download CSV"; $("foot").appendChild(a);
}

async function poll() {
  try {
    const r = await fetch("/api/state", {cache: "no-store"});
    S = await r.json(); render();
  } catch (e) {
    $("status").textContent = "Can’t reach the monitor. Is the script still running in Terminal?";
  }
  setTimeout(poll, Math.max(2000, ((S && S.interval) || 5) * 1000));
}

document.querySelectorAll("#range button").forEach(b => b.onclick = () => {
  range = +b.dataset.r; document.querySelectorAll("#range button").forEach(x => x.setAttribute("aria-pressed", x === b)); if (S) drawChart(S);
});
document.querySelectorAll("#appview button").forEach(b => b.onclick = () => {
  appView = b.dataset.v; document.querySelectorAll("#appview button").forEach(x => x.setAttribute("aria-pressed", x === b)); if (S) renderApps(S);
});
["pb-mah", "pb-v", "pb-start", "pb-end", "pb-sess"].forEach(id => $(id).addEventListener("input", renderCalc));
window.addEventListener("resize", () => S && drawChart(S));
matchMedia("(prefers-color-scheme: dark)").addEventListener?.("change", render);
poll();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Per-app power and charging monitor for macOS.")
    ap.add_argument("--demo", action="store_true", help="use simulated data")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--interval", type=int, default=5, help="seconds between readings (min 3)")
    ap.add_argument("--no-open", action="store_true", help="don't open the browser")
    ap.add_argument("--data-dir", help="where to log samples (default: power_data next to this script)")
    args = ap.parse_args()

    if not args.demo and sys.platform != "darwin":
        sys.exit("This monitor reads macOS power data. Use --demo to preview it on other systems.")

    interval = max(2 if args.demo else 3, args.interval)
    source = DemoSource() if args.demo else MacSource()
    data_dir = Path(args.data_dir).expanduser() if args.data_dir else Path(__file__).resolve().parent / "power_data"
    mon = Monitor(source, interval, data_dir, args.demo)

    threading.Thread(target=mon.loop, daemon=True).start()
    url = f"http://localhost:{args.port}"
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(mon))

    print(f"\nPowerlens monitor running at {url}")
    if not args.demo and not getattr(source, "is_root", False):
        print("Tip: run with sudo to add CPU/GPU power measurements (powermetrics).")
    print(f"Logging to {data_dir}\nPress Ctrl+C to stop.\n")

    if not args.no_open:
        if os.environ.get("SUDO_USER") and sys.platform == "darwin":
            subprocess.Popen(["sudo", "-u", os.environ["SUDO_USER"], "open", url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
