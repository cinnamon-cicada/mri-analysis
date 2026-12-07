"""Tests for the safe service boundary behind the NeuroPipeline MCP server."""

import json
import sys
import time
from pathlib import Path

import nibabel as nib
import numpy as np
import pytest


BACKEND = Path(__file__).parent.parent / "backend"
sys.path.insert(0, str(BACKEND))

from mcp_service import DISCLAIMER, NeuroPipelineService  # noqa: E402


def _input_subject(root: Path, subject_id: str = "sub-001") -> Path:
    anat = root / subject_id / "anat"
    anat.mkdir(parents=True)
    image = nib.Nifti1Image(np.zeros((4, 5, 6), dtype=np.uint8), np.eye(4))
    path = anat / f"{subject_id}_T1w.nii.gz"
    nib.save(image, path)
    return path


def _aseg_stats() -> str:
    return "\n".join(
        [
            "# Measure EstimatedTotalIntraCranialVol, eTIV, Estimated Total Intracranial Volume, 1500000.0, mm^3",
            "  1  1  3800  3800.0  Left-Caudate  0  0.0  0.0  0.0  0.0",
        ]
    ) + "\n"


def test_validate_dataset_reads_headers_not_voxels(tmp_path):
    input_root = tmp_path / "input"
    _input_subject(input_root)
    service = NeuroPipelineService(
        input_root=input_root,
        processed_root=tmp_path / "processed",
        state_root=tmp_path / "state",
    )

    result = service.validate_dataset()

    assert result["valid"] is True
    assert result["subjects"][0]["shape"] == [4, 5, 6]
    assert result["subjects"][0]["orientation"] == "RAS"
    assert "voxel arrays were not returned" in result["privacy"]


@pytest.mark.parametrize("value", ["../secret", "/tmp/secret", "two/levels", ".."])
def test_dataset_identifier_rejects_path_traversal(tmp_path, value):
    service = NeuroPipelineService(
        input_root=tmp_path / "input",
        processed_root=tmp_path / "processed",
        state_root=tmp_path / "state",
    )

    with pytest.raises(ValueError, match="Invalid dataset"):
        service.list_processed_subjects(value)


def test_inspect_subject_returns_structured_measurements_and_disclaimer(tmp_path):
    subject_dir = tmp_path / "processed" / "cohort" / "sub-001"
    stats_dir = subject_dir / "stats"
    stats_dir.mkdir(parents=True)
    (stats_dir / "aseg.stats").write_text(_aseg_stats())
    service = NeuroPipelineService(
        input_root=tmp_path / "input",
        processed_root=tmp_path / "processed",
        state_root=tmp_path / "state",
    )

    result = service.inspect_subject("sub-001", "cohort")

    assert result["measurement_count"] == 2
    assert {item["key"] for item in result["measurements"]} == {
        "FS_IntraCranial_Vol",
        "FS_L_Caudate_Vol",
    }
    assert result["disclaimer"] == DISCLAIMER


def test_submit_job_requires_explicit_confirmation(tmp_path):
    input_root = tmp_path / "input"
    _input_subject(input_root)
    service = NeuroPipelineService(
        input_root=input_root,
        processed_root=tmp_path / "processed",
        state_root=tmp_path / "state",
    )

    with pytest.raises(ValueError, match="RUN_FASTSURFER"):
        service.submit_fastsurfer_job("sub-001")


def test_stale_job_is_marked_interrupted_after_restart(tmp_path):
    service = NeuroPipelineService(
        input_root=tmp_path / "input",
        processed_root=tmp_path / "processed",
        state_root=tmp_path / "state",
    )
    job_id = "92f93044-2048-4a1d-85d9-bb4a304577f2"
    service._write_job({"job_id": job_id, "status": "running", "updated_at": "earlier"})

    restarted = NeuroPipelineService(
        input_root=tmp_path / "input",
        processed_root=tmp_path / "processed",
        state_root=tmp_path / "state",
    )

    assert restarted.get_job(job_id)["status"] == "interrupted"


def test_submit_job_runs_bounded_runner_and_persists_status(tmp_path, monkeypatch):
    input_root = tmp_path / "input"
    processed_root = tmp_path / "processed"
    _input_subject(input_root)
    license_path = tmp_path / "license.txt"
    license_path.write_text("test-license")
    monkeypatch.setenv("FREESURFER_LICENSE", str(license_path))

    def fake_runner(*, subjects, output_dir, **kwargs):
        stats = Path(output_dir) / subjects[0] / "stats"
        stats.mkdir(parents=True)
        (stats / "aseg.stats").write_text(_aseg_stats())

    service = NeuroPipelineService(
        input_root=input_root,
        processed_root=processed_root,
        state_root=tmp_path / "state",
        runner=fake_runner,
    )
    accepted = service.submit_fastsurfer_job(
        "sub-001", output_dataset="runs", threads=2, confirmation="RUN_FASTSURFER"
    )

    for _ in range(100):
        status = service.get_job(accepted["job_id"])
        if status["status"] in {"completed", "failed"}:
            break
        time.sleep(0.01)

    assert status["status"] == "completed"
    audit = [json.loads(line) for line in service.audit_path.read_text().splitlines()]
    assert [event["action"] for event in audit] == [
        "submit_fastsurfer_job",
        "fastsurfer_job_finished",
    ]
    assert all("sub-001" not in line for line in service.audit_path.read_text().splitlines())


@pytest.mark.anyio
async def test_mcp_protocol_exposes_tools_resources_and_prompts(tmp_path, monkeypatch):
    from mcp import Client
    import mcp_server

    monkeypatch.setattr(
        mcp_server,
        "service",
        NeuroPipelineService(
            input_root=tmp_path / "input",
            processed_root=tmp_path / "processed",
            state_root=tmp_path / "state",
        ),
    )
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        tools = await client.list_tools()
        resources = await client.list_resources()
        prompts = await client.list_prompts()
        result = await client.call_tool("validate_dataset", {})

    assert "validate_dataset" in {tool.name for tool in tools.tools}
    assert "neuro://reference/hcp-ya" in {str(resource.uri) for resource in resources.resources}
    assert "review_subject_comparison" in {prompt.name for prompt in prompts.prompts}
    assert result.structured_content["valid"] is False
