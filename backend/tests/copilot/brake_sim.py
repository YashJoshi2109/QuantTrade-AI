"""Seeded continuous-stream simulation of the free-model brake: the REAL record / evaluate / trip / staging code
(only the clock and the arrival process are simulated), 7 days at a time, evaluated after every free answer.

    python tests/copilot/brake_sim.py            # prints the table used in docs/copilot-plan-tiers.md
"""
from __future__ import annotations

import os
import random
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.copilot import free_brake as fb  # noqa: E402

DAY = 86400.0
# (free-model answers a day, rollout %): the control stream is what the other free users produce:
#   control a day = free a day * (100 - rollout) / rollout;  at rollout 100 the stored baseline is used
VOLUMES: List[Tuple[int, int]] = [(20, 5), (100, 25), (500, 100)]
RATES = (0.03, 0.10, 0.20)


def _arrivals(rng: random.Random, per_day: float, days: int) -> List[float]:
    t, out, lam = 0.0, [], per_day / DAY
    while True:
        t += rng.expovariate(lam)
        if t >= days * DAY:
            return out
        out.append(t)


def simulate_week(rng: random.Random, free_per_day: int, rollout: int, p_free: float, p_control: float,
                  days: int = 7) -> Dict[str, float]:
    """One week.  Returns trips, permanent (0/1) and the first trip day."""
    fb.reset_for_tests(readable=True)
    os.environ["COPILOT_FREE_MODEL"] = "claude-haiku-5-5"
    os.environ["COPILOT_FREE_MODEL_ROLLOUT"] = str(rollout)
    t0 = 1_800_000_000.0
    clock = [t0]
    real_time = fb.time.time
    fb.time.time = lambda: clock[0]
    real_run, real_client = fb._run, fb._client
    fb._run, fb._client = (lambda fn: fn()), (lambda: None)
    trips = [0]
    real_trip = fb.trip

    def counting_trip(reason, now=None):
        before = fb.state()["trips"]
        real_trip(reason, now)
        trips[0] += 1 if fb.state()["trips"] != before or fb.state()["cooling_off"] else 0
    fb.trip = counting_trip
    try:
        if rollout >= 100:
            with fb._lock:
                fb._baseline.update({"fail_rate": p_control, "n": 300, "at": t0})
        events: List[Tuple[float, str]] = [(t, fb.FREE) for t in _arrivals(rng, free_per_day, days)]
        if rollout < 100:
            events += [(t, fb.CONTROL) for t in _arrivals(rng, free_per_day * (100 - rollout) / rollout, days)]
        events.sort()
        first = None
        for t, bucket in events:
            clock[0] = t0 + t
            fail = rng.random() < (p_free if bucket == fb.FREE else p_control)
            fb.record(bucket, answered=True, postcheck_ok=not fail, error=False)
            if first is None and trips[0]:
                first = t / DAY
        st = fb.state()
        return {"trips": trips[0], "permanent": 1 if (st["permanent"] or trips[0] >= len(fb.COOLOFF_STAGES_S) + 1) else 0,
                "first_day": first if first is not None else -1}
    finally:
        fb.time.time = real_time
        fb._run, fb._client = real_run, real_client
        fb.trip = real_trip


def table(trials: int, seed: int = 20261202, gap: float = 0.0, cells: Iterable[Tuple[int, int]] = VOLUMES,
          rates: Iterable[float] = RATES) -> List[Dict[str, float]]:
    rows = []
    for free_per_day, rollout in cells:
        for p in rates:
            rng = random.Random(f"{seed}:{free_per_day}:{rollout}:{p}:{gap}")
            res = [simulate_week(rng, free_per_day, rollout, p + gap, p) for _ in range(trials)]
            rows.append({"free_per_day": free_per_day, "rollout": rollout, "control_per_day": 0 if rollout >= 100 else
                         round(free_per_day * (100 - rollout) / rollout), "rate": p,
                         "trips_per_week": sum(r["trips"] for r in res) / trials,
                         "p_any_trip": sum(1 for r in res if r["trips"]) / trials,
                         "p_permanent": sum(r["permanent"] for r in res) / trials, "trials": trials})
    return rows


def detection(trials: int, gap: float, seed: int = 7) -> List[Dict[str, float]]:
    """Power: the free model truly fails ``gap`` more often than the control (base rate 10%).  Reports the share
    of weeks with at least one trip and the median day of the first trip."""
    rows = []
    for free_per_day, rollout in VOLUMES:
        rng = random.Random(f"d:{seed}:{free_per_day}:{gap}")
        res = [simulate_week(rng, free_per_day, rollout, 0.10 + gap, 0.10) for _ in range(trials)]
        firsts = sorted(r["first_day"] for r in res if r["first_day"] >= 0)
        rows.append({"free_per_day": free_per_day, "rollout": rollout, "gap": gap,
                     "p_trip_in_week": len(firsts) / trials,
                     "median_first_day": firsts[len(firsts) // 2] if firsts else None})
    return rows


if __name__ == "__main__":
    import logging
    logging.disable(logging.CRITICAL)
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 200
    print("equal true failure rates (false trips), 7 days, %d weeks per cell" % n)
    print("free/day rollout control/day rate | trips/week  P(any trip)  P(permanent off)")
    for r in table(n):
        print(f"{r['free_per_day']:>7} {r['rollout']:>6}% {r['control_per_day']:>9} {r['rate']:>5.0%} | "
              f"{r['trips_per_week']:>10.3f} {r['p_any_trip']:>12.3f} {r['p_permanent']:>16.3f}")
    for g in (0.15, 0.20):
        print(f"\ntrue gap {g:.0%} over a 10% control")
        for r in detection(max(50, n // 2), g):
            print(f"{r['free_per_day']:>7}/day rollout {r['rollout']:>3}%: trips in the week {r['p_trip_in_week']:.2f}, "
                  f"median first trip day {r['median_first_day']}")
