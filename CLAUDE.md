# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Working Conventions

- You are a critical senior SWE developer at a FAANG company. Question major architecture decisions, especially when it comes to efficiency and resource usage. Do not agree with my choices without a solid reason.
- Run relevant tests or linting when appropriate.
- After each task, create git commit(s), each focused on a single logical change. Do not combine unrelated work.
- Do not add Claude (or any AI assistant) as a contributor: no `Co-Authored-By: Claude`/Anthropic trailers, no "Generated with Claude Code" lines, and no similar attribution in commit messages or PR descriptions.

## Commands

```bash
# Activate virtual environment (required before all Python commands)
source env/bin/activate

# Install dependencies
pip install -r requirements.txt -r requirements-dev.txt

# Run the web app locally (local storage + in-process queue)
./bin/run_app.sh

# Run batch analysis pipeline (with venv active; paths resolve from repo root
# regardless of cwd). On Apple silicon, first select the native FastSurfer pkg:
#   export FASTSURFER_MODE=native FASTSURFER_HOME=/Applications/FastSurfer2.6.0
cd backend && python main.py 2        # Outlier/uniqueness vs HCP-YA
```

## Architecture

This project has two independent modes that share the `backend/` Python modules:

### 1. Web App (FastAPI)

`backend/app.py` exposes the job endpoints `POST /upload`, `GET /status/{job_id}`, `GET /results/{job_id}`, plus `GET /healthz`, `GET /api/config` (client feature flags), and the population endpoints `GET /api/population/segments` and `GET /api/population/distribution/{segment}`. In local dev it also serves the plain-HTML pages in `frontend/` (`/`, `/data`, `/self`, assets under `/static`); in production Vercel serves them (`vercel.json`: `outputDirectory: frontend`, with external rewrites proxying `/api/*`, `/upload`, `/status/*`, `/results/*` to the `mri-api` Cloud Run URL, so the browser stays same-origin and needs no CORS). `.vercelignore` allowlists only `frontend/` and `vercel.json` so a CLI deploy never uploads `license.txt`, the service-account key, or scan data. Both storage and queue are injected via environment variable — the same code runs locally and in production without modification.

**No sign-in**: there are no user accounts. Every job is protected only by its unguessable UUID. The browser keeps the latest completed analysis in `localStorage` (`frontend/utils.js`), and `/self` reads it from there, so the server stores nothing per user.

**Storage abstraction** (`backend/storage.py`):
- `local` (default): in-memory job metadata + local filesystem files. Not safe for multi-worker deployments.
- `firebase`: GCS for raw scan files, Firestore for job metadata. Requires `FIREBASE_STORAGE_BUCKET` and `GOOGLE_APPLICATION_CREDENTIALS`.

**Queue abstraction** (`backend/queue_system.py`):
- `local` (default, unset also falls back here): `LocalQueue` dispatches `worker.process_job()` as an asyncio background task in the same process, capped at 2 concurrent runs via a module-level semaphore.
- `firestore`: `NoopQueue` — enqueue() does nothing. Writing the job doc via `storage.set_job(status="queued")` (which now also stores `file_ref`/`created_at`) IS the trigger; see Dispatcher below.

**Capacity limit**: `POST /upload` checks `storage.count_active_jobs()` (jobs with status `queued` or `processing`) before storing anything, and returns `503 {"error": "capacity", "message": "..."}` at 5 active jobs. Note this shares its threshold (5) with the per-IP rate limit below but is a completely different mechanism — one caps total server load across all clients, the other caps request rate from one IP.

**Worker** (`backend/worker.py`): stages the uploaded file into `{subject_id}/anat/{subject_id}_T1w.nii.gz`, defaces it (`backend/deface.py`, `pydeface`, which needs FSL) and overwrites the stored upload with the defaced copy before anything else touches it, then runs FastSurfer via `utils.run_fastsurfer()` and calls `analysis.compare_to_benchmark()`. Defacing failures are fatal — never fall back to processing the original. In production the worker image (`infra/Dockerfile.worker`, `FROM deepmi/fastsurfer` + FSL) sets `FASTSURFER_MODE=native`, so FastSurfer runs in-container, not via `docker run`. Locally the Docker smoke test fails without FSL installed.

**Worker entrypoint** (`backend/worker_entrypoint.py`): plain script (no HTTP) run as a Cloud Run Job execution. Reads `JOB_ID`/`FILE_REF` from env vars supplied per-execution by the dispatcher, calls `process_job()`, and writes only the terminal `completed`/`failed` status — `processing` is set earlier by the dispatcher's claim transaction, not here.

**Dispatcher** (`backend/dispatcher.py`): a 2nd-gen Cloud Function triggered on writes to the `jobs` Firestore collection (deployed with its own minimal `backend/requirements.txt`, separate from the root one). On every firing it ignores the event payload and re-derives live state: in a Firestore transaction, count `processing` docs, and if under 2, atomically claim the oldest `queued` doc and start a `mri-worker` Cloud Run Job execution via the Admin API. Self-driving — the worker's own status writes re-trigger it, so no polling/scheduler is needed. Needs a composite index on `jobs(status ASC, created_at ASC)` (`infra/firestore.indexes.json`) since its query filters on `status` and orders by a different field.

This replaced an earlier Cloud-Tasks-based design: the worker was briefly a Cloud Run Service invoked over HTTP, but Cloud Run Services have a hard 60-minute request timeout — too tight for a full FastSurfer run (~1 h natively on an M5, unmeasured on Cloud Run's x86 CPUs). Cloud Tasks' concurrency dispatch limit also only gates outstanding HTTP calls, not actual job duration, so it couldn't enforce "2 concurrent" once the worker stopped being an HTTP endpoint.

**Rate limiting** (per IP, via `slowapi`): `/upload` 5/minute, `/status/{job_id}` 30/minute, `/results/{job_id}` 20/minute.

### 2. Batch Analysis Pipeline

`backend/main.py` orchestrates preprocessing and analysis for research datasets. Inputs must be organized as `{input_dir}/{subject_id}/anat/{subject_id}_T1w.nii.gz`. FastSurfer outputs go to `./processed_data/`, results to `./analysis/`.

`backend/preprocess.py` handles HCP-YA-style stats extraction and the outlier analysis. `backend/utils.py` handles generic FastSurfer preparation (RAS reorientation, compression) and the FastSurfer invocation shared with the web worker (`run_fastsurfer()` dispatches to native or Docker per `FASTSURFER_MODE`; default 8 threads, matching the worker Job's 8 vCPUs).

### Benchmark stats

`backend/benchmark/HCP_YA_ALL.csv` holds the HCP-YA general population reference data (N=889, ages 22-36). `analysis.compare_to_benchmark()` and `preprocess.run_outlier_analysis()` load it directly (via a path relative to `backend/`) and compute percentiles from a single population mean/SD, with no age, sex or head-size adjustment.

**Age/sex norms (CentileBrain)**: when an upload supplies optional `age` and `sex` form fields (both or neither, stored on the job doc as `subject`, never echoed by `/status` or copied into results), `compare_to_benchmark()` also scores the subject with `backend/centilebrain.py` and returns it under `normative` (null otherwise, or when age is outside 3-90; the frontend then falls back to the HCP-YA lists). The models are CentileBrain's sex-specific GAMLSS curves (37,407 healthy people, ages 3-90; Ge et al. 2024), exported to `backend/benchmark/centilebrain_gamlss.json` by `tools/centilebrain/export.sh` (R in Docker, pinned to a repo commit; R is not a runtime dependency). Python reproduces gamlss's NO/BCCGo/BCPEo/BCTo CDFs and is tested against R-computed golden z-scores (`tests/fixtures/centilebrain_golden.json`). Limits:
- Not head-size (ICV) adjusted. CentileBrain's ICV-adjusted MFP models were trained on mean-centred data and the training means aren't published, so they can't score a single subject offline.
- Cortical thickness needs the Desikan-Killiany `lh/rh.aparc.stats`, which FastSurfer only writes with `--fsaparc` (not currently passed, and it adds an unmeasured amount of runtime). Without it, only the 14 subcortical volumes are scored.
- The reference is FreeSurfer-derived and the app runs FastSurfer 2.6, so a pipeline offset remains uncalibrated.
- The CentileBrain repo has no license file and describes the models as for research. Get the maintainers' permission before production use.

## Environment Variables

| Variable | Required for | Notes |
|---|---|---|
| `STORAGE_BACKEND` | Production | `firebase` to enable GCS + Firestore |
| `QUEUE_BACKEND` | Production | `firestore` to select the no-op queue (dispatcher-driven); unset/anything else uses `LocalQueue` |
| `FIREBASE_STORAGE_BUCKET` | Firebase backend | e.g. `the-brain-benchmark-project.appspot.com` |
| `GOOGLE_APPLICATION_CREDENTIALS` | Firebase/GCP backends | Path to `backend/service-account-key.json` |
| `GCP_PROJECT` | Dispatcher | `the-brain-benchmark-project` |
| `GCP_WORKER_JOB_LOCATION` | Dispatcher | e.g. `us-central1`; defaults to `us-central1` if unset |
| `GCP_WORKER_JOB_NAME` | Dispatcher | Cloud Run Job name; defaults to `mri-worker` if unset |
| `FREESURFER_LICENSE` | Worker + batch pipeline | Default: `./license.txt` (gitignored); `main.py` resolves it from the repo root |
| `FASTSURFER_OUTPUT_DIR` | Worker | Default: `./processed_data/web_jobs` |
| `FASTSURFER_MODE` | Worker + batch pipeline | `native` runs `run_fastsurfer.sh` directly (Cloud Run Job image, or the macOS pkg); anything else/unset uses `docker run` |
| `FASTSURFER_HOME` | Native mode | Default `/fastsurfer` (container). macOS pkg: `/Applications/FastSurfer2.6.0` — its `macos_setup_fastsurfer.sh` is sourced automatically |
| `UPLOADS_ENABLED` | API | Soft-launch switch. Anything but `true` makes `POST /upload` return 503 `uploads_disabled` before storing anything, and `GET /api/config` tells the frontend to hide the upload UI. Unset defaults to off under `STORAGE_BACKEND=firebase`, on otherwise. Production currently sets `false` |
| `HIPAA_BAA_CONFIRMED` | Firebase backend | Must be `true`; `backend/config.py` refuses to start against `STORAGE_BACKEND=firebase` otherwise. Only set this after the Google Cloud BAA (covering Firestore/Cloud Storage) has actually been executed in the console — the app can't verify that itself. |

## GCP Infrastructure

Project: `the-brain-benchmark-project` (account: `eluo.5230@gmail.com`), billing linked to `010AA9-FCFD52-661122` (My Maps Billing Account). Also registered as a Firebase project (Firestore/Storage rules only — Hosting is no longer used; the frontend is on Vercel).

APIs enabled: Cloud Run, Pub/Sub, Firestore, Cloud Storage, Cloud Build, Artifact Registry, Secret Manager, Firebase, Eventarc, Cloud Functions.

Provisioned resources:
- Artifact Registry Docker repo `mri` (us-central1)
- Firestore native database (us-central1), with a composite index on `jobs(status ASC, created_at ASC)` (`infra/firestore.indexes.json`) for the dispatcher's queued-job query
- Secret `freesurfer-license` (contents of repo-root `license.txt`)
- Service accounts:
  - `mri-api-sa@the-brain-benchmark-project.iam.gserviceaccount.com` — roles: Datastore User, Storage Object Creator (the latter needed because `POST /upload` calls `FirebaseStorage.store_file()` directly from the API process — the original plan omitted this and uploads would 403). No longer has Cloud Tasks Enqueuer or Run Invoker — the API doesn't call the worker over HTTP anymore.
  - `mri-worker-sa@the-brain-benchmark-project.iam.gserviceaccount.com` — roles: Storage Object Admin, Datastore User, Secret Manager Secret Accessor (incl. on `freesurfer-license`)
  - `mri-dispatcher-sa@the-brain-benchmark-project.iam.gserviceaccount.com` — roles: Datastore User (transactional claim), Run Developer (permission to call `jobs.run`)
- Firestore rules/indexes and Storage rules (`infra/firestore.rules`, `infra/firestore.indexes.json`, `infra/storage.rules`) deployed via `firebase deploy --only firestore:rules,firestore:indexes,storage`
- `mri-api` Cloud Run service at `https://mri-api-b6kkha3znq-uc.a.run.app` — must allow unauthenticated invocation (`allUsers` → `roles/run.invoker`), since Vercel's rewrites call it anonymously. `vercel.json` hardcodes this URL.
- `backend/service-account-key.json` — a downloaded key for `mri-api-sa`, gitignored. Verified it authenticates and (post-fix) can write to the Storage bucket.

REMOVED: the `mri-jobs` Cloud Tasks queue (deleted — no longer used, see Queue abstraction above).

**Retention (not yet applied — one-time commands, run manually against the live project)**:
Matches the retention table in `legal/privacy-policy.md`. `app.py`/`storage.py` write the `expires_at` fields these depend on; the two commands below are what actually make deletion happen and haven't been run yet:
```bash
# Raw scans (uploads/*.nii.gz), 30 days — infra/storage-lifecycle.json
gsutil lifecycle set infra/storage-lifecycle.json gs://the-brain-benchmark-project.firebasestorage.app

# jobs/results docs — TTL policy on the expires_at field each doc now carries
# (90 days for jobs, 365 for results, per app.py / storage.py)
gcloud firestore fields ttls update expires_at --collection-group=jobs --database='(default)'
gcloud firestore fields ttls update expires_at --collection-group=results --database='(default)'
```

## FastSurfer / Docker

**Apple silicon**: prefer the native FastSurfer >=2.6 macOS pkg (arm64 FreeSurfer 8.2, segmentation on MPS) via `FASTSURFER_MODE=native`. Measured on an M5 (16 GB), one public T1w (NYU sub-0010001), `--threads 4` (the default is now 8): ~7 min segmentation + ~47 min surfaces = 56 min total. The amd64 Docker image (pinned with `--platform linux/amd64`) still works on arm64 but runs under emulation and is far slower — likely the source of earlier "many hours per subject" estimates. Native timing on Cloud Run's x86 CPUs hasn't been measured.

The Docker image `deepmi/fastsurfer:latest` is pulled at first run. GPU is disabled in `utils.run_fastsurfer_docker()` (flag commented out — re-enable with `--gpus all` if a GPU is available). Processing timeout is 24 hours per subject (`subprocess.run(..., timeout=86400)`), matching the Cloud Run Job's `timeoutSeconds`. That's a generous ceiling, not an expected duration: native runs take ~1 h (see above). It was previously 1 hour, which sits right at a full run's length and would have killed real production runs regardless of the Job's own timeout.

FreeSurfer license (`license.txt`) must be obtained free from https://surfer.nmr.mgh.harvard.edu/registration.html and placed at the repo root or pointed to via `FREESURFER_LICENSE`.

## Legal

`legal/` contains ToS, Privacy Policy, and non-diagnostic language templates. Any user-facing result copy must follow the rules in `legal/non-diagnostic-language-template.md` — in particular, never use clinical terms like "abnormal", "atrophy", or "pathology" in outputs.
