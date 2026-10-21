import logging
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from analysis import get_population_distribution, list_population_segments
from config import check_hipaa_baa_confirmed
from queue_system import get_queue
from storage import get_storage

import os

check_hipaa_baa_confirmed()

logger = logging.getLogger("mri.app")

# Opt-in: only active once SENTRY_DSN is set (see security/risk-register.md
# Track B.5). No-op locally/in dev where it's typically unset.
if os.environ.get("SENTRY_DSN"):
    import sentry_sdk

    sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], traces_sample_rate=0.0)

limiter = Limiter(key_func=get_remote_address)

# Hard cap on an uploaded scan, matching infra/storage.rules. Enforced by
# reading the body in chunks so an oversized (or unbounded/chunked) upload is
# rejected before it can exhaust the API process's memory.
MAX_UPLOAD_BYTES = 200 * 1024 * 1024

# Matches the "Job metadata... 90 days" row in legal/privacy-policy.md. Written
# as a real Timestamp (not the `created_at` float epoch, which the dispatcher
# already depends on for its queued-job ordering query) so a Firestore TTL
# policy on `jobs.expires_at` can enforce it without touching that query.
JOB_RETENTION_DAYS = 90

# Age range and sex categories the CentileBrain normative models cover (see
# centilebrain.py). Ages outside it are still accepted and stored, but the
# worker then falls back to the unadjusted HCP-YA comparison.
MIN_AGE, MAX_AGE = 0, 120
SEXES = ("female", "male")


def _parse_subject(age: str | None, sex: str | None) -> tuple[dict | None, str | None]:
    """Validate the optional age/sex upload fields.

    Returns (subject, None) - subject is None when neither was given - or
    (None, error message). Both or neither are required: one alone can't
    select a normative model, so storing it would only retain extra data.
    """
    age = (age or "").strip()
    sex = (sex or "").strip().lower()
    if not age and not sex:
        return None, None
    if not age or not sex:
        return None, "Provide both age and sex, or neither."
    try:
        age_value = float(age)
    except ValueError:
        return None, "Age must be a number of years."
    if not MIN_AGE < age_value <= MAX_AGE:
        return None, f"Age must be between {MIN_AGE} and {MAX_AGE} years."
    if sex not in SEXES:
        return None, "Sex must be 'female' or 'male'."
    return {"age": age_value, "sex": sex}, None


def _uploads_enabled() -> bool:
    """Soft-launch switch for POST /upload (UPLOADS_ENABLED=true|false).

    Fails closed: unset defaults to off under STORAGE_BACKEND=firebase (real
    scans, real storage) and on for local dev; any value other than "true"
    counts as off. Read per request so flipping the Cloud Run env var takes
    effect on the next revision without a code change.
    """
    default = "false" if os.environ.get("STORAGE_BACKEND") == "firebase" else "true"
    return os.environ.get("UPLOADS_ENABLED", default).strip().lower() == "true"


FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")


async def _read_capped(file: UploadFile, limit: int) -> bytes | None:
    """Read the whole upload, or return None once it exceeds `limit` bytes.

    Bounds peak memory at ~limit regardless of Content-Length (which may be
    absent or spoofed on a chunked request), so it's a real DoS guard rather
    than a post-hoc size check on an already-buffered body.
    """
    chunks = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield


def _log_rate_limit_exceeded(request: Request, exc: RateLimitExceeded):
    logger.warning(
        "rate_limit_exceeded",
        extra={"event": "rate_limit_exceeded", "path": request.url.path, "client_ip": get_remote_address(request)},
    )
    return _rate_limit_exceeded_handler(request, exc)


app = FastAPI(lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _log_rate_limit_exceeded)

# Serve frontend in local dev; in production Vercel serves it (see vercel.json).
if os.path.isdir(FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

    # The pages are plain HTML (no template syntax), so serve them as files.
    @app.get("/")
    async def home():
        return FileResponse(os.path.join(FRONTEND_DIR, "home.html"))

    @app.get("/data")
    async def data_page():
        return FileResponse(os.path.join(FRONTEND_DIR, "data.html"))

    @app.get("/self")
    async def self_page():
        return FileResponse(os.path.join(FRONTEND_DIR, "self.html"))


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/api/config")
async def client_config():
    """Client-visible feature flags. The frontend hides the upload UI when
    uploads_enabled is false; /upload enforces the same flag server-side, so
    this is a UX hint, not a security boundary."""
    return {"uploads_enabled": _uploads_enabled()}


@app.get("/api/population/segments")
async def population_segments():
    return list_population_segments()


@app.get("/api/population/distribution/{segment}")
async def population_distribution(segment: str, bins: int = 20):
    # Clamp bins from the query string: an unbounded value makes np.histogram
    # allocate an enormous array (memory/CPU DoS), and <1 raises ValueError.
    bins = max(1, min(bins, 200))
    try:
        return get_population_distribution(segment, bins=bins)
    except KeyError:
        return JSONResponse({"error": "unknown segment"}, status_code=404)


@app.post("/upload")
@limiter.limit("5/minute")
async def upload(
    request: Request,
    file: UploadFile = File(...),
    age: str | None = Form(None),
    sex: str | None = Form(None),
):
    # Checked before anything is read or stored: a disabled upload must never
    # leave a (not-yet-defaced) scan in storage.
    if not _uploads_enabled():
        return JSONResponse(
            {"error": "uploads_disabled", "message": "Uploads are temporarily unavailable. Please check back soon."},
            status_code=503,
        )

    subject, subject_error = _parse_subject(age, sex)
    if subject_error:
        return JSONResponse({"error": "invalid_subject", "message": subject_error}, status_code=400)

    storage = get_storage()
    if storage.count_active_jobs() >= 5:
        logger.warning("capacity_rejected", extra={"event": "capacity_rejected", "client_ip": get_remote_address(request)})
        return JSONResponse(
            {"error": "capacity", "message": "Please upload later due to reaching server capacity."},
            status_code=503,
        )

    job_id = str(uuid.uuid4())
    data = await _read_capped(file, MAX_UPLOAD_BYTES)
    if data is None:
        return JSONResponse(
            {"error": "too_large", "message": "File exceeds the 200 MB limit."},
            status_code=413,
        )

    file_ref = storage.store_file(job_id, data)
    # file_ref/created_at are read back by the Firestore-triggered dispatcher
    # (dispatcher.py), which has no other way to learn which file a queued
    # job refers to or which queued job is oldest.
    expires_at = datetime.now(timezone.utc) + timedelta(days=JOB_RETENTION_DAYS)
    job = {"status": "queued", "file_ref": file_ref, "created_at": time.time(), "expires_at": expires_at}
    if subject:
        # Read back by the worker to pick the age/sex-specific norms.
        job["subject"] = subject
    storage.set_job(job_id, job)

    await get_queue().enqueue(job_id, file_ref)

    return {"job_id": job_id, "status": "queued"}


@app.get("/status/{job_id}")
@limiter.limit("30/minute")
async def get_status(request: Request, job_id: str):
    job = get_storage().get_job(job_id)
    if job is None:
        return JSONResponse({"status": "not_found"}, status_code=404)
    # The polling client only needs progress; don't echo age/sex back.
    job = {k: v for k, v in job.items() if k != "subject"}
    return JSONResponse(jsonable_encoder(job))


@app.get("/results/{job_id}")
@limiter.limit("20/minute")
async def get_results(request: Request, job_id: str):
    storage = get_storage()
    job = storage.get_job(job_id)
    if job is None:
        return JSONResponse({"error": "job not found"}, status_code=404)
    if job.get("status") != "completed":
        return JSONResponse({"error": "results not ready", "status": job.get("status")}, status_code=202)
    results = storage.get_results(job_id)
    if results is None:
        return JSONResponse({"error": "results missing"}, status_code=500)
    return JSONResponse(jsonable_encoder(results))
