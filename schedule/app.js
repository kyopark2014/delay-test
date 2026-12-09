(() => {
  const HISTORY_URL = "data/history.json";

  const el = {
    status: document.getElementById("meta-status"),
    ip: document.getElementById("meta-ip"),
    method: document.getElementById("meta-method"),
    updated: document.getElementById("meta-updated"),
    count: document.getElementById("meta-count"),
    local: document.getElementById("stat-local"),
    localSub: document.getElementById("stat-local-sub"),
    region: document.getElementById("stat-region"),
    regionSub: document.getElementById("stat-region-sub"),
    delta: document.getElementById("stat-delta"),
    deltaSub: document.getElementById("stat-delta-sub"),
    body: document.getElementById("runs-body"),
    range: document.getElementById("range"),
    refresh: document.getElementById("refresh"),
  };

  let allRuns = [];
  let latencyChart = null;
  let deltaChart = null;

  function fmtMs(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    return `${Number(v).toFixed(2)} ms`;
  }

  function fmtDelta(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    const n = Number(v);
    const sign = n > 0 ? "+" : "";
    return `${sign}${n.toFixed(2)} ms`;
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toISOString().replace("T", " ").replace(/\.\d+Z$/, "Z");
  }

  function statusBadge(status) {
    const s = status || "unknown";
    return `<span class="badge ${s}">${s}</span>`;
  }

  function filterRuns(runs, hours) {
    if (hours === "all") return runs.slice();
    const h = Number(hours);
    const cutoff = Date.now() - h * 3600 * 1000;
    return runs.filter((r) => {
      const t = Date.parse(r.measured_at || "");
      return Number.isFinite(t) && t >= cutoff;
    });
  }

  function chartDefaults() {
    return {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: {
          labels: { color: "#cbd5e1", boxWidth: 12, usePointStyle: true },
        },
        tooltip: {
          callbacks: {
            label(ctx) {
              const v = ctx.parsed.y;
              if (v === null || v === undefined) return `${ctx.dataset.label}: —`;
              return `${ctx.dataset.label}: ${v.toFixed(3)} ms`;
            },
          },
        },
      },
      scales: {
        x: {
          ticks: { color: "#93a4bc", maxRotation: 0, autoSkipPadding: 18 },
          grid: { color: "rgba(148,163,184,0.08)" },
        },
        y: {
          title: { display: true, text: "ms", color: "#93a4bc" },
          ticks: { color: "#93a4bc" },
          grid: { color: "rgba(148,163,184,0.12)" },
        },
      },
    };
  }

  function labelsFor(runs) {
    return runs.map((r) => {
      const d = new Date(r.measured_at);
      if (Number.isNaN(d.getTime())) return r.measured_at;
      const mm = String(d.getUTCMonth() + 1).padStart(2, "0");
      const dd = String(d.getUTCDate()).padStart(2, "0");
      const hh = String(d.getUTCHours()).padStart(2, "0");
      const mi = String(d.getUTCMinutes()).padStart(2, "0");
      return `${mm}-${dd} ${hh}:${mi}`;
    });
  }

  function renderCharts(runs) {
    const labels = labelsFor(runs);
    const local = runs.map((r) =>
      r.local_avg_ms === null || r.local_avg_ms === undefined
        ? null
        : Number(r.local_avg_ms)
    );
    const region = runs.map((r) =>
      r.region_avg_ms === null || r.region_avg_ms === undefined
        ? null
        : Number(r.region_avg_ms)
    );
    const delta = runs.map((r) =>
      r.delta_ms === null || r.delta_ms === undefined ? null : Number(r.delta_ms)
    );

    const latencyCfg = {
      type: "line",
      data: {
        labels,
        datasets: [
          {
            label: "Chicago LZ",
            data: local,
            borderColor: "#38bdf8",
            backgroundColor: "rgba(56,189,248,0.18)",
            tension: 0.25,
            spanGaps: true,
            pointRadius: runs.length > 80 ? 0 : 2.5,
            borderWidth: 2,
          },
          {
            label: "Virginia Region",
            data: region,
            borderColor: "#f59e0b",
            backgroundColor: "rgba(245,158,11,0.15)",
            tension: 0.25,
            spanGaps: true,
            pointRadius: runs.length > 80 ? 0 : 2.5,
            borderWidth: 2,
          },
        ],
      },
      options: chartDefaults(),
    };

    const deltaCfg = {
      type: "line",
      data: {
        labels,
        datasets: [
          {
            label: "Δ local − region",
            data: delta,
            borderColor: "#34d399",
            backgroundColor: "rgba(52,211,153,0.12)",
            fill: true,
            tension: 0.25,
            spanGaps: true,
            pointRadius: runs.length > 80 ? 0 : 2,
            borderWidth: 2,
          },
        ],
      },
      options: {
        ...chartDefaults(),
        plugins: {
          ...chartDefaults().plugins,
          annotation: undefined,
        },
      },
    };

    // zero reference via scriptable grid is enough; Chart.js annotation optional
    if (latencyChart) latencyChart.destroy();
    if (deltaChart) deltaChart.destroy();
    latencyChart = new Chart(document.getElementById("latencyChart"), latencyCfg);
    deltaChart = new Chart(document.getElementById("deltaChart"), deltaCfg);
  }

  function renderTable(runs) {
    const latestFirst = runs.slice().reverse();
    if (!latestFirst.length) {
      el.body.innerHTML = `<tr><td colspan="8">표시할 측정이 없습니다.</td></tr>`;
      return;
    }
    el.body.innerHTML = latestFirst
      .slice(0, 200)
      .map((r) => {
        const deltaClass =
          typeof r.delta_ms === "number"
            ? r.delta_ms < 0
              ? "neg"
              : "pos"
            : "";
        const detail = r.run_id
          ? `<a href="data/runs/${encodeURIComponent(r.run_id)}.json" target="_blank" rel="noopener">JSON</a>`
          : "—";
        return `<tr>
          <td>${fmtTime(r.measured_at)}</td>
          <td>${statusBadge(r.status)}</td>
          <td>${fmtMs(r.local_avg_ms)}</td>
          <td>${fmtMs(r.region_avg_ms)}</td>
          <td class="${deltaClass}">${fmtDelta(r.delta_ms)}</td>
          <td>${fmtMs(r.local_p95_ms)}</td>
          <td>${fmtMs(r.region_p95_ms)}</td>
          <td>${detail}</td>
        </tr>`;
      })
      .join("");
  }

  function renderSummary(data, filtered) {
    const latest = data.latest || filtered[filtered.length - 1] || null;
    el.ip.textContent = data.remote_ip || (latest && latest.remote_ip) || "—";
    el.method.textContent = data.method || (latest && latest.method) || "—";
    el.updated.textContent = fmtTime(data.updated_at || (latest && latest.measured_at));
    el.count.textContent = String((data.runs || []).length);
    el.status.textContent = latest
      ? latest.status === "ok"
        ? "정상"
        : latest.status || "—"
      : "데이터 없음";

    if (!latest) {
      el.local.textContent = "—";
      el.region.textContent = "—";
      el.delta.textContent = "—";
      return;
    }
    el.local.textContent = fmtMs(latest.local_avg_ms);
    el.localSub.textContent = `p50 ${fmtMs(latest.local_p50_ms)} · p95 ${fmtMs(latest.local_p95_ms)}`;
    el.region.textContent = fmtMs(latest.region_avg_ms);
    el.regionSub.textContent = `p50 ${fmtMs(latest.region_p50_ms)} · p95 ${fmtMs(latest.region_p95_ms)}`;
    el.delta.textContent = fmtDelta(latest.delta_ms);
    if (typeof latest.delta_ms === "number") {
      el.deltaSub.textContent =
        latest.delta_ms < 0
          ? `Chicago가 ${Math.abs(latest.delta_ms).toFixed(2)} ms 더 낮음`
          : latest.delta_ms > 0
            ? `Virginia가 ${Math.abs(latest.delta_ms).toFixed(2)} ms 더 낮음`
            : "동일";
    }
  }

  function applyRange() {
    const filtered = filterRuns(allRuns, el.range.value);
    renderCharts(filtered);
    renderTable(filtered);
  }

  async function load() {
    el.status.textContent = "불러오는 중…";
    try {
      const res = await fetch(`${HISTORY_URL}?t=${Date.now()}`, {
        cache: "no-store",
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      allRuns = Array.isArray(data.runs) ? data.runs.slice() : [];
      allRuns.sort(
        (a, b) => Date.parse(a.measured_at || 0) - Date.parse(b.measured_at || 0)
      );
      const filtered = filterRuns(allRuns, el.range.value);
      renderSummary(data, filtered);
      renderCharts(filtered);
      renderTable(filtered);
    } catch (err) {
      console.error(err);
      el.status.textContent = `로드 실패: ${err.message || err}`;
      el.body.innerHTML = `<tr><td colspan="8">history.json을 불러오지 못했습니다.</td></tr>`;
    }
  }

  el.range.addEventListener("change", applyRange);
  el.refresh.addEventListener("click", load);
  load();
})();
