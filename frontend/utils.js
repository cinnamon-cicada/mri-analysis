/* Shared frontend helpers */

// --- Error message boxes ---
export function showError(el, msg) {
  el.textContent = msg;
  el.classList.remove("hidden");
}

export function hideError(el) {
  el.classList.add("hidden");
}

// --- Browser-local results ---
// The latest completed analysis is kept in this browser only (no accounts),
// so /self can show it without a server round-trip. Storage can be missing or
// throw (private mode, blocked site data), so both helpers fail soft.
const RESULTS_KEY = "mri.latestResults";

export function saveLatestResults(jobId, results, reference) {
  try {
    localStorage.setItem(RESULTS_KEY, JSON.stringify({
      job_id: jobId,
      saved_at: new Date().toISOString(),
      reference: reference || null,
      volume_percentiles: results.volume_percentiles || [],
      thickness_percentiles: results.thickness_percentiles || [],
    }));
  } catch (_) {}
}

export function loadLatestResults() {
  try {
    return JSON.parse(localStorage.getItem(RESULTS_KEY));
  } catch (_) {
    return null;
  }
}

export function clearLatestResults() {
  try {
    localStorage.removeItem(RESULTS_KEY);
  } catch (_) {}
}

// --- Percentile bar chart ---
// rows: iterable of [label, value] where value is a 0..1 fraction (or null).
// formatValue(pct) renders the trailing label for a 0..100 percentile.
export function renderBarChart(container, rows, formatValue) {
  container.innerHTML = "";
  for (const [label, value] of rows) {
    const pct = value == null ? null : Math.round(value * 100);
    const tier =
      pct == null ? "low" : pct >= 66 ? "high" : pct >= 33 ? "mid" : "low";
    const display = pct == null ? "—" : formatValue(pct);
    const row = document.createElement("div");
    row.className = "bar-row";
    row.innerHTML = `
      <span class="bar-label" title="${label}">${label}</span>
      <div class="bar-track"><div class="bar-fill ${tier}" style="width:${pct ?? 0}%"></div></div>
      <span class="bar-value">${display}</span>`;
    container.appendChild(row);
  }
}
