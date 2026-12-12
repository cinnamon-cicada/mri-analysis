"""
Local pipeline test — exercises the full Python analysis logic without Docker or GCP.

Layer 1: prepare_for_fastsurfer()       — NIfTI reorientation and compression
Layer 3: compare_to_benchmark()         — full percentile computation against HCP-YA CSV
Layer 4: Full end-to-end API pipeline   — upload → LocalQueue → process_job (Docker mocked)
                                           → compare_to_benchmark → results endpoint
                                           All results asserted non-zero.

Five synthetic subjects are used.  NIfTI files come from nibabel's bundled anatomical.nii
(a real T1w brain, ~68 KB).  FreeSurfer stats files are hand-crafted fixtures that mirror
the exact format FastSurfer produces, letting the parsing and analysis code run for real.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import nibabel as nib
import nibabel.orientations as nio
import numpy as np
import pytest
from fastapi.testclient import TestClient

# ── make backend importable ───────────────────────────────────────────────────
BACKEND = Path(__file__).parent.parent / "backend"
sys.path.insert(0, str(BACKEND))

# nibabel's built-in anatomical scan (real brain, ~68 KB uncompressed)
_NIB_ANAT = Path(nib.__file__).parent / "tests" / "data" / "anatomical.nii"

SUBJECTS = ["sub-001", "sub-002", "sub-003", "sub-004", "sub-005"]

# Subcortical volumes — chosen from aseg_mapping keys so extract_aseg_stats picks them up.
# Values are close to HCP-YA means so percentiles land around 0.50.
VOLUME_VALUES = {
    "Left-Caudate":          3816.0,
    "Right-Caudate":         3851.0,
    "Left-Putamen":          5571.0,
    "Right-Putamen":         5610.0,
    "Left-Accumbens-area":    540.0,
    "Right-Accumbens-area":   490.0,
    "Left-Cerebellum-Cortex":  62000.0,
    "Right-Cerebellum-Cortex": 63000.0,
}
ETIV = 1_500_000.0

# Cortical thickness — regions in preprocess.thickness_regions so extract_aparc_stats
# maps them to FS_L/R_*_Thck column names that exist in the HCP-YA CSV.
THICKNESS_VALUES = {
    "superiorfrontal":           2.45,
    "rostralmiddlefrontal":      2.30,
    "caudalmiddlefrontal":       2.20,
    "lateralorbitofrontal":      2.60,
    "medialorbitofrontal":       2.55,
    "rostralanteriorcingulate":  2.80,
    "caudalanteriorcingulate":   2.75,
}


# ─────────────────────────────────────────────────────────────────────────────
# Helpers — synthetic FreeSurfer stats files
# ─────────────────────────────────────────────────────────────────────────────

def _aseg_stats(etiv: float, volumes: dict, scale: float = 1.0) -> str:
    lines = [
        "# Title Segmentation Statistics",
        "# generating_program mri_segstats",
        f"# Measure EstimatedTotalIntraCranialVol, eTIV,"
        f" Estimated Total Intracranial Volume, {etiv * scale:.1f}, mm^3",
    ]
    for i, (name, vol) in enumerate(volumes.items(), start=1):
        v = vol * scale
        lines.append(
            f"  {i:3d}   {i:3d}   {int(v):8d}   {v:10.1f}  {name}"
            "  0  0.0  0.0  0.0  0.0"
        )
    return "\n".join(lines) + "\n"


def _aparc_stats(thickness: dict, scale: float = 1.0) -> str:
    lines = [
        "# ColHeaders StructName NumVert SurfArea GrayVol"
        " ThickAvg ThickStd MeanCurv GausCurv FoldInd CurvInd",
    ]
    for name, thick in thickness.items():
        t = thick * scale
        lines.append(
            f"{name}   1000   800   2400   {t:.4f}"
            "   0.50   0.12   0.02   10   1.5"
        )
    return "\n".join(lines) + "\n"


def _populate_fastsurfer_output(base: Path, subject_id: str, scale: float = 1.0):
    """
    Write synthetic FreeSurfer stats into the directory tree FastSurfer produces.

    Created files:
      <base>/<subject_id>/stats/aseg.stats
      <base>/<subject_id>/stats/{lh,rh}.aparc.stats
      <base>/<subject_id>/stats/{lh,rh}.aparc.DKTatlas.mapped.stats
      <base>/<subject_id>/stats/{lh,rh}.aparc.DKTatlas.stats          (extract_aparc_stats)
    """
    stats_dir = base / subject_id / "stats"
    stats_dir.mkdir(parents=True, exist_ok=True)

    (stats_dir / "aseg.stats").write_text(_aseg_stats(ETIV, VOLUME_VALUES, scale=scale))
    aparc = _aparc_stats(THICKNESS_VALUES, scale=scale)
    for hemi in ("lh", "rh"):
        (stats_dir / f"{hemi}.aparc.stats").write_text(aparc)
        (stats_dir / f"{hemi}.aparc.DKTatlas.mapped.stats").write_text(aparc)
        (stats_dir / f"{hemi}.aparc.DKTatlas.stats").write_text(aparc)


# Place a real 1 mm isotropic T1w scan here to enable TestFullPipeline.
# Any .nii.gz brain scan works; FastSurfer requires proper resolution.
TEST_SCAN = Path(__file__).parent / "fixtures" / "test_scan.nii.gz"

requires_scan = pytest.mark.skipif(
    not TEST_SCAN.exists(),
    reason=f"No test scan found — place a T1w .nii.gz at {TEST_SCAN}",
)


# The smoke test starts a real FastSurfer container, which exits immediately
# without a FreeSurfer license. license.txt is gitignored, so CI has none.
requires_license = pytest.mark.skipif(
    not (Path(__file__).resolve().parent.parent / "license.txt").exists(),
    reason="No FreeSurfer license.txt at the repo root",
)


def _real_brain_nii_gz() -> bytes:
    """Return the bytes of the test scan placed at tests/fixtures/test_scan.nii.gz."""
    return TEST_SCAN.read_bytes()


# ─────────────────────────────────────────────────────────────────────────────
# Session-scoped fixtures for the static dataset tests
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def tmp_root(tmp_path_factory):
    return tmp_path_factory.mktemp("mri_test")


@pytest.fixture(scope="session")
def nifti_input_dir(tmp_root):
    """
    Five subject directories with real T1w NIfTI scans covering every
    code path in prepare_for_fastsurfer():

    sub-001  RAS orientation, uncompressed .nii     → compress only
    sub-002  LAS orientation, uncompressed .nii     → reorient + compress
    sub-003  RAS orientation, uncompressed .nii     → compress only (same path as 001)
    sub-004  Pre-ready .nii.gz                      → skipped entirely
    sub-005  2 mm isotropic, uncompressed .nii      → voxel-size warning, then compress
    """
    input_dir = tmp_root / "nifti_input"
    base_img = nib.load(str(_NIB_ANAT))

    def _save(sid, img, gz=False):
        anat = input_dir / sid / "anat"
        anat.mkdir(parents=True, exist_ok=True)
        suffix = ".nii.gz" if gz else ".nii"
        nib.save(img, str(anat / f"{sid}_T1w{suffix}"))

    img_ras = nib.as_closest_canonical(base_img)
    _save("sub-001", img_ras)

    ornt_ras = nio.axcodes2ornt(nib.aff2axcodes(img_ras.affine))
    ornt_las = nio.axcodes2ornt(("L", "A", "S"))
    transform = nio.ornt_transform(ornt_ras, ornt_las)
    data_las = nio.apply_orientation(np.asarray(img_ras.dataobj), transform)
    new_aff = img_ras.affine.copy()
    new_aff[:3, 0] = -new_aff[:3, 0]
    _save("sub-002", nib.Nifti1Image(data_las, new_aff))

    _save("sub-003", img_ras)
    _save("sub-004", img_ras, gz=True)

    zooms = img_ras.header.get_zooms()
    hdr5 = img_ras.header.copy()
    hdr5.set_zooms((2.0, 2.0, 2.0) + zooms[3:])
    _save("sub-005", nib.Nifti1Image(np.asarray(img_ras.dataobj), img_ras.affine, hdr5))

    return input_dir


FIXTURES_DIR = Path(__file__).parent / "fixtures" / "fastsurfer_output"


@pytest.fixture(scope="session")
def fastsurfer_output_dir():
    """
    Synthetic FastSurfer outputs for 5 subjects — written once to
    tests/fixtures/fastsurfer_output/ and reused across runs.
    """
    for i, sid in enumerate(SUBJECTS):
        _populate_fastsurfer_output(FIXTURES_DIR, sid, scale=1.0 + i * 0.02)
    return FIXTURES_DIR


@pytest.fixture(autouse=True)
def reset_singletons():
    """Reset module-level singletons and rate-limit counters between tests."""
    import storage
    import queue_system
    from app import limiter
    storage._backend = None
    queue_system._queue = None
    queue_system._local_semaphore = None
    limiter._storage.reset()
    yield
    storage._backend = None
    queue_system._queue = None
    queue_system._local_semaphore = None
    limiter._storage.reset()


# ─────────────────────────────────────────────────────────────────────────────
# Layer 1: NIfTI preprocessing
# ─────────────────────────────────────────────────────────────────────────────

class TestPreprocessing:
    def test_all_five_subjects_found(self, nifti_input_dir):
        from utils import prepare_for_fastsurfer
        assert set(prepare_for_fastsurfer(str(nifti_input_dir))) == set(SUBJECTS)

    def test_outputs_are_nii_gz(self, nifti_input_dir):
        from utils import prepare_for_fastsurfer
        prepare_for_fastsurfer(str(nifti_input_dir))
        for sid in SUBJECTS:
            assert (nifti_input_dir / sid / "anat" / f"{sid}_T1w.nii.gz").exists()

    def test_non_ras_reoriented_to_ras(self, nifti_input_dir):
        from utils import prepare_for_fastsurfer
        prepare_for_fastsurfer(str(nifti_input_dir))
        img = nib.load(str(nifti_input_dir / "sub-002" / "anat" / "sub-002_T1w.nii.gz"))
        assert nib.aff2axcodes(img.affine)[0] == "R"

    def test_uncompressed_becomes_gz(self, nifti_input_dir):
        from utils import prepare_for_fastsurfer
        prepare_for_fastsurfer(str(nifti_input_dir))
        gz = nifti_input_dir / "sub-003" / "anat" / "sub-003_T1w.nii.gz"
        assert gz.exists() and gz.stat().st_size > 0

    def test_pre_ready_subject_not_reprocessed(self, nifti_input_dir):
        from utils import prepare_for_fastsurfer
        gz = nifti_input_dir / "sub-004" / "anat" / "sub-004_T1w.nii.gz"
        mtime_before = gz.stat().st_mtime
        prepare_for_fastsurfer(str(nifti_input_dir))
        assert gz.stat().st_mtime == mtime_before


# ─────────────────────────────────────────────────────────────────────────────
# Layer 3: compare_to_benchmark() — full Python path against the real HCP-YA CSV
# ─────────────────────────────────────────────────────────────────────────────

class TestBenchmarkComparison:
    def test_returns_both_categories(self, fastsurfer_output_dir):
        from analysis import compare_to_benchmark
        r = compare_to_benchmark(str(fastsurfer_output_dir / "sub-001"))
        assert "volume_percentiles" in r and "thickness_percentiles" in r

    def test_volume_percentiles_non_empty(self, fastsurfer_output_dir):
        from analysis import compare_to_benchmark
        r = compare_to_benchmark(str(fastsurfer_output_dir / "sub-001"))
        assert len(r["volume_percentiles"]) > 0

    def test_thickness_percentiles_non_empty(self, fastsurfer_output_dir):
        from analysis import compare_to_benchmark
        r = compare_to_benchmark(str(fastsurfer_output_dir / "sub-001"))
        assert len(r["thickness_percentiles"]) > 0

    def test_all_percentiles_nonzero_and_in_range(self, fastsurfer_output_dir):
        from analysis import compare_to_benchmark
        r = compare_to_benchmark(str(fastsurfer_output_dir / "sub-001"))
        for label, pct, value in r["volume_percentiles"] + r["thickness_percentiles"]:
            assert pct is not None, f"{label}: got None"
            assert 0.0 < pct < 1.0, f"{label}: percentile {pct} out of (0, 1)"
            assert isinstance(value, float), f"{label}: measured value {value!r} is not a float"

    def test_labels_are_human_readable(self, fastsurfer_output_dir):
        from analysis import compare_to_benchmark
        r = compare_to_benchmark(str(fastsurfer_output_dir / "sub-001"))
        for label, _, _ in r["volume_percentiles"]:
            assert not label.startswith("FS_"), f"Raw CSV column leaked: {label}"

    def test_all_five_subjects_succeed(self, fastsurfer_output_dir):
        from analysis import compare_to_benchmark
        for sid in SUBJECTS:
            r = compare_to_benchmark(str(fastsurfer_output_dir / sid))
            assert len(r["volume_percentiles"]) > 0, f"{sid}: empty volume_percentiles"
            assert len(r["thickness_percentiles"]) > 0, f"{sid}: empty thickness_percentiles"

    def test_larger_volume_yields_higher_percentile(self, fastsurfer_output_dir):
        """sub-005 has 8 % larger volumes than sub-001 → higher percentile on shared regions."""
        from analysis import compare_to_benchmark
        r1 = compare_to_benchmark(str(fastsurfer_output_dir / "sub-001"))
        r5 = compare_to_benchmark(str(fastsurfer_output_dir / "sub-005"))
        pct1 = {l: p for l, p, _ in r1["volume_percentiles"] if p is not None}
        pct5 = {l: p for l, p, _ in r5["volume_percentiles"] if p is not None}
        common = set(pct1) & set(pct5)
        assert common, "No overlapping volume labels"
        label = next(iter(common))
        assert pct5[label] > pct1[label]


# ─────────────────────────────────────────────────────────────────────────────
# Layer 4: Full end-to-end API pipeline — Docker mocked, everything else real
#
# The fake FastSurfer writes synthetic stats into the expected output path.
# The full chain runs: upload → LocalQueue → process_job → compare_to_benchmark
# (with real HCP-YA CSV) → results stored → /results endpoint returns them.
# All percentile results are asserted to be non-None and non-zero.
# ─────────────────────────────────────────────────────────────────────────────

PIPELINE_OUTPUT_DIR = Path(__file__).parent / "fixtures" / "web_jobs"
REPO_ROOT = Path(__file__).parent.parent


def _fake_fastsurfer(subjects, input_dir, output_dir, freesurfer_license, n_threads=4):
    """Write synthetic FastSurfer stats without running Docker."""
    for subject_id in subjects:
        _populate_fastsurfer_output(Path(output_dir), subject_id)


@pytest.fixture
def pipeline_client(tmp_path, monkeypatch):
    """
    Full-pipeline TestClient — Docker mocked with synthetic stats.

    The fake FastSurfer writes synthetic stats into the expected output path so
    the full chain (upload → LocalQueue → process_job → compare_to_benchmark →
    /results) runs without Docker or a FreeSurfer license.
    """
    monkeypatch.chdir(tmp_path)

    import storage, queue_system, utils, deface
    storage._backend = None
    queue_system._queue = None

    PIPELINE_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("worker.FASTSURFER_OUTPUT_DIR", str(PIPELINE_OUTPUT_DIR))
    monkeypatch.setattr(utils, "run_fastsurfer_docker", _fake_fastsurfer)
    # pydeface/FSL aren't installed in the test environment; defacing itself
    # is covered separately in TestDefacing.
    monkeypatch.setattr(deface, "deface_file", lambda path: None)

    from app import app
    with TestClient(app, raise_server_exceptions=True) as client:
        yield client

    storage._backend = None
    queue_system._queue = None


@pytest.fixture
def concurrency_client(tmp_path, monkeypatch):
    """
    Like pipeline_client, but FastSurfer is gated behind a threading.Event so
    tests can hold jobs at "processing" deliberately — exercises the
    2-concurrent semaphore and 5-active capacity limit without timing races.
    The event is exposed as `client.gate`; call `.set()` to let jobs finish.
    """
    monkeypatch.chdir(tmp_path)

    import storage, queue_system, utils, deface
    storage._backend = None
    queue_system._queue = None

    gate = threading.Event()

    def _gated_fastsurfer(subjects, input_dir, output_dir, freesurfer_license, n_threads=4):
        gate.wait(timeout=10)
        for subject_id in subjects:
            _populate_fastsurfer_output(Path(output_dir), subject_id)

    PIPELINE_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("worker.FASTSURFER_OUTPUT_DIR", str(PIPELINE_OUTPUT_DIR))
    monkeypatch.setattr(utils, "run_fastsurfer_docker", _gated_fastsurfer)
    monkeypatch.setattr(deface, "deface_file", lambda path: None)

    from app import app
    with TestClient(app, raise_server_exceptions=True) as client:
        client.gate = gate
        yield client

    gate.set()
    storage._backend = None
    queue_system._queue = None


@pytest.fixture
def docker_pipeline_client(tmp_path, monkeypatch):
    """
    Full-pipeline TestClient — FastSurfer runs for real via Docker.

    Requires Docker socket access and license.txt at the repo root (or
    FREESURFER_LICENSE env var). Output persists in tests/fixtures/web_jobs/.

    Defacing is stubbed out: real pydeface/flirt takes minutes on this scan,
    which would eat the whole 30 s window before Docker ever started. Deface
    ordering is covered by TestDefacing.

    Every `docker run` the job launches is tagged with a per-test label so
    teardown can kill the container; otherwise the TestClient exit would block
    on the in-process LocalQueue task for the hours a real FastSurfer run takes.
    """
    monkeypatch.chdir(tmp_path)

    import storage, queue_system, utils, worker, deface
    storage._backend = None
    queue_system._queue = None

    PIPELINE_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(deface, "deface_file", lambda path: None)
    monkeypatch.setattr(worker, "FASTSURFER_OUTPUT_DIR", str(PIPELINE_OUTPUT_DIR))
    monkeypatch.setattr(
        worker,
        "FREESURFER_LICENSE",
        str(REPO_ROOT / "license.txt"),
    )

    label = f"mri-analysis-test={uuid.uuid4().hex}"
    stopping = threading.Event()
    real_run_subjects = utils._run_fastsurfer_subjects

    def _labelled_run_subjects(subjects, input_dir, output_dir, build_cmd, *args, **kwargs):
        def _build_labelled_cmd(subject_id, t1_file):
            if stopping.is_set():
                raise RuntimeError("test teardown in progress; not starting FastSurfer")
            cmd = build_cmd(subject_id, t1_file)
            if cmd[:2] == ["docker", "run"]:
                cmd = cmd[:2] + ["--label", label] + cmd[2:]
            return cmd
        return real_run_subjects(subjects, input_dir, output_dir, _build_labelled_cmd,
                                 *args, **kwargs)

    monkeypatch.setattr(utils, "_run_fastsurfer_subjects", _labelled_run_subjects)

    def _labelled_container_ids(running_only=False):
        return subprocess.run(
            ["docker", "ps", *([] if running_only else ["-a"]), "-q",
             "--filter", f"label={label}"],
            capture_output=True, text=True,
        ).stdout.split()

    def _kill_labelled_containers():
        ids = _labelled_container_ids()
        if ids:
            subprocess.run(["docker", "rm", "-f", *ids], capture_output=True)

    from app import app
    try:
        with TestClient(app, raise_server_exceptions=True) as client:
            client.running_containers = lambda: _labelled_container_ids(running_only=True)
            try:
                yield client
            finally:
                # Kill the container so the background job fails fast, then wait
                # for the job to settle before TestClient's exit awaits its task.
                # Repeat the kill: the container may not have started yet.
                stopping.set()
                deadline = time.time() + 60
                while time.time() < deadline:
                    _kill_labelled_containers()
                    if storage.get_storage().count_active_jobs() == 0:
                        break
                    time.sleep(1.0)
    finally:
        _kill_labelled_containers()

    storage._backend = None
    queue_system._queue = None


def _poll_until_done(client, job_id, timeout: float = 5400.0) -> str:
    """Return the final job status (completed/failed) or 'timeout'.
    Default timeout is 90 minutes to accommodate real FastSurfer runs."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = client.get(f"/status/{job_id}").json().get("status")
        if status in ("completed", "failed"):
            return status
        time.sleep(5.0)
    return "timeout"


@requires_scan
@requires_license
class TestDockerSmoke:
    """Verifies Docker connectivity by running the real pipeline for 30 s."""

    def test_job_runs_for_thirty_seconds(self, docker_pipeline_client):
        """Upload a scan and verify the job runs for 30 s without failing.

        A 'failed' status within 30 s means Docker is inaccessible or broken.
        'processing' after 30 s means Docker started successfully and is running.
        'completed' within 30 s is also accepted (unlikely with FastSurfer but valid).
        """
        resp = docker_pipeline_client.post(
            "/upload",
            files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
        )
        assert resp.status_code == 200
        job_id = resp.json()["job_id"]

        deadline = time.time() + 30
        while time.time() < deadline:
            status = docker_pipeline_client.get(f"/status/{job_id}").json().get("status")
            if status == "completed":
                return
            if status == "failed":
                error = docker_pipeline_client.get(f"/status/{job_id}").json().get("error", "")
                pytest.fail(f"Job failed within 30 s — Docker may not be accessible. Error: {error}")
            time.sleep(2.0)  # /status is rate-limited to 30/min

        final = docker_pipeline_client.get(f"/status/{job_id}").json().get("status")
        assert final == "processing", f"Expected 'processing' after 30 s, got '{final}'"
        assert docker_pipeline_client.running_containers(), \
            "Job is 'processing' but no FastSurfer container is running"


@requires_scan
class TestFullPipeline:
    def test_job_completes_successfully(self, pipeline_client):
        """Upload → background worker runs → job reaches 'completed' status."""
        resp = pipeline_client.post(
            "/upload",
            files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
        )
        assert resp.status_code == 200
        job_id = resp.json()["job_id"]

        status = _poll_until_done(pipeline_client, job_id)
        assert status == "completed", f"Job ended with status '{status}'"

    def test_results_are_non_empty(self, pipeline_client):
        """Results endpoint returns both volume and thickness percentile lists."""
        job_id = pipeline_client.post(
            "/upload",
            files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
        ).json()["job_id"]

        assert _poll_until_done(pipeline_client, job_id) == "completed"

        r = pipeline_client.get(f"/results/{job_id}")
        assert r.status_code == 200
        results = r.json()
        assert len(results["volume_percentiles"]) > 0, "No volume percentiles in results"
        assert len(results["thickness_percentiles"]) > 0, "No thickness percentiles in results"

    def test_all_percentiles_nonzero(self, pipeline_client):
        """Every returned percentile must be a real number in (0, 1) — no None, no zero."""
        job_id = pipeline_client.post(
            "/upload",
            files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
        ).json()["job_id"]

        assert _poll_until_done(pipeline_client, job_id) == "completed"

        results = pipeline_client.get(f"/results/{job_id}").json()
        all_pcts = results["volume_percentiles"] + results["thickness_percentiles"]
        for label, pct, value in all_pcts:
            assert pct is not None, f"{label}: got None"
            assert 0.0 < pct < 1.0, f"{label}: percentile {pct} out of (0, 1)"
            assert value is not None, f"{label}: measured value missing"

    def test_volume_labels_human_readable(self, pipeline_client):
        """Volume labels must come from human_readable_cols, not raw CSV column names."""
        job_id = pipeline_client.post(
            "/upload",
            files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
        ).json()["job_id"]

        assert _poll_until_done(pipeline_client, job_id) == "completed"

        results = pipeline_client.get(f"/results/{job_id}").json()
        for label, _, _ in results["volume_percentiles"]:
            assert not label.startswith("FS_"), f"Raw CSV column in output: {label}"

    def test_status_lifecycle(self, pipeline_client):
        """Job transitions through queued → processing/completed, never unknown states."""
        job_id = pipeline_client.post(
            "/upload",
            files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
        ).json()["job_id"]

        seen = set()
        deadline = time.time() + 15
        while time.time() < deadline:
            status = pipeline_client.get(f"/status/{job_id}").json().get("status")
            seen.add(status)
            if status in ("completed", "failed"):
                break
            time.sleep(0.1)

        assert "completed" in seen, f"Never reached completed; saw: {seen}"
        unknown = seen - {"queued", "processing", "completed", "failed"}
        assert not unknown, f"Unexpected status values: {unknown}"

    def test_unknown_job_returns_404(self, pipeline_client):
        assert pipeline_client.get("/status/00000000-0000-0000-0000-000000000000").status_code == 404
        assert pipeline_client.get("/results/00000000-0000-0000-0000-000000000000").status_code == 404

    def test_multiple_jobs_get_distinct_ids_and_results(self, pipeline_client):
        """Two uploads must produce two distinct job IDs and two independent result sets."""
        ids = []
        for _ in range(2):
            r = pipeline_client.post(
                "/upload",
                files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
            )
            assert r.status_code == 200
            ids.append(r.json()["job_id"])

        assert ids[0] != ids[1], "Duplicate job IDs"

        for job_id in ids:
            assert _poll_until_done(pipeline_client, job_id) == "completed"
            r = pipeline_client.get(f"/results/{job_id}")
            assert r.status_code == 200
            assert len(r.json()["volume_percentiles"]) > 0

    def test_age_and_sex_select_normative_comparison(self, pipeline_client):
        """With age/sex, results carry the CentileBrain comparison; /status
        doesn't echo the subject's age/sex back."""
        job_id = pipeline_client.post(
            "/upload",
            files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
            data={"age": "34", "sex": "female"},
        ).json()["job_id"]

        assert "subject" not in pipeline_client.get(f"/status/{job_id}").json()
        assert _poll_until_done(pipeline_client, job_id) == "completed"

        results = pipeline_client.get(f"/results/{job_id}").json()
        normative = results["normative"]
        assert normative["reference"] == "CentileBrain"
        assert normative["adjusted_for"] == ["age", "sex"]
        assert len(normative["volume_percentiles"]) > 0
        for label, pct, value in normative["volume_percentiles"]:
            assert 0.0 < pct < 1.0, f"{label}: percentile {pct} out of (0, 1)"
        for section in (results, normative):
            assert not {"age", "sex", "subject"} & set(section)

    def test_without_age_and_sex_no_normative_comparison(self, pipeline_client):
        job_id = pipeline_client.post(
            "/upload",
            files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
        ).json()["job_id"]

        assert _poll_until_done(pipeline_client, job_id) == "completed"
        assert pipeline_client.get(f"/results/{job_id}").json()["normative"] is None



class TestSubjectFields:
    """Optional age/sex upload fields: both or neither, validated before
    anything is stored."""

    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        import storage, queue_system
        storage._backend = None
        queue_system._queue = None
        from app import app, limiter
        limiter._storage.reset()
        with TestClient(app, raise_server_exceptions=True) as c:
            yield c
        storage._backend = None
        queue_system._queue = None

    @pytest.mark.parametrize("data", [
        {"age": "34"},
        {"sex": "female"},
        {"age": "abc", "sex": "female"},
        {"age": "0", "sex": "male"},
        {"age": "121", "sex": "male"},
        {"age": "34", "sex": "other"},
    ])
    def test_invalid_subject_rejected_and_nothing_stored(self, client, data):
        r = client.post(
            "/upload",
            files={"file": ("scan.nii.gz", b"not-a-scan", "application/gzip")},
            data=data,
        )
        assert r.status_code == 400
        assert r.json()["error"] == "invalid_subject"
        from storage import get_storage
        assert get_storage().count_active_jobs() == 0

    def test_valid_subject_stored_on_job(self, client, monkeypatch):
        import queue_system

        async def _noop(self, job_id, file_ref):
            return None

        monkeypatch.setattr(queue_system.LocalQueue, "enqueue", _noop)
        r = client.post(
            "/upload",
            files={"file": ("scan.nii.gz", b"not-a-scan", "application/gzip")},
            data={"age": " 34.5 ", "sex": "Female"},
        )
        assert r.status_code == 200
        from storage import get_storage
        job = get_storage().get_job(r.json()["job_id"])
        assert job["subject"] == {"age": 34.5, "sex": "female"}


@requires_scan
class TestConcurrencyControl:
    """LocalQueue's 2-slot semaphore and /upload's 5-active capacity limit."""

    def _upload(self, client):
        r = client.post(
            "/upload",
            files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
        )
        assert r.status_code == 200
        return r.json()["job_id"]

    def test_max_two_concurrent_processing(self, concurrency_client):
        """4 jobs submitted while gated: exactly 2 reach 'processing', 2 stay 'queued'."""
        ids = [self._upload(concurrency_client) for _ in range(4)]

        statuses = []
        deadline = time.time() + 5
        while time.time() < deadline:
            statuses = [concurrency_client.get(f"/status/{jid}").json()["status"] for jid in ids]
            if statuses.count("processing") == 2:
                break
            time.sleep(0.05)

        assert statuses.count("processing") == 2, f"Expected 2 processing, got: {statuses}"
        assert statuses.count("queued") == 2, f"Expected 2 queued, got: {statuses}"

        concurrency_client.gate.set()
        for jid in ids:
            assert _poll_until_done(concurrency_client, jid) == "completed"

    def test_sixth_active_job_returns_503(self, concurrency_client):
        """Once 5 jobs are queued/processing, the 6th upload is rejected with 503."""
        for _ in range(5):
            self._upload(concurrency_client)

        # This test targets the global active-job capacity limit specifically,
        # not the unrelated per-IP request rate limit (also 5, which every
        # TestClient request would otherwise trip first since they share one IP).
        from app import limiter
        limiter._storage.reset()

        r = concurrency_client.post(
            "/upload",
            files={"file": ("scan.nii.gz", _real_brain_nii_gz(), "application/gzip")},
        )
        assert r.status_code == 503
        assert r.json()["error"] == "capacity"

        concurrency_client.gate.set()


class TestUploadsSwitch:
    """UPLOADS_ENABLED soft-launch switch: /upload refuses before storing
    anything, /api/config mirrors it, and unset fails closed in production."""

    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        import storage, queue_system
        storage._backend = None
        queue_system._queue = None
        from app import app, limiter
        limiter._storage.reset()
        with TestClient(app, raise_server_exceptions=True) as c:
            yield c
        storage._backend = None
        queue_system._queue = None

    def test_disabled_upload_returns_503_and_stores_nothing(self, client, monkeypatch):
        monkeypatch.setenv("UPLOADS_ENABLED", "false")
        r = client.post("/upload", files={"file": ("scan.nii.gz", b"not-a-scan", "application/gzip")})
        assert r.status_code == 503
        assert r.json()["error"] == "uploads_disabled"
        from storage import get_storage
        assert get_storage().count_active_jobs() == 0

    @pytest.mark.parametrize("value, expected", [("false", False), ("true", True), ("TRUE ", True), ("yes", False)])
    def test_config_mirrors_flag(self, client, monkeypatch, value, expected):
        monkeypatch.setenv("UPLOADS_ENABLED", value)
        assert client.get("/api/config").json() == {"uploads_enabled": expected}

    @pytest.mark.parametrize("backend, expected", [("firebase", False), (None, True)])
    def test_unset_defaults_by_storage_backend(self, monkeypatch, backend, expected):
        from app import _uploads_enabled
        monkeypatch.delenv("UPLOADS_ENABLED", raising=False)
        if backend:
            monkeypatch.setenv("STORAGE_BACKEND", backend)
        else:
            monkeypatch.delenv("STORAGE_BACKEND", raising=False)
        assert _uploads_enabled() is expected


# ─────────────────────────────────────────────────────────────────────────────
# Layer 5: No sign-in — /self is a static page that reads browser-local results
# ─────────────────────────────────────────────────────────────────────────────

class TestNoSignIn:
    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        import storage, queue_system
        storage._backend = None
        queue_system._queue = None
        from app import app
        with TestClient(app, raise_server_exceptions=True) as c:
            yield c
        storage._backend = None
        queue_system._queue = None

    def test_self_page_served(self, client):
        assert client.get("/self").status_code == 200

    @pytest.mark.parametrize("path", ["/login", "/api/me", "/api/firebase-config"])
    def test_auth_endpoints_removed(self, client, path):
        assert client.get(path).status_code == 404

    def test_job_access_ignores_authorization_header(self, client):
        import storage
        storage.get_storage().set_job("job1", {"status": "queued"})
        r = client.get("/status/job1", headers={"Authorization": "Bearer junk"})
        assert r.status_code == 200


# ─────────────────────────────────────────────────────────────────────────────
# Layer 6: HIPAA-readiness safeguards — BAA startup gate, defacing, retention,
# and rate limits on job-status/results access.
# ─────────────────────────────────────────────────────────────────────────────

class TestBAAGate:
    """backend/config.py's check_hipaa_baa_confirmed()."""

    def test_raises_when_firebase_backend_unconfirmed(self, monkeypatch):
        from config import check_hipaa_baa_confirmed
        monkeypatch.setenv("STORAGE_BACKEND", "firebase")
        monkeypatch.delenv("HIPAA_BAA_CONFIRMED", raising=False)
        with pytest.raises(RuntimeError):
            check_hipaa_baa_confirmed()

    def test_raises_when_confirmation_flag_not_true(self, monkeypatch):
        from config import check_hipaa_baa_confirmed
        monkeypatch.setenv("STORAGE_BACKEND", "firebase")
        monkeypatch.setenv("HIPAA_BAA_CONFIRMED", "false")
        with pytest.raises(RuntimeError):
            check_hipaa_baa_confirmed()

    def test_passes_when_confirmed(self, monkeypatch):
        from config import check_hipaa_baa_confirmed
        monkeypatch.setenv("STORAGE_BACKEND", "firebase")
        monkeypatch.setenv("HIPAA_BAA_CONFIRMED", "true")
        check_hipaa_baa_confirmed()  # must not raise

    def test_local_backend_is_never_gated(self, monkeypatch):
        from config import check_hipaa_baa_confirmed
        monkeypatch.delenv("STORAGE_BACKEND", raising=False)
        monkeypatch.delenv("HIPAA_BAA_CONFIRMED", raising=False)
        check_hipaa_baa_confirmed()  # must not raise


class TestDefacing:
    """worker.process_job() must deface the staged scan before FastSurfer
    sees it, and persist the defaced bytes back over the raw upload."""

    def test_defaces_before_fastsurfer_and_overwrites_storage(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        import storage, utils, deface, worker
        storage._backend = None

        call_order = []

        def _fake_deface(path):
            call_order.append("deface")
            Path(path).write_bytes(b"DEFACED")

        def _fake_fastsurfer(subjects, input_dir, output_dir, freesurfer_license, n_threads=4):
            call_order.append("fastsurfer")
            staged = Path(input_dir) / subjects[0] / "anat" / f"{subjects[0]}_T1w.nii.gz"
            assert staged.read_bytes() == b"DEFACED", "FastSurfer must only ever see defaced bytes"
            for subject_id in subjects:
                _populate_fastsurfer_output(Path(output_dir), subject_id)

        monkeypatch.setattr(deface, "deface_file", _fake_deface)
        monkeypatch.setattr(utils, "run_fastsurfer_docker", _fake_fastsurfer)
        monkeypatch.setattr(worker, "FASTSURFER_OUTPUT_DIR", str(tmp_path / "fastsurfer_out"))

        s = storage.get_storage()
        file_ref = s.store_file("job-deface-test", b"RAW_FACE_BYTES")
        # Deletion-after-comparison is this file's own subject (see
        # TestRetention.test_scan_deleted_after_comparison below) — disabled
        # here so the persisted-overwrite step itself stays observable.
        monkeypatch.setattr(s, "delete_file", lambda ref: None)

        worker.process_job("job-deface-test", file_ref)

        assert call_order == ["deface", "fastsurfer"], "Deface must run strictly before FastSurfer"
        assert s.load_file(file_ref) == b"DEFACED", "Raw upload was not replaced with defaced bytes"


class TestRetention:
    """expires_at fields that back the Firestore TTL policies documented in
    CLAUDE.md — arbitrary bytes are enough here; nothing reads the upload as
    a real scan on this path (FastSurfer/deface are both mocked)."""

    def test_scan_deleted_after_comparison(self, tmp_path, monkeypatch):
        """worker.process_job() must delete the persisted scan the moment
        the benchmark comparison succeeds — only the measured values and
        percentiles (stored as the job's results) should outlive the file."""
        monkeypatch.chdir(tmp_path)
        import storage, utils, deface, worker
        storage._backend = None

        monkeypatch.setattr(deface, "deface_file", lambda path: None)

        def _fake_fastsurfer(subjects, input_dir, output_dir, freesurfer_license, n_threads=4):
            for subject_id in subjects:
                _populate_fastsurfer_output(Path(output_dir), subject_id)

        monkeypatch.setattr(utils, "run_fastsurfer_docker", _fake_fastsurfer)
        monkeypatch.setattr(worker, "FASTSURFER_OUTPUT_DIR", str(tmp_path / "fastsurfer_out"))

        s = storage.get_storage()
        file_ref = s.store_file("job-retention-test", b"RAW_SCAN_BYTES")

        worker.process_job("job-retention-test", file_ref)

        with pytest.raises(FileNotFoundError):
            s.load_file(file_ref)

    def test_job_doc_expires_90_days_out(self, pipeline_client):
        import storage
        job_id = pipeline_client.post(
            "/upload",
            files={"file": ("scan.nii.gz", b"not a real scan", "application/gzip")},
        ).json()["job_id"]

        job = storage.get_storage().get_job(job_id)
        assert "expires_at" in job
        delta = job["expires_at"] - datetime.now(timezone.utc)
        assert timedelta(days=89) < delta <= timedelta(days=90)

    def test_results_doc_expires_365_days_out(self):
        """FirebaseStorage.set_results stamps a 365-day expires_at. Checked
        directly against a mocked Firestore client since LocalStorage (used
        everywhere else in this file) has no retention concept at all —
        only the production Firebase backend needs it."""
        from unittest.mock import MagicMock
        import storage as storage_module

        fb = storage_module.FirebaseStorage.__new__(storage_module.FirebaseStorage)
        fb._db = MagicMock()
        doc_ref = fb._db.collection.return_value.document.return_value

        fb.set_results("job-x", {"volume_percentiles": []})

        written = doc_ref.set.call_args[0][0]
        assert "expires_at" in written
        delta = written["expires_at"] - datetime.now(timezone.utc)
        assert timedelta(days=364) < delta <= timedelta(days=365)


class TestAccessRateLimits:
    """/status and /results are rate-limited like /upload, so a job id
    (guessed or otherwise) can't be polled without bound."""

    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        import storage, queue_system
        storage._backend = None
        queue_system._queue = None
        from app import app
        with TestClient(app, raise_server_exceptions=True) as c:
            yield c
        storage._backend = None
        queue_system._queue = None

    def test_status_endpoint_rate_limited(self, client):
        codes = [client.get("/status/00000000-0000-0000-0000-000000000000").status_code for _ in range(35)]
        assert 429 in codes, f"Never hit the /status rate limit; codes: {set(codes)}"

    def test_results_endpoint_rate_limited(self, client):
        codes = [client.get("/results/00000000-0000-0000-0000-000000000000").status_code for _ in range(25)]
        assert 429 in codes, f"Never hit the /results rate limit; codes: {set(codes)}"
