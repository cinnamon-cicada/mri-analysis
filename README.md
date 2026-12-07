# MRI_Scan

## Description

An analysis on my brain, and potential app. Check it out!

The repository also includes **NeuroPipeline MCP**, a local-first Model Context
Protocol server that lets compatible AI clients validate MRI datasets, inspect
FastSurfer measurements, run statistical comparisons, and orchestrate explicitly
approved processing jobs. See [the MCP guide](docs/neuro-mcp.md).

## Table of Contents

- [Dataset](#dataset)
- [Pipeline](#pipeline)
- [Installation](#installation)
- [Usage](#usage)
- [Built With](#built-with)
- [License](#license)
- [Acknowledgments](#acknowledgments)
- [Roadmap](#roadmap)

## Dataset

### Input Data (`lab_data/`)

Raw subject data is organized under `lab_data/` in BIDS-compatible format:

```
lab_data/
└── Karas_262199
    ├── anat
    │   ├── Karas_262199_T1w.json
    │   ├── Karas_262199_T1w.nii
    │   └── Karas_262199_T1w.nii.gz
    └── func
        ├── Karas_262199_task-rest_run-01_bold.json
        ├── Karas_262199_task-rest_run-01_bold.nii
        ├── Karas_262199_task-rest_run-02_bold.json
        ├── Karas_262199_task-rest_run-02_bold.nii
        ├── Karas_262199_task-rest_run-03_bold.json
        └── Karas_262199_task-rest_run-03_bold.nii
```

### Output Data (`processed_data/`)

FastSurfer outputs are written to `processed_data/outlier_lab/` per subject:

```
processed_data/outlier_lab/
└── Karas_262199
    ├── label/          # Cortical parcellation labels and annotation files
    ├── mri/            # Volumetric outputs (T1.mgz, brain.mgz, aseg.mgz, etc.)
    ├── scripts/        # Processing logs and configuration (build.log, recon-all.log)
    ├── stats/          # Region statistics (aseg.stats, aparc.DKTatlas.stats, etc.)
    ├── surf/           # Surface files (lh/rh .pial, .white, .area, etc.)
    ├── touch/          # Stage completion markers
    ├── tmp/
    └── trash/
```

### File Formats

- **`.nii` / `.nii.gz`**: NIfTI format MRI image data
- **`.json`**: BIDS sidecar files with acquisition parameters and metadata
- **`.mgz`**: FreeSurfer compressed volume format
- **`.stats`**: FreeSurfer region-of-interest statistics tables

### Outside Data Sources
- ADHD-200: http://fcon_1000.projects.nitrc.org/indi/adhd200/
- HCP-YA subset: young adult Americans, female

### Pre-Processed Datasets
- The ADHD200/WashU preprocessed dataset was downloaded at this link (9GB): https://www.nitrc.org/frs/downloadlink.php/3270
- For the batch preprocessing/analysis pipeline, run `cd backend && python main.py 2` (see CLAUDE.md).

## Pipeline

1. MRI inputs: `./outside_data/[analysis name]`, `./lab_data/[analysis name]`
  1. Each should be organized by subject, with two subdirectories: `anat`, `func`
2. Process using Fastsurfer: `preprocess.py` -> `./processed_data/[analysis name]`
3. Collect final statistics and report: `analysis.py` -> `analysis/[analysis name].json`

## Installation

### FastSurfer Setup (via Docker)

This project uses FastSurfer for structural MRI analysis. The library is run through Docker to avoid dependency issues.

#### 1. Install Docker
```bash
# Update package list
sudo apt-get update

# Install Docker. Do NOT use `snap`.
sudo apt-get install -y docker.io

# Start and enable Docker service
sudo systemctl start docker
sudo systemctl enable docker

# Add your user to the docker group
sudo usermod -aG docker $USER

# Log out and log back in, or run:
newgrp docker

# Verify Docker installation
docker --version
```

#### 2. Pull FastSurfer Docker Image
```bash
# Pull FastSurfer container
docker pull deepmi/fastsurfer:latest

# Verify the image was downloaded
docker images | grep fastsurfer
```

#### 3. Get FreeSurfer License (Free)

FreeSurfer requires a free license to run:

1. Register at: https://surfer.nmr.mgh.harvard.edu/registration.html
2. You'll receive a `license.txt` file via email
3. Save it to your project directory or `~/.freesurfer/license.txt`
```bash
# Create FreeSurfer config directory (optional)
mkdir -p ~/.freesurfer

# Move your license file there
mv license.txt ~/.freesurfer/
```

#### 4. Install FSL (for defacing, via `pydeface`)

Uploaded scans are defaced (see `backend/deface.py`) before they're stored or processed, using `pydeface`, which shells out to FSL's `flirt` binary. This runs on the host in local dev (the worker isn't containerized locally), so `flirt` needs to be on your `PATH` — the production worker image installs it via NeuroDebian's `fsl-core` package (see `infra/Dockerfile.worker`); a full FSL install works locally too.

FSL has its own non-commercial license, separate from FreeSurfer's:
1. Register at: https://fsl.fmrib.ox.ac.uk/fsldownloads_registration
2. Follow FSL's install instructions for your platform (or use NeuroDebian's `fsl-core` package if you're on Debian/Ubuntu)
3. Verify `flirt` is on your `PATH`: `which flirt`

### Project Setup
```bash
# Clone the repository
git clone https://github.com/cinnamon-cicada/mri-analysis

# Navigate to the project directory
cd MRI_Scan

# Create virtual environment
python3 -m venv env
source env/bin/activate

# Install dependencies
pip install --upgrade pip
pip install -r requirements.txt -r requirements-dev.txt

# Make run script executable
chmod +x ./bin/run_app.sh

```

## Usage

All commands assume the venv is active (`source env/bin/activate`).

### 1. Backend API only (just the logic)

Serves the JSON endpoints (`POST /upload`, `GET /status/{id}`, `GET /results/{id}`) — no UI. Drive it with `curl` or your own client. This is what runs on Cloud Run in production.

```bash
cd backend
uvicorn app:app --port 8000
```

> Note: locally the bundled frontend auto-mounts when `frontend/` is present, so `/` also serves the UI. The pure-API behavior applies in the deployed image, which ships without `frontend/`.

### 2. Full app (local frontend + API)

One command starts the API and serves the web UI at http://localhost:8000, wired to local filesystem storage and the in-process queue.

```bash
./bin/run_app.sh
```

### 3. Online app (Vercel + Cloud Run)

The static frontend in `frontend/` is hosted on Vercel; `vercel.json` rewrites `/api`, `/upload`, `/status` and `/results` to the Cloud Run API. Deploy the backend with `./bin/deploy.sh` and the frontend with `vercel --prod` (or Vercel's Git integration) from the repo root.

### Batch analysis pipeline

Research datasets, no web app:

```bash
cd backend
python main.py 2      # Outlier/uniqueness vs HCP-YA
```

## Built With

- [Python](https://python.org/) - Programming language
- [NumPy](https://numpy.org/) - Numerical computing
- [NiBabel](https://nipy.org/nibabel/) - Neuroimaging file I/O
- [SciPy](https://scipy.org/) - Scientific computing
- [Matplotlib](https://matplotlib.org/) - Plotting library
- [FastSurfer](https://github.com/Deep-MI/FastSurfer) - Structural MRI analysis (via Docker)
- [FastAPI](https://fastapi.tiangolo.com/) - Web app framework
- [Docker](https://www.docker.com/) - Container platform

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Acknowledgments

- Shoutout to ZK, who provided me with my data
- ADHD200 Dataset ()
- OpenNeuro Dataset ()
- FreeSurfer Development Team

## Roadmap

- [ ] Review and customize WashU data preprocessing
