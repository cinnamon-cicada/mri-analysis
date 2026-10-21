# Export CentileBrain's pretrained GAMLSS (LMS / BCCGo) normative models to a
# compact JSON lookup table the Python backend can evaluate without R.
#
# Each model is a sex- and region-specific Box-Cox curve of the measure against
# age, fitted by gamlss::lms(), which picks per region between NO (plain
# normal, no Box-Cox) and the BCCGo (normal), BCPEo (power exponential) and
# BCTo (t) families. We sample its
# mu/sigma/nu(/tau) parameter functions on a fixed age grid; backend/centilebrain.py interpolates between grid points.
# Only these fitted parameters are exported — never the per-subject training
# data the .rds files also carry.
#
# Usage (see tools/centilebrain/export.sh, which runs this in Docker):
#   Rscript export_gamlss.R <models_dir> <out_json> <golden_json> <source_sha>
suppressMessages({ library(gamlss); library(jsonlite) })

args <- commandArgs(trailingOnly = TRUE)
models_dir <- args[1]; out_json <- args[2]; golden_json <- args[3]; source_sha <- args[4]

# Region order matches the CentileBrain input templates, which is the order
# of the model lists inside each .rds file.
subcortical <- c("Lthal","Rthal","Lcaud","Rcaud","Lput","Rput","Lpal","Rpal",
                 "Lhippo","Rhippo","Lamyg","Ramyg","Laccumb","Raccumb")
dk <- c("bankssts","caudalanteriorcingulate","caudalmiddlefrontal","cuneus",
        "entorhinal","fusiform","inferiorparietal","inferiortemporal",
        "isthmuscingulate","lateraloccipital","lateralorbitofrontal","lingual",
        "medialorbitofrontal","middletemporal","parahippocampal","paracentral",
        "parsopercularis","parsorbitalis","parstriangularis","pericalcarine",
        "postcentral","posteriorcingulate","precentral","precuneus",
        "rostralanteriorcingulate","rostralmiddlefrontal","superiorfrontal",
        "superiorparietal","superiortemporal","supramarginal","frontalpole",
        "temporalpole","transversetemporal","insula")
thickness <- c(paste0("L_", dk), paste0("R_", dk))
sets <- list(subcorticalvolume = subcortical, thickness = thickness)

age_min <- 3; age_max <- 90; age_step <- 0.5
grid <- seq(age_min, age_max, by = age_step)
sig <- function(x) signif(x, 7)

out <- list(); golden <- list()
set.seed(1)
for (set_name in names(sets)) {
  regions <- sets[[set_name]]
  out[[set_name]] <- list()
  for (sex in c("female", "male")) {
    models <- readRDS(file.path(models_dir, sprintf("GAMLSSmodels_%s_%s.rds", set_name, sex)))
    stopifnot(length(models) == length(regions))
    params <- list()
    for (i in seq_along(regions)) {
      m <- models[[i]]
      family <- m$family[1]
      if (!family %in% c("NO", "BCCGo", "BCPEo", "BCTo")) stop(sprintf("%s %s %s: unsupported family %s", set_name, sex, regions[i], family))
      p <- list(family = family, mu = sig(m$muFun(grid)), sigma = sig(m$sigmaFun(grid)))
      if (family != "NO") p$nu <- sig(m$nuFun(grid))
      if (family %in% c("BCPEo", "BCTo")) p$tau <- sig(m$tauFun(grid))
      params[[regions[i]]] <- p
      # Reference z-scores from gamlss itself, at off-grid ages, so the Python
      # implementation is tested against R rather than against itself.
      if (i %in% c(1, length(regions)) || family != "BCCGo") {
        ages <- round(runif(5, age_min, age_max), 2)
        e <- rnorm(5, 0, 2)
        # NO's sigma is on the measure's own scale; the Box-Cox families' is relative.
        y <- if (family == "NO") m$muFun(ages) + e * m$sigmaFun(ages) else m$muFun(ages) * exp(e * m$sigmaFun(ages))
        golden[[length(golden) + 1]] <- list(set = set_name, sex = sex, region = regions[i],
                                             age = ages, value = sig(y), z = sig(z.scores(m, y = y, x = ages)))
      }
    }
    out[[set_name]][[sex]] <- params
  }
}

doc <- list(
  source = "CentileBrain GAMLSS models (https://github.com/CentileBrain/centilebrain/tree/main/models)",
  source_commit = source_sha,
  reference = "Ge et al., Lancet Digital Health 2024;6(3):e211-e221",
  age = list(min = age_min, max = age_max, step = age_step),
  models = out
)
write_json(doc, out_json, auto_unbox = TRUE, digits = NA)
write_json(golden, golden_json, auto_unbox = TRUE, digits = NA)
cat("wrote", out_json, "and", golden_json, "\n")
