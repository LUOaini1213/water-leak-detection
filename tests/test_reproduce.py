"""Offline reproduction of committed results from committed derived inputs."""
import json

import numpy as np
import pandas as pd
import pytest

from conftest import FIX, load_json
from leakdet import battledim as bd
from leakdet.evaluation import chance_level, match_alarms, match_by_area
from leakdet.features import fit_residual_model, leak_free_end
from leakdet.network import hydraulic_areas
from leakdet.sensitivity import evaluation_checks, random_pipe_level
from leakdet.train import CUTOFF, run_all

EVAL_END = pd.Timestamp("2020-01-01")


@pytest.fixture(scope="module")
def alarms(daily_inputs, lnet):
    areas = hydraulic_areas(lnet)
    sensor_area = {c[4:]: areas[c[4:]] for c in daily_inputs.columns if c.startswith("res_")}
    tuned = load_json("tuning_2018.json")
    al = run_all(daily_inputs, tuned, sensor_area)
    to_ab = {"A": "AB", "B": "AB", "C": "C"}
    for lst in al.values():
        for a in lst:
            a.area = to_ab.get(a.area, a.area)
    return al


def _leak_area(lnet, leaks):
    areas = hydraulic_areas(lnet)
    return {lk.link: ("C" if areas[lnet.pipes[lk.link][0]] == "C" else "AB") for lk in leaks}


def test_detection_summary_reproduced(alarms, leaks, lnet):
    det = load_json("detection_summary.json")
    leak_area = _leak_area(lnet, leaks)
    for method, al in alarms.items():
        scope = [lk for lk in leaks if leak_area[lk.link] == "C"] if method == "balance_cusum" else leaks
        r = match_alarms([a.time for a in al], scope, CUTOFF, EVAL_END)
        ra = match_by_area(al, scope, CUTOFF, EVAL_END, leak_area)
        want, want_a = det["methods"][method]["eval_2019"], det["methods"][method]["eval_2019_area_aware"]
        for key in ("n_events", "detected", "missed", "false_positives", "duplicates", "n_alarms"):
            assert r[key] == want[key], (method, key)
            assert ra[key] == want_a[key], (method, key)
        if want["median_delay_h"] is not None:
            assert r["median_delay_h"] == pytest.approx(want["median_delay_h"])


def _assert_same(got, want, where=""):
    if isinstance(want, dict):
        assert got.keys() == want.keys(), where
        for k in want:
            _assert_same(got[k], want[k], f"{where}.{k}")
    elif isinstance(want, list):
        assert len(got) == len(want), where
        for i, (g, w) in enumerate(zip(got, want)):
            _assert_same(g, w, f"{where}[{i}]")
    elif isinstance(want, float):
        assert got == pytest.approx(want), where
    else:
        assert got == want, where


def test_evaluation_checks_reproduced(alarms, daily_inputs, leaks, lnet):
    """Blind schedules, latest-leak crediting and runner-up settings, from the committed daily inputs."""
    areas = hydraulic_areas(lnet)
    sensor_area = {c[4:]: areas[c[4:]] for c in daily_inputs.columns if c.startswith("res_")}
    got = evaluation_checks(
        daily_inputs, load_json("tuning_2018.json"), alarms, leaks, sensor_area, _leak_area(lnet, leaks), CUTOFF, EVAL_END
    )
    _assert_same(got, load_json("evaluation_checks.json"))


def test_random_alarm_reference_reproduced(leaks):
    det = load_json("detection_summary.json")["methods"]
    for method in ("mnf_threshold", "pressure_cusum"):
        want = det[method]["chance_2019"]
        _assert_same(chance_level(want["n_alarms"], leaks, CUTOFF, EVAL_END, n_sim=2000, seed=0), want, method)


def test_random_pipe_hits_reproduced(alarms, leaks, lnet):
    """The EUR values need the raw leak series; the hit counts do not, so they are checked offline."""
    ref = load_json("battledim_score.json")
    scored = bd.active_leaks(leaks)
    no_water = {lk.link: np.zeros(1) for lk in scored}
    dist, idx = bd.node_distances(lnet)
    subs = [(bd.candidate_pipe(lnet, a.ranking[0]), a.time) for a in alarms["pressure_cusum"] if a.time >= CUTOFF]
    r = bd.score_detections(subs, scored, no_water, lnet, dist, idx)
    assert (r["true_positives"], r["false_positives"]) == (ref["true_positives"], ref["false_positives"])
    rnd = ref["random_pipes_same_times"]
    got = random_pipe_level([t for _, t in subs], 0.0, scored, no_water, lnet, dist, idx, n_sim=rnd["n_sim"])
    assert got["mean_true_positives"] == pytest.approx(rnd["mean_true_positives"])


def test_alarm_log_reproduced(alarms):
    log = pd.read_csv(__import__("conftest").RESULTS / "alarms.csv", parse_dates=["time"])
    for method, al in alarms.items():
        assert list(log.loc[log["method"] == method, "time"]) == [a.time for a in al]
        tops = log.loc[log["method"] == method, "top_sensors"].fillna("").tolist()
        assert tops == [" ".join(a.ranking[:3]) for a in al]


def test_residual_model_reproduced_from_training_window(lnet, leaks):
    hourly = pd.read_csv(FIX / "hourly_train_window.csv.gz", index_col=0, parse_dates=True)
    areas = hydraulic_areas(lnet)
    sensors = [c for c in hourly.columns if c != "T1"]
    end = leak_free_end([lk for lk in leaks if lk.start < CUTOFF])
    assert hourly.index.max() < end
    model = fit_residual_model(hourly, sensors, areas, end, CUTOFF)
    ref = load_json("residual_model.json")
    assert model.features == ref["features"]
    for s, coef in ref["coefficients"].items():
        # the fixture is rounded to 1e-6 m; coefficients agree to well below sensor resolution
        pred_ref = np.column_stack([hourly[ref["features"][s]].to_numpy(), np.ones(len(hourly))]) @ np.array(coef)
        pred = np.column_stack([hourly[model.features[s]].to_numpy(), np.ones(len(hourly))]) @ model.coefs[s]
        assert np.max(np.abs(pred - pred_ref)) < 1e-3, s
