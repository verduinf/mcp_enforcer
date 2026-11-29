import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

const GROUPS = [
  { col: 1, title: "\\\\synology", meta: "DS215j · 6 TB" },
  { col: 2, title: "\\\\synology2", meta: "DS218play · 8 TB" },
  { col: 3, title: "\\\\synology3", meta: "DS220j · 8 TB" },
  { col: 4, title: "\\\\synology4", meta: "DS223j · 8 TB" },
  { col: 5, title: "Enforcer", meta: "Local SATA" },
];

const FULL_DASHBOARD_URL = "https://192.168.178.36:8765/storage";
const REFRESH_MS = 300_000;

let latestSnapshot = null;

function fmtSize(bytes) {
  if (!bytes || bytes <= 0) return "0 GiB";
  const gib = bytes / 1024 ** 3;
  if (gib >= 1024) return `${(gib / 1024).toFixed(2)} TiB`;
  return `${gib.toFixed(1)} GiB`;
}

function fmtDelta(deltaBytes) {
  if (deltaBytes === null || deltaBytes === undefined) return "";
  const sign = deltaBytes >= 0 ? "+" : "-";
  const absGib = Math.abs(deltaBytes) / 1024 ** 3;
  return `${sign}${absGib.toFixed(1)}G`;
}

function barColor(pct) {
  if (pct > 90) return "var(--color-text-danger, #ef4444)";
  if (pct >= 80) return "var(--color-text-warning, #f59e0b)";
  return "var(--color-text-success, #22c55e)";
}

function shortLabel(item) {
  if (item.role === "nas") return "NAS";
  if (item.role === "local") return item.id === "enforcer_c" ? "C:" : "D:";
  const m = item.alias.match(/(ex-[A-Z]:)/);
  return m ? m[1] : item.title;
}

function render(snapshot) {
  latestSnapshot = snapshot;
  const metaEl = document.getElementById("meta");
  const cardsEl = document.getElementById("cards");
  if (!snapshot || !Array.isArray(snapshot.items)) {
    metaEl.textContent = "Waiting for storage data…";
    cardsEl.innerHTML = "";
    return;
  }

  const s = snapshot.summary;
  metaEl.textContent =
    `${snapshot.generated_at_iso} · Hotspots (>90%): ${s.hotspots}`;

  cardsEl.innerHTML = GROUPS.map((g) => {
    const rows = snapshot.items
      .filter((i) => i.column === g.col)
      .sort((a, b) => a.row - b.row);

    const barsHtml = rows
      .map((item) => {
        if (item.status !== "online") {
          return `
            <div class="bar-row offline">
              <span class="bar-name" title="${item.path}">${shortLabel(item)}</span>
              <div class="bar-track"><div class="bar-fill" style="width:0%"></div></div>
              <span class="bar-stat off">OFFLINE</span>
            </div>
          `;
        }
        const pct = Math.max(0, Math.min(100, item.percent_used));
        const delta = fmtDelta(item.delta_24h_bytes);
        return `
          <div class="bar-row" title="${item.path} — ${fmtSize(item.used_bytes)} / ${fmtSize(item.total_bytes)}${delta ? " (24h: " + delta + ")" : ""}">
            <span class="bar-name">${shortLabel(item)}</span>
            <div class="bar-track">
              <div class="bar-fill" style="width:${pct.toFixed(1)}%;background:${barColor(pct)}"></div>
            </div>
            <span class="bar-stat">${pct.toFixed(0)}% · ${fmtSize(item.free_bytes)}</span>
          </div>
        `;
      })
      .join("");

    return `
      <section class="card">
        <div class="card-head">
          <span class="card-title">${g.title}</span>
          <span class="card-meta">${g.meta}</span>
        </div>
        <div class="bars">${barsHtml}</div>
      </section>
    `;
  }).join("");
}

const app = new App({ name: "Enforcer Storage", version: "1.0.0" }, {});

app.ontoolinput = () => {
  if (!latestSnapshot) {
    document.getElementById("meta").textContent = "Probing 4 NAS + 8 USB + Enforcer…";
  }
};

app.ontoolresult = (result) => {
  if (result?.structuredContent) {
    render(result.structuredContent);
  }
};

app.onhostcontextchanged = (ctx) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function refreshStorage(force = true) {
  const btn = document.getElementById("refresh-btn");
  btn.disabled = true;
  try {
    const res = await app.callServerTool({
      name: "enforcer_storage_status",
      arguments: { force_refresh: force },
    });
    if (res?.structuredContent) {
      render(res.structuredContent);
    }
  } catch (err) {
    document.getElementById("meta").textContent = `Refresh failed: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
}

document.getElementById("refresh-btn").addEventListener("click", () => refreshStorage(true));

document.getElementById("open-full-btn").addEventListener("click", async () => {
  try {
    await app.openLink({ url: FULL_DASHBOARD_URL });
  } catch {
    // openLinks capability unavailable
  }
});

await app.connect();
const ctx = app.getHostContext();
if (ctx?.theme) applyDocumentTheme(ctx.theme);
if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);

const caps = app.getHostCapabilities();
if (!caps?.openLinks) {
  document.getElementById("open-full-btn").style.display = "none";
}

setInterval(() => refreshStorage(true), REFRESH_MS);
