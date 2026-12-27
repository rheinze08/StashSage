"""Build a repeatable HTML visualization for divine-tail audit output.

Example:

    python visualize_divine_tail.py
    python visualize_divine_tail.py --input output/divine_tail_audit.json --output output/divine_tail_audit_viz.html
"""

from __future__ import annotations

import argparse
import html
import json
import os

try:
    from .config import AUDIT_DIR
except ImportError:
    from config import AUDIT_DIR


DEFAULT_INPUT = os.path.join(AUDIT_DIR, "divine_tail_audit.json")
DEFAULT_OUTPUT = os.path.join(AUDIT_DIR, "divine_tail_audit_viz.html")


def _read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_text(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _cap_score(cap):
    if cap == "open":
        return 20000
    if cap is None:
        return 0
    return int(cap)


def _band_total(rows, band):
    return sum(int(row.get("total") or 0) for row in rows if row.get("band") == band)


def _prepare_data(report, top_bases=24):
    bands = [band["label"] for band in report.get("bands", [])]
    results = report.get("results", [])
    categories = []

    for category in report.get("summary", {}).get("categories", []):
        slot = category["slot"]
        rows = [row for row in results if row.get("slot") == slot and not row.get("error")]
        totals = {band: _band_total(rows, band) for band in bands}
        categories.append(
            {
                "slot": slot,
                "cap": category.get("recommended_cap"),
                "active": int(category.get("active_high_tail_bases") or 0),
                "sampled": int(category.get("sampled_bases") or 0),
                "max": int(category.get("max_total") or 0),
                "totals": totals,
            }
        )

    categories.sort(
        key=lambda item: (
            _cap_score(item["cap"]),
            item["totals"].get("5001-10000", 0) + item["totals"].get("10001-+", 0),
            sum(item["totals"].values()),
        ),
        reverse=True,
    )

    bases = []
    for base in report.get("summary", {}).get("bases", []):
        bases.append(
            {
                "slot": base.get("slot"),
                "base": base.get("base_type"),
                "cap": base.get("recommended_cap"),
                "max": int(base.get("max_total") or 0),
                "bands": [
                    {
                        "band": row.get("band"),
                        "total": int(row.get("total") or 0),
                    }
                    for row in base.get("bands", [])
                    if not row.get("error")
                ],
            }
        )
    bases.sort(key=lambda item: item["max"], reverse=True)

    return {
        "generated_at": report.get("generated_at"),
        "league": report.get("league"),
        "mode": report.get("mode"),
        "min_total": int(report.get("min_total_for_recommendation") or 0),
        "bands": bands,
        "categories": categories,
        "top_bases": bases[:top_bases],
    }


def build_html(report, top_bases=24):
    data = _prepare_data(report, top_bases=top_bases)
    title = f"Divine Tail Audit - {data.get('league') or 'POE2'}"
    data_json = json.dumps(data, ensure_ascii=True, separators=(",", ":"))
    escaped_title = html.escape(title)
    return HTML_TEMPLATE.replace("__TITLE__", escaped_title).replace("__DATA_JSON__", data_json)


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>__TITLE__</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: Canvas;
      --fg: CanvasText;
      --muted: color-mix(in srgb, CanvasText 62%, Canvas);
      --card: color-mix(in srgb, Canvas 92%, CanvasText);
      --border: color-mix(in srgb, CanvasText 22%, Canvas);
      --series-1: #4f8cff;
      --series-2: #22a06b;
      --series-3: #d97008;
      --series-4: #b85cff;
      --series-5: #e5484d;
    }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--fg);
      font: 14px/1.45 system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    main {
      max-width: 1120px;
      margin: 0 auto;
      padding: 18px;
    }
    h1 {
      margin: 0 0 2px;
      font-size: 20px;
      font-weight: 600;
    }
    .muted {
      color: var(--muted);
    }
    .top {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 10px;
      margin: 14px 0;
    }
    .card {
      border: 1px solid var(--border);
      border-radius: 8px;
      background: var(--card);
      padding: 10px;
    }
    .stat-value {
      font-size: 24px;
      font-weight: 650;
      margin-top: 2px;
    }
    .controls {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: end;
      margin: 12px 0;
    }
    label {
      display: grid;
      gap: 4px;
      color: var(--muted);
      font-size: 12px;
    }
    select {
      font: inherit;
      color: var(--fg);
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 7px 9px;
      min-width: 170px;
    }
    .chart-wrap {
      position: relative;
      min-height: 380px;
    }
    svg {
      display: block;
      width: 100%;
      height: 380px;
      overflow: visible;
    }
    .axis, .grid {
      stroke: var(--border);
      stroke-width: 1;
    }
    .bar-base {
      fill: color-mix(in srgb, var(--series-1) 38%, transparent);
      background: color-mix(in srgb, var(--series-1) 38%, transparent);
    }
    .bar-mid {
      fill: color-mix(in srgb, var(--series-2) 48%, transparent);
      background: color-mix(in srgb, var(--series-2) 48%, transparent);
    }
    .bar-high {
      fill: color-mix(in srgb, var(--series-4) 58%, transparent);
      background: color-mix(in srgb, var(--series-4) 58%, transparent);
    }
    .bar-open {
      fill: color-mix(in srgb, var(--series-5) 68%, transparent);
      background: color-mix(in srgb, var(--series-5) 68%, transparent);
    }
    .bar-outline {
      stroke: var(--border);
      stroke-width: 1;
      fill: none;
    }
    text {
      fill: var(--fg);
    }
    .label-muted {
      fill: var(--muted);
    }
    .tooltip {
      position: absolute;
      pointer-events: none;
      opacity: 0;
      transform: translate(-50%, -100%);
      max-width: 260px;
      z-index: 5;
    }
    .legend {
      display: flex;
      flex-wrap: wrap;
      gap: 10px 14px;
      margin-top: 8px;
      color: var(--muted);
      font-size: 12px;
    }
    .legend span {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .swatch {
      width: 12px;
      height: 12px;
      border: 1px solid var(--border);
    }
    .base-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
      gap: 8px;
      margin-top: 10px;
    }
    .mini-bars {
      display: grid;
      grid-template-columns: repeat(7, 1fr);
      gap: 2px;
      align-items: end;
      height: 34px;
      margin-top: 6px;
    }
    .mini-bars span {
      display: block;
      min-height: 2px;
      background: color-mix(in srgb, var(--series-1) 48%, transparent);
    }
    .badge {
      display: inline-flex;
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 2px 8px;
      margin-right: 8px;
    }
    @media (max-width: 620px) {
      main {
        padding: 12px;
      }
      .top {
        grid-template-columns: 1fr;
      }
      svg {
        height: 540px;
      }
      .chart-wrap {
        min-height: 540px;
      }
      select {
        min-width: 0;
        width: 100%;
      }
      label {
        flex: 1 1 100%;
      }
    }
  </style>
</head>
<body>
  <main id="app">
    <h1>Divine tail audit</h1>
    <div class="muted" data-meta></div>
    <section class="top" aria-label="Audit summary">
      <div class="card">
        <div class="muted">Strongest tail</div>
        <div class="stat-value" data-strongest-name></div>
        <div class="muted" data-strongest-detail></div>
      </div>
      <div class="card">
        <div class="muted">Open-ended categories</div>
        <div class="stat-value" data-open-count></div>
        <div class="muted" data-open-detail></div>
      </div>
      <div class="card">
        <div class="muted">Recommendation threshold</div>
        <div class="stat-value" data-threshold></div>
        <div class="muted">listings in a band</div>
      </div>
    </section>
    <div class="controls">
      <label>View
        <select data-view>
          <option value="category">Category caps</option>
          <option value="bands">Band totals</option>
        </select>
      </label>
      <label>Category
        <select data-slot></select>
      </label>
    </div>
    <section class="chart-wrap">
      <svg role="img" aria-label="Divine tail audit chart"></svg>
      <div class="tooltip card" data-tooltip></div>
    </section>
    <div class="legend" aria-hidden="true">
      <span><i class="swatch bar-base"></i>501-1000d</span>
      <span><i class="swatch bar-mid"></i>1001-5000d</span>
      <span><i class="swatch bar-high"></i>5001-10000d</span>
      <span><i class="swatch bar-open"></i>10001+d</span>
    </div>
    <section class="card" style="margin-top: 12px;">
      <span class="badge" data-cap></span>
      <span data-detail></span>
      <div class="base-grid" data-base-grid></div>
    </section>
  </main>
  <script>
    const data = __DATA_JSON__;
    const root = document.getElementById("app");
    const svg = root.querySelector("svg");
    const tooltip = root.querySelector("[data-tooltip]");
    const view = root.querySelector("[data-view]");
    const slot = root.querySelector("[data-slot]");
    const order = data.bands;
    const slotLabel = (value) => value.replace(/_/g, " ");
    const capLabel = (cap) => cap === null ? "none" : cap === "open" ? "open" : `${cap}d`;
    const totalFor = (cat) => order.reduce((sum, band) => sum + (cat.totals[band] || 0), 0);
    const highFor = (cat) => (cat.totals["5001-10000"] || 0) + (cat.totals["10001-+"] || 0);
    const classFor = (band) => band === "501-1000" ? "bar-base" : band === "5001-10000" ? "bar-high" : band === "10001-+" ? "bar-open" : "bar-mid";

    root.querySelector("[data-meta]").textContent = `${data.league || "Unknown league"} - ${data.mode || "audit"} - ${data.generated_at || ""}`;
    root.querySelector("[data-threshold]").textContent = data.min_total;
    const strongest = [...data.categories].sort((a, b) => b.active - a.active || highFor(b) - highFor(a))[0];
    root.querySelector("[data-strongest-name]").textContent = strongest ? slotLabel(strongest.slot) : "none";
    root.querySelector("[data-strongest-detail]").textContent = strongest ? `${strongest.active} of ${strongest.sampled} sampled bases stayed active` : "";
    const openCats = data.categories.filter((cat) => cat.cap === "open");
    root.querySelector("[data-open-count]").textContent = openCats.length;
    root.querySelector("[data-open-detail]").textContent = openCats.map((cat) => slotLabel(cat.slot)).join(", ") || "none";

    data.categories.forEach((cat) => {
      const option = document.createElement("option");
      option.value = cat.slot;
      option.textContent = slotLabel(cat.slot);
      slot.appendChild(option);
    });
    slot.value = data.categories.some((cat) => cat.slot === "jewels") ? "jewels" : (data.categories[0] || {}).slot;

    function node(name, attrs) {
      const el = document.createElementNS("http://www.w3.org/2000/svg", name);
      Object.entries(attrs || {}).forEach(([key, value]) => el.setAttribute(key, value));
      return el;
    }
    function clearSvg() {
      while (svg.firstChild) svg.removeChild(svg.firstChild);
    }
    function showTip(html, x, y) {
      tooltip.innerHTML = html;
      tooltip.style.opacity = "1";
      tooltip.style.left = `${Math.max(120, Math.min(x, root.clientWidth - 120))}px`;
      tooltip.style.top = `${Math.max(60, y)}px`;
    }
    function hideTip() {
      tooltip.style.opacity = "0";
    }
    function render() {
      if (view.value === "bands") renderBandTotals();
      else renderCategoryCaps();
      renderDetail();
    }
    function renderCategoryCaps() {
      clearSvg();
      const width = Math.max(320, root.clientWidth);
      const compact = width < 620;
      const height = compact ? 540 : 380;
      const margin = compact ? { top: 16, right: 68, bottom: 32, left: 94 } : { top: 18, right: 90, bottom: 34, left: 120 };
      svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
      const plotW = width - margin.left - margin.right;
      const plotH = height - margin.top - margin.bottom;
      const rowH = plotH / Math.max(1, data.categories.length);
      const maxTotal = Math.max(...data.categories.map(totalFor), 1);
      const x = (value) => margin.left + (Math.log10(value + 1) / Math.log10(maxTotal + 1)) * plotW;
      [10, 100, 1000, 5000, 10000].forEach((tick) => {
        if (tick > maxTotal) return;
        const tx = x(tick);
        svg.appendChild(node("line", { x1: tx, y1: margin.top, x2: tx, y2: margin.top + plotH, class: "grid" }));
        const label = node("text", { x: tx, y: height - 10, "text-anchor": "middle", class: "label-muted" });
        label.textContent = tick >= 1000 ? `${tick / 1000}k` : tick;
        svg.appendChild(label);
      });
      data.categories.forEach((cat, index) => {
        const y = margin.top + index * rowH + rowH * 0.22;
        const h = Math.max(10, rowH * 0.58);
        const label = node("text", { x: margin.left - 8, y: y + h * 0.68, "text-anchor": "end" });
        label.textContent = slotLabel(cat.slot);
        svg.appendChild(label);
        let offset = 0;
        order.forEach((band) => {
          const value = cat.totals[band] || 0;
          if (!value) return;
          const left = margin.left + (x(offset) - x(0));
          const right = margin.left + (x(offset + value) - x(0));
          const rect = node("rect", { x: left, y, width: Math.max(1, right - left), height: h, class: classFor(band), rx: 2 });
          rect.addEventListener("mousemove", (event) => showTip(`<strong>${slotLabel(cat.slot)}</strong><br>${band}: ${value.toLocaleString()} listings<br>cap: ${capLabel(cat.cap)}`, event.offsetX, event.offsetY));
          rect.addEventListener("mouseleave", hideTip);
          svg.appendChild(rect);
          offset += value;
        });
        svg.appendChild(node("rect", { x: margin.left, y, width: Math.max(1, x(totalFor(cat)) - margin.left), height: h, class: "bar-outline", rx: 2 }));
        const cap = node("text", { x: width - margin.right + 8, y: y + h * 0.68, class: "label-muted" });
        cap.textContent = capLabel(cat.cap);
        svg.appendChild(cap);
      });
    }
    function renderBandTotals() {
      clearSvg();
      const cat = data.categories.find((item) => item.slot === slot.value) || data.categories[0];
      const width = Math.max(320, root.clientWidth);
      const height = width < 620 ? 540 : 380;
      const margin = width < 620 ? { top: 22, right: 18, bottom: 96, left: 54 } : { top: 22, right: 18, bottom: 78, left: 64 };
      svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
      const plotW = width - margin.left - margin.right;
      const plotH = height - margin.top - margin.bottom;
      const max = Math.max(...order.map((band) => cat.totals[band] || 0), 1);
      [0.25, 0.5, 0.75, 1].forEach((p) => {
        const y = margin.top + plotH - plotH * p;
        svg.appendChild(node("line", { x1: margin.left, y1: y, x2: margin.left + plotW, y2: y, class: "grid" }));
        const label = node("text", { x: margin.left - 8, y: y + 4, "text-anchor": "end", class: "label-muted" });
        label.textContent = Math.round(max * p).toLocaleString();
        svg.appendChild(label);
      });
      const gap = 8;
      const barW = (plotW - gap * (order.length - 1)) / Math.max(1, order.length);
      order.forEach((band, index) => {
        const value = cat.totals[band] || 0;
        const h = (value / max) * plotH;
        const x = margin.left + index * (barW + gap);
        const y = margin.top + plotH - h;
        const rect = node("rect", { x, y, width: Math.max(1, barW), height: Math.max(1, h), class: classFor(band), rx: 3 });
        rect.addEventListener("mousemove", (event) => showTip(`<strong>${slotLabel(cat.slot)}</strong><br>${band}: ${value.toLocaleString()} listings`, event.offsetX, event.offsetY));
        rect.addEventListener("mouseleave", hideTip);
        svg.appendChild(rect);
        const count = node("text", { x: x + barW / 2, y: Math.max(margin.top + 12, y - 6), "text-anchor": "middle" });
        count.textContent = value.toLocaleString();
        svg.appendChild(count);
        const label = node("text", { x: x + barW / 2, y: height - 48, "text-anchor": "end", transform: `rotate(-35 ${x + barW / 2} ${height - 48})`, class: "label-muted" });
        label.textContent = band.replace("-+", "+");
        svg.appendChild(label);
      });
    }
    function renderDetail() {
      const cat = data.categories.find((item) => item.slot === slot.value) || data.categories[0];
      const baseGrid = root.querySelector("[data-base-grid]");
      root.querySelector("[data-cap]").textContent = `cap: ${capLabel(cat.cap)}`;
      root.querySelector("[data-detail]").textContent = `${cat.active} of ${cat.sampled} sampled bases cleared the threshold; ${highFor(cat).toLocaleString()} listings were above 5000d.`;
      baseGrid.innerHTML = "";
      data.top_bases.filter((base) => base.slot === cat.slot).slice(0, 6).forEach((base) => {
        const item = document.createElement("div");
        item.innerHTML = `<strong>${base.base}</strong><div class="muted">cap ${capLabel(base.cap)} - peak ${base.max.toLocaleString()}</div>`;
        const mini = document.createElement("div");
        mini.className = "mini-bars";
        const max = Math.max(...base.bands.map((band) => band.total), 1);
        base.bands.forEach((band) => {
          const mark = document.createElement("span");
          mark.style.height = `${Math.max(2, (band.total / max) * 34)}px`;
          mark.setAttribute("aria-label", `${band.band}: ${band.total}`);
          mini.appendChild(mark);
        });
        item.appendChild(mini);
        baseGrid.appendChild(item);
      });
      if (!baseGrid.children.length) {
        baseGrid.innerHTML = '<div class="muted">No top-base sample made the leaderboard for this category.</div>';
      }
    }
    view.addEventListener("change", render);
    slot.addEventListener("change", render);
    window.addEventListener("resize", render);
    render();
  </script>
</body>
</html>
"""


def parse_args():
    parser = argparse.ArgumentParser(description="Build a divine-tail audit visualization HTML file.")
    parser.add_argument("--input", default=DEFAULT_INPUT, help="Input divine_tail_audit.json path.")
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help="Output HTML path.")
    parser.add_argument("--top-bases", type=int, default=24, help="Number of top bases to embed.")
    return parser.parse_args()


def main():
    args = parse_args()
    report = _read_json(args.input)
    html_text = build_html(report, top_bases=args.top_bases)
    _write_text(args.output, html_text)
    print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
