"""
Age- and sex-specific normative scores from CentileBrain's GAMLSS models.

CentileBrain (Ge et al., Lancet Digital Health 2024) fitted one LMS-style
GAMLSS curve per sex and region on 37,407 healthy individuals aged 3-90. The
curves were exported by tools/centilebrain/export.sh into
benchmark/centilebrain_gamlss.json as mu/sigma/nu/tau sampled on an age grid;
this module interpolates them and reproduces gamlss's CDFs, so R is never
needed at runtime. Unlike a single population mean/SD, these curves model
skew and age-dependent spread, so tail percentiles stay calibrated.

The models are not adjusted for head size (ICV): CentileBrain's ICV-adjusted
models were trained on mean-centred data whose means aren't published.

Measures use the FreeSurfer aseg (subcortical) and Desikan-Killiany
(lh/rh.aparc.stats, thickness) parcellations. FastSurfer only writes the
latter when run with --fsaparc; without it, thickness is simply not scored.
"""
import json
from functools import lru_cache
from math import exp, lgamma, log
from pathlib import Path
from typing import Dict, List, Optional

from scipy.special import gammainc
from scipy.stats import norm, t as student_t

from freesurfer_stats import iter_region_thickness_rows, iter_structure_rows

_MODELS_JSON = Path(__file__).parent / "benchmark" / "centilebrain_gamlss.json"

SEXES = ("female", "male")

# CentileBrain region key -> (aseg structure names, display label). Thalamus
# is "Left-Thalamus-Proper" in FreeSurfer < 7 and "Left-Thalamus" after.
_SUBCORTICAL = {
    "Lthal": (("Left-Thalamus", "Left-Thalamus-Proper"), "Left Thalamus"),
    "Rthal": (("Right-Thalamus", "Right-Thalamus-Proper"), "Right Thalamus"),
    "Lcaud": (("Left-Caudate",), "Left Caudate"),
    "Rcaud": (("Right-Caudate",), "Right Caudate"),
    "Lput": (("Left-Putamen",), "Left Putamen"),
    "Rput": (("Right-Putamen",), "Right Putamen"),
    "Lpal": (("Left-Pallidum",), "Left Pallidum"),
    "Rpal": (("Right-Pallidum",), "Right Pallidum"),
    "Lhippo": (("Left-Hippocampus",), "Left Hippocampus"),
    "Rhippo": (("Right-Hippocampus",), "Right Hippocampus"),
    "Lamyg": (("Left-Amygdala",), "Left Amygdala"),
    "Ramyg": (("Right-Amygdala",), "Right Amygdala"),
    "Laccumb": (("Left-Accumbens-area",), "Left Accumbens"),
    "Raccumb": (("Right-Accumbens-area",), "Right Accumbens"),
}


@lru_cache(maxsize=1)
def _load() -> dict:
    with open(_MODELS_JSON) as f:
        return json.load(f)


def age_range() -> tuple:
    a = _load()["age"]
    return a["min"], a["max"]


def _params_at(model: dict, age: float) -> dict:
    """Linearly interpolate the exported parameter curves at `age`."""
    a = _load()["age"]
    pos = (age - a["min"]) / a["step"]
    i = min(int(pos), len(model["mu"]) - 2)
    frac = pos - i
    return {
        k: model[k][i] + frac * (model[k][i + 1] - model[k][i])
        for k in ("mu", "sigma", "nu", "tau") if k in model
    }


def _pe_cdf(q: float, tau: float) -> float:
    """CDF of the standard power exponential distribution (gamlss pPE)."""
    c = exp(0.5 * (-(2 / tau) * log(2) + lgamma(1 / tau) - lgamma(3 / tau)))
    s = 0.5 * abs(q / c) ** tau
    f = gammainc(1 / tau, s)
    return 0.5 * (1 + f * (1 if q > 0 else -1 if q < 0 else 0))


def _box_cox_cdf(y: float, p: dict, base_cdf) -> float:
    """CDF of the BCCGo/BCPEo/BCTo families: Box-Cox transform, then the
    base distribution renormalised for the truncation y > 0 (as gamlss's
    pBCCGo/pBCPEo/pBCTo do)."""
    mu, sigma, nu = p["mu"], p["sigma"], p["nu"]
    if abs(nu) > 1e-6:
        z = ((y / mu) ** nu - 1) / (nu * sigma)
    else:
        z = log(y / mu) / sigma
    bound = 1 / (sigma * abs(nu)) if abs(nu) > 1e-6 else float("inf")
    f = base_cdf(z)
    upper = base_cdf(bound)
    if nu > 0:
        return (f - base_cdf(-bound)) / upper
    return f / upper


def z_score(set_name: str, sex: str, region: str, age: float, value: float) -> float:
    """Normative z-score of `value` for a person of this sex and age, i.e.
    gamlss::z.scores() — qnorm of the fitted distribution's CDF."""
    model = _load()["models"][set_name][sex][region]
    p = _params_at(model, age)
    family = model["family"]
    if family == "NO":
        return (value - p["mu"]) / p["sigma"]
    if value <= 0:
        raise ValueError(f"{region}: non-positive value {value}")
    if family == "BCCGo":
        cdf = _box_cox_cdf(value, p, norm.cdf)
    elif family == "BCPEo":
        cdf = _box_cox_cdf(value, p, lambda q: _pe_cdf(q, p["tau"]))
    elif family == "BCTo":
        cdf = _box_cox_cdf(value, p, lambda q: student_t.cdf(q, p["tau"]))
    else:
        raise ValueError(f"Unsupported family {family}")
    return float(norm.ppf(cdf))


def _extract_subcortical(subject_dir: Path) -> Dict[str, float]:
    stats_file = subject_dir / "stats" / "aseg.stats"
    if not stats_file.exists():
        return {}
    rows = dict(iter_structure_rows(stats_file))
    out = {}
    for key, (names, _) in _SUBCORTICAL.items():
        for name in names:
            if name in rows:
                out[key] = rows[name]
                break
    return out


def _extract_dk_thickness(subject_dir: Path) -> Dict[str, float]:
    """Desikan-Killiany thickness, keyed like the models (L_/R_<region>)."""
    out = {}
    regions = set(_load()["models"]["thickness"]["female"])
    for hemi, prefix in (("lh", "L_"), ("rh", "R_")):
        stats_file = subject_dir / "stats" / f"{hemi}.aparc.stats"
        if not stats_file.exists():
            continue
        for region, thickness in iter_region_thickness_rows(stats_file):
            key = prefix + region
            if key in regions:
                out[key] = thickness
    return out


def _thickness_label(key: str) -> str:
    side = "Left" if key.startswith("L_") else "Right"
    return f"{side} {key[2:]} thickness"


def normative_percentiles(subject_dir: str, age: float, sex: str) -> Optional[dict]:
    """
    Score one subject's FastSurfer output against CentileBrain's age- and
    sex-specific norms.

    Returns None when the subject is outside the models' age range, otherwise
        {
          "volume_percentiles": [[label, percentile, measured_value], ...],
          "thickness_percentiles": [[label, percentile, measured_value], ...],
        }
    with percentiles in [0, 1], sorted descending like compare_to_benchmark().
    """
    if sex not in SEXES:
        raise ValueError(f"sex must be one of {SEXES}")
    lo, hi = age_range()
    if not lo <= age <= hi:
        return None

    path = Path(subject_dir)
    volumes: List[list] = []
    for key, value in _extract_subcortical(path).items():
        z = z_score("subcorticalvolume", sex, key, age, value)
        volumes.append([_SUBCORTICAL[key][1], float(norm.cdf(z)), value])

    thickness: List[list] = []
    for key, value in _extract_dk_thickness(path).items():
        z = z_score("thickness", sex, key, age, value)
        thickness.append([_thickness_label(key), float(norm.cdf(z)), value])

    volumes.sort(key=lambda r: r[1], reverse=True)
    thickness.sort(key=lambda r: r[1], reverse=True)
    return {"volume_percentiles": volumes, "thickness_percentiles": thickness}
