#!/usr/bin/env bash
# Regenerate backend/benchmark/centilebrain_gamlss.json (and the test golden
# values) from CentileBrain's published .rds models. Runs R in a throwaway
# container so R is never a runtime dependency of the app.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SHA="${CENTILEBRAIN_SHA:-a532b6ff89ccd5fba3846b77b13a175fb9283c68}"
WORK="$(mktemp -d)"
trap 'docker rm -f centilebrain-export >/dev/null 2>&1 || true; rm -rf "$WORK"' EXIT

for set in subcorticalvolume thickness; do
  for sex in female male; do
    curl -fsSL -o "$WORK/GAMLSSmodels_${set}_${sex}.rds" \
      "https://github.com/CentileBrain/centilebrain/raw/${SHA}/models/GAMLSSmodels_${set}_${sex}.rds"
  done
done

docker run -d --name centilebrain-export rocker/r-ver:4.4.1 sleep infinity >/dev/null
docker exec centilebrain-export mkdir -p /work
docker cp "$WORK/." centilebrain-export:/work/
docker cp "$REPO_ROOT/tools/centilebrain/export_gamlss.R" centilebrain-export:/work/
docker exec centilebrain-export Rscript -e \
  'install.packages(c("gamlss","jsonlite"), repos="https://packagemanager.posit.co/cran/__linux__/jammy/latest", quiet=TRUE)'
docker exec centilebrain-export Rscript /work/export_gamlss.R /work /work/out.json /work/golden.json "$SHA"
docker cp centilebrain-export:/work/out.json "$REPO_ROOT/backend/benchmark/centilebrain_gamlss.json"
docker cp centilebrain-export:/work/golden.json "$REPO_ROOT/tests/fixtures/centilebrain_golden.json"
echo "Exported CentileBrain models at ${SHA}"
