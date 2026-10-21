import { renderBarChart, loadLatestResults, clearLatestResults } from "./utils.js";

const resultsEl = document.getElementById("results");
const noResults = document.getElementById("noResults");
const savedAt = document.getElementById("savedAt");
const clearBtn = document.getElementById("clearBtn");

function render() {
  const saved = loadLatestResults();
  // Rows are [label, percentile, value] — chart on percentile.
  const entries = saved
    ? [...saved.volume_percentiles, ...saved.thickness_percentiles].map(([label, pct]) => [label, pct])
    : [];
  resultsEl.innerHTML = "";
  if (entries.length === 0) {
    noResults.classList.remove("hidden");
    savedAt.classList.add("hidden");
    clearBtn.classList.add("hidden");
    return;
  }
  savedAt.textContent = `Saved in this browser on ${new Date(saved.saved_at).toLocaleString()}.`
    + (saved.reference ? ` ${saved.reference}` : "");
  // Highest percentile first, mirroring the results screen ordering.
  entries.sort((a, b) => (b[1] ?? 0) - (a[1] ?? 0));
  renderBarChart(resultsEl, entries, (pct) => `${pct}%`);
}

clearBtn.addEventListener("click", () => {
  clearLatestResults();
  render();
});

render();
