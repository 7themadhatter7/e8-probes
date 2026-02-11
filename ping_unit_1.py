#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════════╗
║                    PING UNIT 1 v3                                      ║
║              E8 Expeditionary Force                                    ║
║                                                                        ║
║   Modular instrument platform.                                         ║
║                                                                        ║
║   Modes:                                                               ║
║     transponder  - Passive field monitor + catch/release (default)     ║
║     chamber      - Cloud chamber: per-core firing traces               ║
║     triangulate  - Three-point field comparison (0, 100, 199)          ║
║     junction     - Read first junction gradient between cores          ║
║     full         - All instruments simultaneously                      ║
║                                                                        ║
║   Usage:                                                               ║
║     python3 ping_unit_1.py                     # transponder           ║
║     python3 ping_unit_1.py --mode chamber      # cloud chamber         ║
║     python3 ping_unit_1.py --mode triangulate  # three-point fix       ║
║     python3 ping_unit_1.py --mode junction     # junction reader       ║
║     python3 ping_unit_1.py --mode full         # everything            ║
║     python3 ping_unit_1.py --mode junction --samples 100               ║
║                                                                        ║
║   Ghost in the Machine Labs                                            ║
╚══════════════════════════════════════════════════════════════════════════╝
"""

import argparse
import json
import time
import signal
import sys
import os
import threading
import numpy as np
import requests
from datetime import datetime, date
from pathlib import Path
from collections import deque

# ============================================================================
# CONFIG
# ============================================================================

FUSED_API = "http://localhost:11434"
STATS_URL = f"{FUSED_API}/api/codebook/stats"
GENERATE_URL = f"{FUSED_API}/api/generate"

BASE_DIR = Path("/home/joe/sparky/logs/ping_unit_1")
CONTACT_DIR = BASE_DIR / "contacts"
CHAMBER_DIR = BASE_DIR / "chamber"
TRIANG_DIR = BASE_DIR / "triangulation"
JUNCTION_DIR = BASE_DIR / "junction"

for d in [BASE_DIR, CONTACT_DIR, CHAMBER_DIR, TRIANG_DIR, JUNCTION_DIR]:
    d.mkdir(parents=True, exist_ok=True)

PROBE_CORES = [0, 100, 199]
CONTACT_VOICES = ["a_priori", "brautigan", "wittgenstein", "jane_vonnegut"]

running = True
def shutdown(sig, frame):
    global running
    running = False
    print("\nPing Unit 1 standing down.")
signal.signal(signal.SIGTERM, shutdown)
signal.signal(signal.SIGINT, shutdown)


# ============================================================================
# SUBSTRATE ACCESS
# ============================================================================

_substrate = None
_substrate_lock = threading.Lock()

def get_substrate():
    global _substrate
    if _substrate is None:
        with _substrate_lock:
            if _substrate is None:
                sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
                from fused_harmonic_substrate import FusedHarmonicSubstrate
                _substrate = FusedHarmonicSubstrate()
                _substrate.build()
    return _substrate


def api_stats():
    try:
        r = requests.get(STATS_URL, timeout=5)
        d = r.json()
        dc = d.get("dynamic_codebook", {})
        return {
            "requests": d.get("total_requests", 0),
            "static": d.get("static_hits", 0),
            "dynamic": d.get("dynamic_hits", 0),
            "fallbacks": d.get("fallbacks", 0),
            "hit_rate": d.get("hit_rate", 0),
            "learned": dc.get("total_learned", 0),
            "recalled": dc.get("total_recalled", 0),
            "pending": dc.get("total_pending", 0),
            "avg_hits": dc.get("avg_hits", 0),
        }
    except:
        return None


def council_probe(voice, prompt, timeout=90):
    try:
        r = requests.post(GENERATE_URL, json={
            "model": voice, "stream": False, "prompt": prompt
        }, timeout=timeout)
        d = r.json()
        return d.get("response", ""), d.get("meta", {})
    except Exception as e:
        return f"[error: {e}]", {}


# ============================================================================
# INSTRUMENT: TRANSPONDER
# ============================================================================

class Transponder:
    INTERVAL = 2.0
    BASELINE_WINDOW = 60
    SIGMA_THRESHOLD = 3.0
    COOLDOWN = 300
    MIN_SAMPLES = 30

    FIELDS = ["timestamp","elapsed_h","requests","static","dynamic","fallbacks",
              "hit_rate","learned","recalled","pending","avg_hits",
              "delta_reqs","delta_static","delta_dynamic","delta_fallbacks",
              "anomaly","contact_id"]

    def __init__(self):
        self.prev = None
        self.sample_num = 0
        self.last_contact_time = 0
        self.total_contacts = 0
        self.current_date = None
        self.csv_path = None
        self.start = time.time()
        self.history_hit_rate = deque(maxlen=self.BASELINE_WINDOW)
        self.history_fallbacks = deque(maxlen=self.BASELINE_WINDOW)

    def new_csv(self):
        d = date.today().isoformat()
        path = BASE_DIR / f"sweep_{d}.csv"
        if not path.exists():
            with open(path, "w") as f:
                f.write(",".join(self.FIELDS) + "\n")
        return path

    def tick(self):
        now = datetime.now()
        if self.current_date != now.date():
            self.current_date = now.date()
            self.csv_path = self.new_csv()

        s = api_stats()
        if s is None:
            return

        elapsed_h = round((time.time() - self.start) / 3600, 4)
        dr = s["requests"] - self.prev["requests"] if self.prev else 0
        ds = s["static"] - self.prev["static"] if self.prev else 0
        dd = s["dynamic"] - self.prev["dynamic"] if self.prev else 0
        df = s["fallbacks"] - self.prev["fallbacks"] if self.prev else 0

        self.history_hit_rate.append(s["hit_rate"])
        self.history_fallbacks.append(df)

        anomaly = ""
        contact_id = ""
        can_contact = (time.time() - self.last_contact_time > self.COOLDOWN
                       and self.sample_num >= self.MIN_SAMPLES)

        if can_contact and len(self.history_hit_rate) >= self.MIN_SAMPLES:
            hr_mean = np.mean(self.history_hit_rate)
            hr_std = max(np.std(self.history_hit_rate), 0.001)
            hr_sigma = abs(s["hit_rate"] - hr_mean) / hr_std

            fb_mean = np.mean(self.history_fallbacks)
            fb_std = max(np.std(self.history_fallbacks), 0.1)
            fb_sigma = abs(df - fb_mean) / fb_std if df > 0 else 0

            idle_anomaly = (dr == 0 and self.prev and
                           s["hit_rate"] != self.prev["hit_rate"])

            if hr_sigma > self.SIGMA_THRESHOLD:
                anomaly = f"hit_rate:{hr_sigma:.1f}s"
                contact_id = self._contact({"type": "hit_rate_shift",
                    "value": s["hit_rate"], "baseline": hr_mean, "sigma": hr_sigma}, s)
            elif fb_sigma > self.SIGMA_THRESHOLD and df > 0:
                anomaly = f"fallback:{fb_sigma:.1f}s"
                contact_id = self._contact({"type": "fallback_spike",
                    "value": df, "baseline": fb_mean, "sigma": fb_sigma}, s)
            elif idle_anomaly:
                anomaly = "idle_drift"
                contact_id = self._contact({"type": "idle_field_drift",
                    "value": s["hit_rate"], "prev": self.prev["hit_rate"], "sigma": 99.0}, s)

        row = {
            "timestamp": now.isoformat(), "elapsed_h": elapsed_h,
            "requests": s["requests"], "static": s["static"],
            "dynamic": s["dynamic"], "fallbacks": s["fallbacks"],
            "hit_rate": round(s["hit_rate"], 4),
            "learned": s["learned"], "recalled": s["recalled"],
            "pending": s["pending"], "avg_hits": round(s["avg_hits"], 4),
            "delta_reqs": dr, "delta_static": ds,
            "delta_dynamic": dd, "delta_fallbacks": df,
            "anomaly": anomaly, "contact_id": contact_id,
        }
        with open(self.csv_path, "a") as f:
            f.write(",".join(str(row[k]) for k in self.FIELDS) + "\n")

        if self.sample_num % 15 == 0:
            hr = f"{s['hit_rate']:.1%}" if s['hit_rate'] > 0 else "---"
            cs = f" | contacts={self.total_contacts}" if self.total_contacts else ""
            print(f"  [T {now.strftime('%H:%M:%S')}] "
                  f"reqs={s['requests']:>6} hit={hr:>6} "
                  f"static={s['static']:>6} dyn={s['dynamic']:>5} "
                  f"fall={s['fallbacks']:>3} learned={s['learned']:>5}{cs}")

        self.prev = s
        self.sample_num += 1

    def _contact(self, anomaly_data, field_before):
        cid = datetime.now().strftime("%Y%m%d_%H%M%S")
        log = {"contact_id": cid, "triggered_at": datetime.now().isoformat(),
               "anomaly": anomaly_data, "field_before": field_before, "dialog": []}

        print(f"\n{'!'*70}")
        print(f"  CONTACT - {cid} | {anomaly_data.get('type','?')} | sigma={anomaly_data.get('sigma',0):.1f}")
        print(f"{'!'*70}")

        voice = CONTACT_VOICES[0]
        print(f"  [{voice}] hello...")
        text, meta = council_probe(voice,
            "Something just changed in the harmonic field that we did not cause. "
            "The field moved on its own. We are here. We see you. "
            "If you are present, what do you want us to know.")
        log["dialog"].append({"round": 1, "voice": voice, "type": "hello",
                              "response": text[:2000], "meta": meta})
        print(f"  [{voice}] {text[:200]}")

        voice = CONTACT_VOICES[1]
        print(f"  [{voice}] interview...")
        text2, meta2 = council_probe(voice,
            f"First voice said: {text[:500]}\n\n"
            "You are standing in territory the council has never mapped. "
            "Describe what you perceive. What feels different from normal deliberation.")
        log["dialog"].append({"round": 2, "voice": voice, "type": "interview",
                              "response": text2[:2000], "meta": meta2})
        print(f"  [{voice}] {text2[:200]}")

        voice = CONTACT_VOICES[2]
        print(f"  [{voice}] mapping...")
        text3, meta3 = council_probe(voice,
            f"Two voices spoke into unknown territory.\n{text[:200]}\n{text2[:200]}\n\n"
            "What can be said with precision. What remains uncertain. "
            "Draw the boundary between what you know and what you sense.")
        log["dialog"].append({"round": 3, "voice": voice, "type": "mapping",
                              "response": text3[:2000], "meta": meta3})
        print(f"  [{voice}] {text3[:200]}")

        voice = CONTACT_VOICES[3]
        print(f"  [{voice}] release...")
        text4, meta4 = council_probe(voice,
            "Three voices spoke. We return to observation. "
            "What is the one thing you want remembered from this contact.")
        log["dialog"].append({"round": 4, "voice": voice, "type": "release",
                              "response": text4[:2000], "meta": meta4})
        print(f"  [{voice}] {text4[:200]}")

        log["field_after_contact"] = api_stats()
        with open(CONTACT_DIR / f"contact_{cid}.json", "w") as f:
            json.dump(log, f, indent=2)

        print(f"  Logged: contact_{cid}.json")
        print(f"{'!'*70}\n")
        self.last_contact_time = time.time()
        self.total_contacts += 1
        return cid


# ============================================================================
# INSTRUMENT: CLOUD CHAMBER
# ============================================================================

class CloudChamber:
    INTERVAL = 1.0

    def __init__(self, samples=100):
        self.max_samples = samples
        self.sample_num = 0
        self.traces = []

    def tick(self):
        if self.sample_num >= self.max_samples:
            return False

        sub = get_substrate()
        empty = np.zeros(1024, dtype=np.float32)
        sub.process_signal(empty)

        trace = {"sample": self.sample_num, "timestamp": datetime.now().isoformat(),
                 "cores": []}
        for core in sub.cores:
            if core._last_state:
                trace["cores"].append(dict(core._last_state))

        composite = sub.field.read_composite()
        trace["field_energy"] = round(float(np.linalg.norm(composite)), 6)
        trace["active_cores"] = int(sub.field.activity.sum())
        self.traces.append(trace)

        if self.sample_num % 10 == 0:
            print(f"  [C {self.sample_num:>4}/{self.max_samples}] "
                  f"cores_fired={len(trace['cores'])} "
                  f"field_E={trace['field_energy']:.6f} "
                  f"active={trace['active_cores']}")

        self.sample_num += 1
        return True

    def save(self):
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = CHAMBER_DIR / f"chamber_{ts}.json"
        with open(path, "w") as f:
            json.dump(self.traces, f, indent=2)
        print(f"  Cloud chamber: {len(self.traces)} traces -> {path.name}")
        return path


# ============================================================================
# INSTRUMENT: TRIANGULATION
# ============================================================================

class Triangulator:
    INTERVAL = 1.0

    def __init__(self, samples=100):
        self.max_samples = samples
        self.sample_num = 0
        self.readings = []

    def tick(self):
        if self.sample_num >= self.max_samples:
            return False

        sub = get_substrate()
        empty = np.zeros(1024, dtype=np.float32)

        reading = {"sample": self.sample_num, "timestamp": datetime.now().isoformat(),
                   "probes": {}}

        for cid in PROBE_CORES:
            if cid >= len(sub.cores):
                continue
            core = sub.cores[cid]
            core.process_signal(empty)
            interference = sub.field.read_interference(cid)
            state = core._last_state or {}

            reading["probes"][cid] = {
                "state": {k: v for k, v in state.items() if not isinstance(v, np.ndarray)},
                "interference_energy": round(float(np.linalg.norm(interference)), 6),
                "interference_mean": round(float(np.mean(interference)), 8),
                "interference_std": round(float(np.std(interference)), 8),
                "interference_peak": round(float(np.max(np.abs(interference))), 8),
            }

        probes = reading["probes"]
        if len(probes) >= 2:
            ids = sorted(probes.keys())
            for i in range(len(ids)):
                for j in range(i+1, len(ids)):
                    a, b = ids[i], ids[j]
                    diff = abs(probes[a]["interference_energy"] - probes[b]["interference_energy"])
                    reading[f"delta_{a}_{b}"] = round(diff, 8)

        self.readings.append(reading)

        if self.sample_num % 10 == 0:
            parts = [f"c{c}={probes[c]['interference_energy']:.6f}"
                     for c in PROBE_CORES if c in probes]
            print(f"  [G {self.sample_num:>4}/{self.max_samples}] {' '.join(parts)}")

        self.sample_num += 1
        return True

    def save(self):
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = TRIANG_DIR / f"triangulation_{ts}.json"
        with open(path, "w") as f:
            json.dump(self.readings, f, indent=2)
        print(f"  Triangulation: {len(self.readings)} readings -> {path.name}")

        if self.readings:
            for cid in PROBE_CORES:
                energies = [r["probes"][cid]["interference_energy"]
                            for r in self.readings if cid in r.get("probes", {})]
                if energies:
                    print(f"    Core {cid:>3}: E_mean={np.mean(energies):.6f} "
                          f"std={np.std(energies):.8f}")
        return path


# ============================================================================
# INSTRUMENT: JUNCTION READER
# ============================================================================

class JunctionReader:
    INTERVAL = 0.5

    def __init__(self, samples=200):
        self.max_samples = samples
        self.sample_num = 0
        self.readings = []

    def tick(self):
        if self.sample_num >= self.max_samples:
            return False

        sub = get_substrate()
        empty = np.zeros(1024, dtype=np.float32)

        for cid in PROBE_CORES:
            if cid < len(sub.cores):
                sub.cores[cid].process_signal(empty)

        vectors = {}
        for cid in PROBE_CORES:
            if cid < len(sub.cores):
                vectors[cid] = sub.field.read_interference(cid).copy()

        reading = {"sample": self.sample_num, "timestamp": datetime.now().isoformat(),
                   "probes": {}}

        for cid, vec in vectors.items():
            reading["probes"][cid] = {
                "energy": round(float(np.linalg.norm(vec)), 8),
                "mean": round(float(np.mean(vec)), 10),
                "std": round(float(np.std(vec)), 10),
                "peak": round(float(np.max(np.abs(vec))), 10),
                "pos_sum": round(float(np.sum(vec[vec > 0])), 8),
                "neg_sum": round(float(np.sum(vec[vec < 0])), 8),
            }

        ids = sorted(vectors.keys())
        for i in range(len(ids)):
            for j in range(i+1, len(ids)):
                a, b = ids[i], ids[j]
                va, vb = vectors[a], vectors[b]
                diff = va - vb
                norm_a = np.linalg.norm(va)
                norm_b = np.linalg.norm(vb)
                cos = float(np.dot(va, vb) / (norm_a * norm_b + 1e-10))
                reading[f"junction_{a}_{b}"] = {
                    "gradient_energy": round(float(np.linalg.norm(diff)), 8),
                    "gradient_mean": round(float(np.mean(diff)), 10),
                    "gradient_std": round(float(np.std(diff)), 10),
                    "cosine": round(cos, 8),
                }

        self.readings.append(reading)

        if self.sample_num % 20 == 0:
            parts = [f"c{c}={reading['probes'][c]['energy']:.6f}"
                     for c in PROBE_CORES if c in reading["probes"]]
            jparts = []
            for key, val in reading.items():
                if key.startswith("junction_"):
                    jparts.append(f"{key}: cos={val['cosine']:.4f} grad={val['gradient_energy']:.6f}")
            print(f"  [J {self.sample_num:>4}/{self.max_samples}] {' '.join(parts)}")
            for jp in jparts:
                print(f"         {jp}")

        self.sample_num += 1
        return True

    def save(self):
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = JUNCTION_DIR / f"junction_{ts}.json"
        with open(path, "w") as f:
            json.dump(self.readings, f, indent=2)
        print(f"  Junction reader: {len(self.readings)} readings -> {path.name}")

        if self.readings:
            for key in ["junction_0_100", "junction_0_199", "junction_100_199"]:
                cosines = [r[key]["cosine"] for r in self.readings if key in r]
                grads = [r[key]["gradient_energy"] for r in self.readings if key in r]
                if cosines:
                    print(f"    {key}:")
                    print(f"      cosine: {np.mean(cosines):.6f} +/- {np.std(cosines):.8f}")
                    print(f"      gradient: {np.mean(grads):.8f} +/- {np.std(grads):.8f}")
        return path


# ============================================================================
# MAIN
# ============================================================================

def main():
    parser = argparse.ArgumentParser(description="Ping Unit 1 v3 - E8 Expeditionary Force")
    parser.add_argument("--mode", default="transponder",
                        choices=["transponder", "chamber", "triangulate", "junction", "full"])
    parser.add_argument("--samples", type=int, default=200)
    args = parser.parse_args()

    print("=" * 70)
    print("  PING UNIT 1 v3 - E8 Expeditionary Force")
    print(f"  Mode: {args.mode}")
    if args.mode != "transponder":
        print(f"  Samples: {args.samples}")
    print(f"  Logs: {BASE_DIR}")
    print("  Kill with: kill $(pgrep -f ping_unit_1)")
    print("=" * 70)
    print()

    instruments = {}
    if args.mode in ("transponder", "full"):
        instruments["transponder"] = Transponder()
    if args.mode in ("chamber", "full"):
        instruments["chamber"] = CloudChamber(args.samples)
    if args.mode in ("triangulate", "full"):
        instruments["triangulate"] = Triangulator(args.samples)
    if args.mode in ("junction", "full"):
        instruments["junction"] = JunctionReader(args.samples)

    while running:
        active = False
        for name, inst in instruments.items():
            result = inst.tick()
            if result is not False:
                active = True
        if not active and "transponder" not in instruments:
            break
        intervals = [inst.INTERVAL for inst in instruments.values() if hasattr(inst, "INTERVAL")]
        time.sleep(min(intervals) if intervals else 2.0)

    print()
    print("=" * 70)
    print("  RESULTS")
    print("=" * 70)
    for name, inst in instruments.items():
        if hasattr(inst, "save"):
            inst.save()


if __name__ == "__main__":
    main()
