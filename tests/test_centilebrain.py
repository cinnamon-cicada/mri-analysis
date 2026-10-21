"""Tests for backend/centilebrain.py — CentileBrain GAMLSS normative scores.

Golden values in fixtures/centilebrain_golden.json come from gamlss::z.scores()
in R (tools/centilebrain/export.sh), at ages off the exported grid, so these
check the Python CDFs and interpolation against R, not against themselves.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "backend"))

import centilebrain  # noqa: E402

GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "centilebrain_golden.json").read_text())


@pytest.mark.parametrize("case", GOLDEN, ids=lambda c: f"{c['set']}-{c['sex']}-{c['region']}")
def test_z_scores_match_gamlss(case):
    for age, value, expected in zip(case["age"], case["value"], case["z"]):
        z = centilebrain.z_score(case["set"], case["sex"], case["region"], age, value)
        assert z == pytest.approx(expected, abs=0.02)


def test_golden_cases_cover_every_family():
    models = centilebrain._load()["models"]
    families = {models[c["set"]][c["sex"]][c["region"]]["family"] for c in GOLDEN}
    assert families == {"NO", "BCCGo", "BCPEo", "BCTo"}


def test_median_value_scores_near_zero():
    model = centilebrain._load()["models"]["subcorticalvolume"]["female"]["Lhippo"]
    mu = centilebrain._params_at(model, 40.0)["mu"]
    assert centilebrain.z_score("subcorticalvolume", "female", "Lhippo", 40.0, mu) == pytest.approx(0, abs=0.05)


def _write_stats(subject_dir: Path, aseg_rows: dict, dk_thickness: dict = None):
    stats = subject_dir / "stats"
    stats.mkdir(parents=True)
    lines = ["# Measure EstimatedTotalIntraCranialVol, eTIV, Estimated Total Intracranial Volume, 1500000.0, mm^3"]
    for i, (name, vol) in enumerate(aseg_rows.items(), start=1):
        lines.append(f"{i} {i} 1000 {vol} {name} 0 0 0 0 0")
    (stats / "aseg.stats").write_text("\n".join(lines) + "\n")
    if dk_thickness:
        for hemi in ("lh", "rh"):
            rows = [f"{r} 1000 800 2400 {t} 0.5 0.1 0.02 10 1.5" for r, t in dk_thickness.items()]
            (stats / f"{hemi}.aparc.stats").write_text("# header\n" + "\n".join(rows) + "\n")


def test_normative_percentiles_scores_subcortical_and_dk_thickness(tmp_path):
    _write_stats(
        tmp_path,
        {"Left-Thalamus": 7600.0, "Right-Thalamus-Proper": 7500.0, "Left-Hippocampus": 3000.0},
        {"entorhinal": 3.2, "pericalcarine": 1.6},
    )
    result = centilebrain.normative_percentiles(str(tmp_path), age=25, sex="female")

    volumes = {label: pct for label, pct, _ in result["volume_percentiles"]}
    assert set(volumes) == {"Left Thalamus", "Right Thalamus", "Left Hippocampus"}
    assert 0.3 < volumes["Left Thalamus"] < 0.7
    assert volumes["Left Hippocampus"] < 0.05  # far below the age-25 female median (~4100 mm^3)
    assert len(result["thickness_percentiles"]) == 4
    pcts = [p for _, p, _ in result["volume_percentiles"]]
    assert pcts == sorted(pcts, reverse=True)


def test_thickness_skipped_without_dk_parcellation(tmp_path):
    _write_stats(tmp_path, {"Left-Putamen": 5000.0})
    result = centilebrain.normative_percentiles(str(tmp_path), age=30, sex="male")
    assert result["thickness_percentiles"] == []
    assert len(result["volume_percentiles"]) == 1


def test_same_volume_scores_differently_by_sex(tmp_path):
    _write_stats(tmp_path, {"Left-Thalamus": 7600.0})
    female = centilebrain.normative_percentiles(str(tmp_path), age=25, sex="female")["volume_percentiles"][0][1]
    male = centilebrain.normative_percentiles(str(tmp_path), age=25, sex="male")["volume_percentiles"][0][1]
    assert male < female


@pytest.mark.parametrize("age", [2.9, 90.1])
def test_out_of_range_age_returns_none(tmp_path, age):
    _write_stats(tmp_path, {"Left-Putamen": 5000.0})
    assert centilebrain.normative_percentiles(str(tmp_path), age=age, sex="female") is None


def test_invalid_sex_rejected(tmp_path):
    with pytest.raises(ValueError):
        centilebrain.normative_percentiles(str(tmp_path), age=30, sex="other")
