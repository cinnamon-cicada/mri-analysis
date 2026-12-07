"""Safe, local-first services exposed by the NeuroPipeline MCP server.

The MCP layer intentionally works with dataset and subject identifiers rather
than caller-supplied filesystem paths. This keeps an agent inside configured
data roots and prevents general-purpose filesystem or process access.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


REPO_ROOT = Path(__file__).resolve().parent.parent
DISCLAIMER = (
    "These results are a statistical comparison only and do not constitute a "
    "medical diagnosis or clinical assessment. Consult a licensed healthcare "
    "professional for any health concerns."
)
FOOTER = (
    "Brain structure varies widely among healthy individuals. A measurement "
    "outside a typical range does not indicate disease. Only a qualified "
    "clinician reviewing the full history, symptoms, and imaging in context "
    "can make a medical determination."
)
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class NeuroPipelineService:
    """Domain service used by both MCP handlers and unit tests."""

    def __init__(
        self,
        input_root: Path | None = None,
        processed_root: Path | None = None,
        state_root: Path | None = None,
        runner: Callable[..., Any] | None = None,
    ) -> None:
        self.input_root = Path(
            input_root or os.environ.get("NEURO_MCP_INPUT_ROOT", REPO_ROOT / "lab_data")
        ).resolve()
        self.processed_root = Path(
            processed_root
            or os.environ.get("NEURO_MCP_PROCESSED_ROOT", REPO_ROOT / "processed_data")
        ).resolve()
        self.state_root = Path(
            state_root or os.environ.get("NEURO_MCP_STATE_ROOT", REPO_ROOT / ".mcp")
        ).resolve()
        self.jobs_root = self.state_root / "jobs"
        self.audit_path = self.state_root / "audit.jsonl"
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self._runner = runner
        self._lock = threading.RLock()
        self._threads: set[threading.Thread] = set()
        self.max_active_jobs = int(os.environ.get("NEURO_MCP_MAX_ACTIVE_JOBS", "1"))
        if not 1 <= self.max_active_jobs <= 2:
            raise ValueError("NEURO_MCP_MAX_ACTIVE_JOBS must be 1 or 2.")

    @staticmethod
    def _identifier(value: str, label: str) -> str:
        if not _IDENTIFIER.fullmatch(value) or value in {".", ".."}:
            raise ValueError(
                f"Invalid {label}. Use 1-128 letters, numbers, dots, underscores, or hyphens."
            )
        return value

    def _subject_input(self, subject_id: str) -> Path:
        return self.input_root / self._identifier(subject_id, "subject_id")

    def _processed_dataset(self, dataset: str) -> Path:
        return self.processed_root / self._identifier(dataset, "dataset")

    def _processed_subject(self, dataset: str, subject_id: str) -> Path:
        return self._processed_dataset(dataset) / self._identifier(subject_id, "subject_id")

    def validate_dataset(self) -> dict:
        """Validate subject layout and NIfTI headers without reading voxel arrays."""
        import nibabel as nib

        if not self.input_root.is_dir():
            return {
                "valid": False,
                "subject_count": 0,
                "subjects": [],
                "issues": ["The configured input root does not exist."],
            }

        subjects = []
        issues = []
        for subject_dir in sorted(path for path in self.input_root.iterdir() if path.is_dir()):
            subject_id = subject_dir.name
            if not _IDENTIFIER.fullmatch(subject_id):
                issues.append(f"Ignored an input directory with an unsupported identifier: {subject_id!r}.")
                continue
            anat_dir = subject_dir / "anat"
            candidates = sorted(anat_dir.glob(f"{subject_id}_T1w.nii*")) if anat_dir.is_dir() else []
            record: dict[str, Any] = {
                "subject_id": subject_id,
                "has_anat_directory": anat_dir.is_dir(),
                "t1w_count": len(candidates),
                "valid": len(candidates) == 1,
            }
            if len(candidates) == 1:
                try:
                    image = nib.load(str(candidates[0]))
                    record["shape"] = list(image.shape)
                    record["voxel_size_mm"] = [round(float(v), 4) for v in image.header.get_zooms()[:3]]
                    record["orientation"] = "".join(nib.aff2axcodes(image.affine))
                except Exception as exc:
                    record["valid"] = False
                    record["header_error"] = type(exc).__name__
            subjects.append(record)

        return {
            "valid": bool(subjects) and all(item["valid"] for item in subjects) and not issues,
            "subject_count": len(subjects),
            "subjects": subjects,
            "issues": issues,
            "privacy": "Only file layout and image headers were inspected; voxel arrays were not returned.",
        }

    def list_processed_subjects(self, dataset: str = "outlier_lab") -> dict:
        dataset_root = self._processed_dataset(dataset)
        subjects = []
        if dataset_root.is_dir():
            for path in sorted(item for item in dataset_root.iterdir() if item.is_dir()):
                if _IDENTIFIER.fullmatch(path.name):
                    stats = path / "stats"
                    subjects.append(
                        {
                            "subject_id": path.name,
                            "has_aseg_stats": (stats / "aseg.stats").is_file(),
                            "has_left_cortical_stats": any(stats.glob("lh.aparc*.stats")),
                            "has_right_cortical_stats": any(stats.glob("rh.aparc*.stats")),
                        }
                    )
        return {"dataset": dataset, "subject_count": len(subjects), "subjects": subjects}

    def inspect_subject(self, subject_id: str, dataset: str = "outlier_lab") -> dict:
        from preprocess import extract_all_measurements
        from utils import human_readable_cols

        subject_dir = self._processed_subject(dataset, subject_id)
        if not subject_dir.is_dir():
            raise ValueError(f"No processed output exists for subject {subject_id!r} in {dataset!r}.")
        raw = extract_all_measurements(subject_id, subject_dir)
        measurements = [
            {
                "key": key,
                "label": human_readable_cols.get(key, key),
                "kind": "volume_mm3" if key.endswith("_Vol") else "thickness_mm",
                "value": float(value),
            }
            for key, value in raw.items()
            if key != "Subject"
        ]
        measurements.sort(key=lambda item: item["label"])
        return {
            "dataset": dataset,
            "subject_id": subject_id,
            "measurement_count": len(measurements),
            "measurements": measurements,
            "disclaimer": DISCLAIMER,
        }

    def compare_subject(
        self,
        subject_id: str,
        dataset: str = "outlier_lab",
        age: float | None = None,
        sex: str | None = None,
    ) -> dict:
        from analysis import compare_to_benchmark

        if (age is None) != (sex is None):
            raise ValueError("Provide age and sex together, or omit both.")
        if age is not None and not 3 <= age <= 90:
            raise ValueError("age must be between 3 and 90 for the available normative models.")
        if sex is not None:
            sex = sex.lower()
            if sex not in {"female", "male"}:
                raise ValueError("sex must be 'female' or 'male' for the available models.")

        subject_dir = self._processed_subject(dataset, subject_id)
        if not subject_dir.is_dir():
            raise ValueError(f"No processed output exists for subject {subject_id!r} in {dataset!r}.")
        comparison = compare_to_benchmark(str(subject_dir), age=age, sex=sex)
        self._audit("compare_subject", subject_id, {"dataset": dataset, "normative": age is not None})
        return {
            "dataset": dataset,
            "subject_id": subject_id,
            "reference": {
                "name": "HCP-YA",
                "sample_size": 889,
                "age_range": "22-36",
                "limitations": [
                    "The fallback HCP-YA comparison is not adjusted for age, sex, or head size.",
                    "FastSurfer-to-FreeSurfer pipeline differences have not been calibrated.",
                ],
            },
            **comparison,
            "disclaimer": DISCLAIMER,
            "footer": FOOTER,
        }

    @staticmethod
    def population_reference() -> dict:
        return {
            "name": "HCP-YA",
            "sample_size": 889,
            "age_range": "22-36",
            "use": "Statistical comparison of FastSurfer-derived measurements.",
            "limitations": [
                "Single population mean and standard deviation.",
                "Not adjusted for age, sex, or intracranial volume.",
                "Intended for research and informational use, not diagnosis.",
            ],
            "disclaimer": DISCLAIMER,
        }

    @staticmethod
    def population_distribution(segment: str, bins: int = 20) -> dict:
        from analysis import get_population_distribution

        if not 5 <= bins <= 100:
            raise ValueError("bins must be between 5 and 100.")
        return {**get_population_distribution(segment, bins=bins), "disclaimer": DISCLAIMER}

    def submit_fastsurfer_job(
        self,
        subject_id: str,
        output_dataset: str = "mcp_runs",
        threads: int = 8,
        confirmation: str = "",
    ) -> dict:
        """Start one bounded FastSurfer run in a background thread."""
        if confirmation != "RUN_FASTSURFER":
            raise ValueError(
                "FastSurfer is resource-intensive. Set confirmation to RUN_FASTSURFER after user approval."
            )
        if not 1 <= threads <= 32:
            raise ValueError("threads must be between 1 and 32.")
        subject_dir = self._subject_input(subject_id)
        t1_file = subject_dir / "anat" / f"{subject_id}_T1w.nii.gz"
        if not t1_file.is_file():
            raise ValueError(f"No prepared T1w input exists for subject {subject_id!r}.")
        output_root = self._processed_dataset(output_dataset)
        if (output_root / subject_id).exists():
            raise ValueError("Processed output already exists; the MCP server will not overwrite it.")
        license_path = Path(os.environ.get("FREESURFER_LICENSE", REPO_ROOT / "license.txt")).resolve()
        if not license_path.is_file():
            raise ValueError("A FreeSurfer license is required before launching this job.")

        job_id = str(uuid.uuid4())
        job = {
            "job_id": job_id,
            "subject_id": subject_id,
            "output_dataset": output_dataset,
            "threads": threads,
            "status": "queued",
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
        thread = threading.Thread(
            target=self._run_job,
            args=(job, output_root, license_path),
            name=f"neuro-mcp-{job_id[:8]}",
            daemon=True,
        )
        with self._lock:
            self._threads = {active for active in self._threads if active.is_alive()}
            if len(self._threads) >= self.max_active_jobs:
                raise ValueError(
                    f"The MCP server already has {self.max_active_jobs} active FastSurfer job(s)."
                )
            self._write_job(job)
            self._audit("submit_fastsurfer_job", subject_id, {"job_id": job_id, "threads": threads})
            self._threads.add(thread)
            thread.start()
        return {
            **job,
            "message": (
                "FastSurfer job accepted. Poll get_job_status; processing can "
                "take about an hour or longer."
            ),
        }

    def _run_job(self, job: dict, output_root: Path, license_path: Path) -> None:
        job = {**job, "status": "running", "started_at": utc_now(), "updated_at": utc_now()}
        self._write_job(job)
        try:
            runner = self._runner
            if runner is None:
                from utils import run_fastsurfer

                runner = run_fastsurfer
            runner(
                subjects=[job["subject_id"]],
                input_dir=str(self.input_root),
                output_dir=str(output_root),
                freesurfer_license=str(license_path),
                n_threads=job["threads"],
            )
            if not (output_root / job["subject_id"] / "stats" / "aseg.stats").is_file():
                raise RuntimeError("FastSurfer returned without producing aseg.stats.")
            job.update(status="completed", completed_at=utc_now(), updated_at=utc_now())
        except Exception as exc:
            job.update(
                status="failed",
                failed_at=utc_now(),
                updated_at=utc_now(),
                error={"type": type(exc).__name__, "message": str(exc)[:500]},
            )
        self._write_job(job)
        self._audit(
            "fastsurfer_job_finished",
            job["subject_id"],
            {"job_id": job["job_id"], "status": job["status"]},
        )
        with self._lock:
            self._threads.discard(threading.current_thread())

    def get_job(self, job_id: str) -> dict:
        try:
            normalized = str(uuid.UUID(job_id))
        except ValueError as exc:
            raise ValueError("job_id must be a UUID.") from exc
        path = self.jobs_root / f"{normalized}.json"
        if not path.is_file():
            raise ValueError("Unknown job_id.")
        job = json.loads(path.read_text())
        if job.get("status") in {"queued", "running"}:
            with self._lock:
                is_live = any(normalized[:8] in thread.name and thread.is_alive() for thread in self._threads)
            if not is_live:
                job.update(
                    status="interrupted",
                    updated_at=utc_now(),
                    error={
                        "type": "ServerRestart",
                        "message": "The local MCP process ended before this job reached a terminal state.",
                    },
                )
                self._write_job(job)
        return job

    def _write_job(self, job: dict) -> None:
        path = self.jobs_root / f"{job['job_id']}.json"
        temporary = path.with_suffix(".tmp")
        with self._lock:
            temporary.write_text(json.dumps(job, indent=2, sort_keys=True))
            temporary.replace(path)

    def _audit(self, action: str, subject_id: str, details: dict) -> None:
        event = {
            "timestamp": utc_now(),
            "action": action,
            "subject_fingerprint": hashlib.sha256(subject_id.encode()).hexdigest()[:12],
            "details": details,
        }
        self.state_root.mkdir(parents=True, exist_ok=True)
        with self._lock, self.audit_path.open("a") as stream:
            stream.write(json.dumps(event, sort_keys=True) + "\n")
