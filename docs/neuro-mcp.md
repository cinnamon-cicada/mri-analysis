# NeuroPipeline MCP

NeuroPipeline is a local-first Model Context Protocol server for inspecting and
orchestrating this repository's MRI research workflow. It exposes structured
tools, resources, and a reporting prompt without exposing arbitrary filesystem
paths, raw voxel arrays, or a shell.

## Capabilities

| Primitive | Name | Purpose |
| --- | --- | --- |
| Tool | `validate_dataset` | Validate subject layout, NIfTI headers, orientation, and voxel size. |
| Tool | `list_processed_subjects` | Discover completed subjects and available stats files. |
| Tool | `inspect_subject` | Extract structured volume and thickness measurements. |
| Tool | `compare_subject_to_reference` | Compare one subject with HCP-YA and, optionally, CentileBrain. |
| Tool | `get_population_distribution` | Retrieve a bounded reference-population histogram. |
| Tool | `submit_fastsurfer_job` | Launch one approved, bounded FastSurfer job. |
| Tool | `get_job_status` | Poll durable local job state. |
| Resource | `neuro://reference/hcp-ya` | Reference cohort metadata and limitations. |
| Resource | `neuro://policy/non-diagnostic` | Mandatory result communication policy. |
| Resource template | `neuro://jobs/{job_id}` | Job status as an MCP resource. |
| Prompt | `review_subject_comparison` | A reusable, non-diagnostic review workflow. |

## Security and privacy boundary

- Tool calls accept identifiers, not filesystem paths or commands.
- Identifiers are resolved beneath `NEURO_MCP_INPUT_ROOT` and
  `NEURO_MCP_PROCESSED_ROOT`; traversal strings are rejected.
- Validation reads image headers but never returns voxel arrays.
- The server defaults to local stdio transport. It does not upload MRI data.
- A FastSurfer launch requires the exact confirmation string
  `RUN_FASTSURFER`, refuses to overwrite existing output, and caps threads.
- Audit entries use a SHA-256 subject fingerprint rather than the subject ID.
- Individual comparisons always include the project's non-diagnostic language.

This boundary reduces accidental exposure but does not itself make a deployment
HIPAA compliant. Do not expose the server over a network without authentication,
transport security, access controls, and a reviewed retention policy.

## Run locally

Install dependencies into the repository environment:

```bash
source env/bin/activate
pip install -r requirements-mcp.txt -r requirements-dev.txt
python backend/mcp_server.py
```

The direct command starts the stdio transport and waits for an MCP host. To
inspect the server interactively:

```bash
source env/bin/activate
mcp dev backend/mcp_server.py
```

Example host configuration:

```json
{
  "mcpServers": {
    "neuro-pipeline": {
      "command": "/absolute/path/to/mri-analysis/env/bin/python",
      "args": ["/absolute/path/to/mri-analysis/backend/mcp_server.py"],
      "env": {
        "NEURO_MCP_INPUT_ROOT": "/absolute/path/to/input",
        "NEURO_MCP_PROCESSED_ROOT": "/absolute/path/to/processed"
      }
    }
  }
}
```

For a real FastSurfer run, configure `FREESURFER_LICENSE`, `FASTSURFER_MODE`,
and (for native mode) `FASTSURFER_HOME` as described in the main README. Job
records and the local audit log are stored under `.mcp/`, which is gitignored.
At most one MCP-launched run is active by default. Operators may set
`NEURO_MCP_MAX_ACTIVE_JOBS=2`, matching the repository's existing local queue
ceiling, but higher values are rejected. Keep the MCP host running while a job
is active; an unfinished job is marked `interrupted` after a server restart.

## Test

```bash
source env/bin/activate
pytest -q tests/test_mcp_service.py
```

The suite tests traversal rejection, header-only validation, structured
measurement extraction, explicit launch confirmation, durable job status,
de-identified auditing, and the MCP protocol surface through an in-memory
official SDK client.
