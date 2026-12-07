"""NeuroPipeline MCP server for safe, local-first MRI research workflows."""

from __future__ import annotations

import json
from typing import Any

from mcp.server import MCPServer

from mcp_service import DISCLAIMER, FOOTER, NeuroPipelineService


service = NeuroPipelineService()
mcp = MCPServer(
    "NeuroPipeline",
    version="0.1.0",
    instructions=(
        "Inspect and orchestrate local MRI research pipelines. Never describe "
        "outputs as diagnoses. Ask for explicit user approval before calling "
        "submit_fastsurfer_job, and do not infer health conditions from measurements."
    ),
)


@mcp.tool()
def validate_dataset() -> dict[str, Any]:
    """Validate configured MRI inputs and NIfTI headers without returning voxel data."""
    return service.validate_dataset()


@mcp.tool()
def list_processed_subjects(dataset: str = "outlier_lab") -> dict[str, Any]:
    """List subjects and stats-file availability in one processed dataset."""
    return service.list_processed_subjects(dataset)


@mcp.tool()
def inspect_subject(subject_id: str, dataset: str = "outlier_lab") -> dict[str, Any]:
    """Extract a processed subject's volumetric and cortical measurements."""
    return service.inspect_subject(subject_id, dataset)


@mcp.tool()
def compare_subject_to_reference(
    subject_id: str,
    dataset: str = "outlier_lab",
    age: float | None = None,
    sex: str | None = None,
) -> dict[str, Any]:
    """Compare measurements statistically with research reference data.

    This is informational research output, not a diagnosis. Provide age and sex
    together to request the optional CentileBrain comparison.
    """
    return service.compare_subject(subject_id, dataset, age, sex)


@mcp.tool()
def get_population_distribution(segment: str, bins: int = 20) -> dict[str, Any]:
    """Return a histogram for one HCP-YA reference-population segment."""
    return service.population_distribution(segment, bins)


@mcp.tool()
def submit_fastsurfer_job(
    subject_id: str,
    output_dataset: str = "mcp_runs",
    threads: int = 8,
    confirmation: str = "",
) -> dict[str, Any]:
    """Launch an expensive local FastSurfer job after explicit confirmation.

    The confirmation value must be exactly RUN_FASTSURFER. The server accepts
    only a known subject identifier, never an arbitrary command or path.
    """
    return service.submit_fastsurfer_job(subject_id, output_dataset, threads, confirmation)


@mcp.tool()
def get_job_status(job_id: str) -> dict[str, Any]:
    """Read the durable status of a FastSurfer job submitted by this server."""
    return service.get_job(job_id)


@mcp.resource("neuro://policy/non-diagnostic")
def non_diagnostic_policy() -> str:
    """Required language and boundaries for communicating MRI comparisons."""
    return json.dumps({"disclaimer": DISCLAIMER, "footer": FOOTER}, indent=2)


@mcp.resource("neuro://reference/hcp-ya")
def hcp_ya_reference() -> str:
    """Metadata and limitations for the bundled HCP-YA reference cohort."""
    return json.dumps(service.population_reference(), indent=2)


@mcp.resource("neuro://jobs/{job_id}")
def job_resource(job_id: str) -> str:
    """Durable status document for a NeuroPipeline FastSurfer job."""
    return json.dumps(service.get_job(job_id), indent=2)


@mcp.prompt()
def review_subject_comparison(subject_id: str, dataset: str = "outlier_lab") -> str:
    """Review one subject comparison with careful research language."""
    return f"""Review subject {subject_id!r} in processed dataset {dataset!r}.

First call compare_subject_to_reference. Explain the reference cohort and its
limitations before discussing measurements. Describe percentiles only as
statistical comparisons. Do not infer disease, cognition, behavior, or medical
meaning. Include this disclaimer verbatim:

{DISCLAIMER}
"""


if __name__ == "__main__":
    mcp.run()
