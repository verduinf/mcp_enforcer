import fs from "node:fs";
import path from "node:path";
import * as esbuild from "esbuild";

const result = await esbuild.build({
  entryPoints: ["pane.js"],
  bundle: true,
  minify: true,
  format: "esm",
  write: false,
});

const jsBundle = result.outputFiles[0].text;

const html = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Enforcer Storage</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 10px 12px;
      background: var(--color-background-primary, #0b1017);
      color: var(--color-text-primary, #e6edf6);
      font-family: var(--font-sans, "Segoe UI", system-ui, sans-serif);
      font-size: 12px;
    }
    .header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 10px;
    }
    .meta {
      font-size: 11px;
      color: var(--color-text-secondary, #8b9bb4);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .actions {
      display: flex;
      gap: 6px;
      flex-shrink: 0;
    }
    button {
      background: var(--color-background-secondary, #182232);
      color: var(--color-text-primary, #e6edf6);
      border: 1px solid var(--color-border-primary, #263449);
      border-radius: 6px;
      padding: 4px 8px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
    }
    button:hover { opacity: 0.9; }
    button:disabled { opacity: 0.5; cursor: wait; }
    .cards {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .card {
      background: var(--color-background-secondary, #131b26);
      border: 1px solid var(--color-border-primary, #243144);
      border-radius: 8px;
      padding: 8px 10px;
    }
    .card-head {
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      margin-bottom: 6px;
    }
    .card-title {
      font-weight: 700;
      font-size: 12px;
    }
    .card-meta {
      font-size: 10px;
      color: var(--color-text-secondary, #8b9bb4);
    }
    .bars {
      display: flex;
      flex-direction: column;
      gap: 5px;
    }
    .bar-row {
      display: grid;
      grid-template-columns: 44px 1fr 94px;
      align-items: center;
      gap: 8px;
    }
    .bar-name {
      font-size: 11px;
      font-weight: 600;
      color: var(--color-text-secondary, #9fb0c9);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .bar-track {
      height: 7px;
      border-radius: 999px;
      background: var(--color-background-tertiary, #1f2a3a);
      overflow: hidden;
    }
    .bar-fill {
      height: 100%;
      border-radius: 999px;
      transition: width 0.25s ease;
    }
    .bar-stat {
      font-size: 11px;
      text-align: right;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }
    .bar-stat.off {
      color: var(--color-text-danger, #ef4444);
      font-weight: 600;
    }
  </style>
</head>
<body>
  <div class="header">
    <div class="meta" id="meta">Connecting…</div>
    <div class="actions">
      <button id="refresh-btn">Refresh</button>
      <button id="open-full-btn" title="Open full 5x3 dashboard">5×3 ↗</button>
    </div>
  </div>
  <main class="cards" id="cards"></main>
  <script type="module">
${jsBundle}
  </script>
</body>
</html>
`;

const outPath = path.resolve("..", "storage_pane_app.html");
fs.writeFileSync(outPath, html, "utf8");
console.log(`Built ${outPath} (${Buffer.byteLength(html, "utf8")} bytes)`);
