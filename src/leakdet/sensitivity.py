"""How much of the 2019 detection result depends on the evaluation set-up.

Nothing here feeds back into tuning; the chosen parameters stay the 2018 ones.

* ``blind_schedule`` - what alarms raised at fixed intervals, without looking at
  any data, score under the same event-matching rule;
* ``latest_credit`` - the same alarms with each hit credited to the most recent
  open leak instead of the earliest one;
* ``top_settings`` - the best-ranked 2018 settings of each detector, all run on
  2019, to show whether the comparison rests on one grid point;
* ``random_pipe_level`` - BattLeDIM score of the detector's alarm times with
  pipes drawn at random.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .battledim import score_detections
from .evaluation import Alarm, events_in, match_alarms, match_by_area, window_end
from .io import Leak
from .train import run_cusum, run_mnf

COUNTS = ("detected", "false_positives", "n_alarms", "median_delay_h")


def _abrupt(per_leak: pd.DataFrame) -> dict:
    a = per_leak[per_leak["kind"] == "abrupt"]
    return {
        "abrupt_detected": int(a["detected"].sum()),
        "abrupt_median_delay_h": float(a["delay_h"].median()) if a["detected"].any() else None,
    }


def blind_schedule(
    n_alarms: int,
    leaks: list[Leak],
    start: pd.Timestamp,
    end: pd.Timestamp,
    leak_area: dict[str, str],
    n_offsets: int = 50,
) -> dict:
    """Score ``n_alarms`` equally spaced alarms, averaged over ``n_offsets`` phases.

    The area-aware count assumes every alarm names the area with most leaks (A+B).
    """
    step = (end - start) / n_alarms
    rows = []
    for j in range(n_offsets):
        times = [start + step * (i + j / n_offsets) for i in range(n_alarms)]
        r = match_alarms(times, leaks, start, end)
        ra = match_by_area([Alarm(t, "schedule", "AB") for t in times], leaks, start, end, leak_area)
        rows.append((r["detected"], r["false_positives"], r["median_delay_h"], ra["detected"]))
    det, fp, delay, det_area = np.array(rows, dtype=float).T
    return {
        "n_alarms": n_alarms,
        "interval_days": step / pd.Timedelta(days=1),
        "n_offsets": n_offsets,
        "min_detected": int(det.min()),
        "mean_detected": float(det.mean()),
        "mean_false_positives": float(fp.mean()),
        "mean_median_delay_h": float(delay.mean()),
        "min_median_delay_h": float(delay.min()),
        "max_median_delay_h": float(delay.max()),
        "mean_detected_area_aware": float(det_area.mean()),
    }


def latest_credit(times: list[pd.Timestamp], leaks: list[Leak], start: pd.Timestamp, end: pd.Timestamp) -> dict:
    """Score the same alarms with hits credited to the latest-starting open leak."""
    early = match_alarms(times, leaks, start, end)["per_leak"].set_index("link")
    late = match_alarms(times, leaks, start, end, credit="latest")
    pl = late["per_leak"].set_index("link")
    gained = pl.index[(pl["kind"] == "abrupt") & pl["detected"] & ~early["detected"].reindex(pl.index)]
    return {**{k: late[k] for k in COUNTS}, **_abrupt(late["per_leak"]), "abrupt_only_with_latest_credit": list(gained)}


def top_settings(daily, tuned: dict, leaks: list[Leak], sensor_area: dict[str, str], start, end) -> dict:
    """2019 result of the five best 2018 settings per detector (in 2018 order)."""
    scale = pd.Series(tuned["pressure_scale"])
    out = {}
    for method in ("mnf_threshold", "pressure_cusum"):
        rows = []
        for row in tuned[method]["top"]:
            p = {k: row[k] for k in tuned[method]["params"]}
            al = run_mnf(daily, p) if method == "mnf_threshold" else run_cusum(daily, p, scale, sensor_area)
            r = match_alarms([a.time for a in al], leaks, start, end)
            rows.append({"params": p, "f1_2018": row["f1"], **{k: r[k] for k in COUNTS}, **_abrupt(r["per_leak"])})
        out[method] = rows
    return out


def window_coverage_pct(leaks: list[Leak], start: pd.Timestamp, end: pd.Timestamp) -> float:
    """Share of the period (hourly grid) during which at least one leak window is open."""
    hours = pd.date_range(start, end, freq="h", inclusive="left")
    ev = events_in(leaks, start, end)
    return 100 * float(np.mean([any(lk.start <= t <= window_end(lk) for lk in ev) for t in hours]))


def evaluation_checks(daily, tuned, alarms, leaks, sensor_area, leak_area, start, end) -> dict:
    n = sum(start <= a.time < end for a in alarms["pressure_cusum"])
    return {
        "window_coverage_pct": window_coverage_pct(leaks, start, end),
        "schedule_same_alarms": blind_schedule(n, leaks, start, end, leak_area),
        "schedule_weekly": blind_schedule(52, leaks, start, end, leak_area),
        "latest_credit": {
            m: latest_credit([a.time for a in alarms[m]], leaks, start, end) for m in ("mnf_threshold", "pressure_cusum")
        },
        "top_settings": top_settings(daily, tuned, leaks, sensor_area, start, end),
    }


def random_pipe_level(
    times: list[pd.Timestamp], detector_score: float, leaks, leak_series, net, dist, idx, n_sim: int = 500, seed: int = 0
) -> dict:
    """BattLeDIM score when each alarm time reports a uniformly random pipe."""
    rng = np.random.default_rng(seed)
    pipes = list(net.pipes)
    res = []
    for _ in range(n_sim):
        picks = rng.integers(len(pipes), size=len(times))
        res.append(score_detections([(pipes[i], t) for i, t in zip(picks, times)], leaks, leak_series, net, dist, idx))
    total = np.array([r["total_score_eur"] for r in res])
    lo, hi = np.percentile(total, [2.5, 97.5])
    return {
        "n_sim": n_sim,
        "central_pct": 95,
        "mean_score_eur": float(total.mean()),
        "p2_5_score_eur": float(lo),
        "p97_5_score_eur": float(hi),
        "mean_true_positives": float(np.mean([r["true_positives"] for r in res])),
        "share_at_least_detector_pct": 100 * float(np.mean(total >= detector_score)),
    }
