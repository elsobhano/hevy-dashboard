#!/usr/bin/env python3
"""Generate Health & Training Dashboard (index.html) from Hevy API + Apple Health Gist."""

import html
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path


def http_get_json(url: str, headers: dict[str, str], retries: int = 3):
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries:
                raise
            time.sleep(2 * attempt)


def fetch_steps(gist_id: str, token: str) -> list[tuple[str, int]]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "hevy-dashboard-actions",
    }
    by_date: dict[str, int] = {}
    page = 1
    while True:
        batch = http_get_json(
            f"https://api.github.com/gists/{gist_id}/comments?per_page=100&page={page}",
            headers,
        )
        if not batch:
            break
        for c in batch:
            body = (c.get("body") or "").strip()
            if not body:
                continue
            if "," in body:
                date_str, steps_str = [p.strip() for p in body.split(",", 1)]
            else:
                date_str = (c.get("created_at") or "")[:10]
                steps_str = body
            digits = "".join(ch for ch in steps_str.split()[0] if ch.isdigit() or ch == ".")
            if not digits:
                continue
            try:
                steps = int(round(float(digits)))
            except ValueError:
                continue
            if len(date_str) == 10 and date_str[4] == "-" and date_str[7] == "-":
                by_date[date_str] = steps
        if len(batch) < 100:
            break
        page += 1
    return sorted(by_date.items())


def fetch_hevy(api_key: str) -> tuple[list[dict], list[dict]]:
    headers = {"api-key": api_key, "Accept": "application/json", "User-Agent": "hevy-dashboard-actions"}
    routines = []
    page = 1
    while True:
        data = http_get_json(f"https://api.hevyapp.com/v1/routines?page={page}&pageSize=10", headers)
        batch = data.get("routines", [])
        routines.extend(batch)
        if page >= data.get("page_count", 1) or not batch:
            break
        page += 1

    workouts = []
    for page in range(1, 6):
        data = http_get_json(f"https://api.hevyapp.com/v1/workouts?page={page}&pageSize=10", headers)
        batch = data.get("workouts", [])
        workouts.extend(batch)
        if page >= data.get("page_count", 1) or not batch:
            break
    workouts.sort(key=lambda w: w.get("start_time", ""), reverse=True)
    return workouts, routines


def fmt_duration(seconds: int) -> str:
    h, rem = divmod(max(0, int(seconds)), 3600)
    m = rem // 60
    return f"{h}h {m:02d}m" if h else f"{m}m"


def parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def build_sparkline_svg(samples: list[dict], curr: str, unit_lbl: str | None = None) -> str:
    vals = [float(s["price"]) for s in samples if isinstance(s, dict) and s.get("price") is not None]
    if not vals:
        return ""
    suffix = f"/{unit_lbl}" if unit_lbl else ""
    w, h, pad = 260, 46, 6
    lo, hi = min(vals), max(vals)
    span = (hi - lo) if hi > lo else 1.0
    if len(vals) == 1:
        pts = [(pad, h / 2), (w - pad, h / 2)]
    else:
        pts = [
            (
                pad + i * (w - 2 * pad) / (len(vals) - 1),
                (h - pad) - ((v - lo) / span) * (h - 2 * pad) if hi > lo else h / 2,
            )
            for i, v in enumerate(vals)
        ]
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    area = f"{pts[0][0]:.1f},{h - pad} " + poly + f" {pts[-1][0]:.1f},{h - pad}"
    lx, ly = pts[-1]
    return f"""
    <div class="spark-wrap">
      <svg viewBox="0 0 {w} {h}" class="spark-svg" preserveAspectRatio="none">
        <polygon points="{area}" fill="rgba(56,189,248,0.14)" />
        <polyline points="{poly}" fill="none" stroke="#38bdf8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
        <circle cx="{lx:.1f}" cy="{ly:.1f}" r="3.2" fill="#22c55e" />
      </svg>
      <div class="spark-meta">
        <span>Low: {curr}{lo:.2f}{suffix}</span>
        <span>{len(vals)} checks</span>
        <span>High: {curr}{hi:.2f}{suffix}</span>
      </div>
    </div>"""


def build_deals_page(history_path: Path) -> tuple[str, int]:
    now = datetime.now(timezone.utc)
    updated_str = now.strftime("%Y-%m-%d %H:%M UTC")
    history = {}
    if history_path.exists():
        try:
            history = json.loads(history_path.read_text(encoding="utf-8"))
        except Exception:
            history = {}

    active_deals = 0
    best_srv_prices = []
    cards = ""
    for item_id, h in history.items():
        name = html.escape(str(h.get("name", item_id)))
        url = html.escape(str(h.get("url", "#")))
        curr = html.escape(str(h.get("currency", "£")))
        status = h.get("last_status", "pending")
        checked = str(h.get("last_checked", ""))[:16].replace("T", " ")

        img_url = h.get("image_url")
        thumb_html = (
            f'<img class="prod-thumb" src="{html.escape(str(img_url))}" alt="{name}" loading="lazy">'
            if img_url
            else ""
        )
        title_html = f'<div class="prod-title">{thumb_html}<h3><a href="{url}" target="_blank" rel="noopener" style="color:var(--text);text-decoration:none;">{name} ↗</a></h3></div>'

        if status != "ok":
            err = html.escape(str(h.get("last_error") or "Unable to fetch price"))
            cards += f"""
            <div class="card" style="margin-bottom:16px;">
              <div class="card-head">
                {title_html}
                <span class="badge" style="color:#f87171;">⚠️ Check Failed</span>
              </div>
              <div class="muted">{err}</div>
            </div>"""
            continue

        raw_unit_lbl = h.get("unit_label")
        unit_lbl = html.escape(str(raw_unit_lbl or "unit"))
        cur_unit = h.get("current_unit_price")
        target = h.get("target_price")
        avg_val = h.get("rolling_avg")
        low_val = h.get("all_time_low")
        if cur_unit is not None:
            best_srv_prices.append((cur_unit, curr, unit_lbl, h.get("name", item_id)))
        is_deal = (target is not None and cur_unit is not None and cur_unit <= target) or (
            h.get("mode") == "single" and target is not None and h.get("current_price", 999999) <= target
        )
        if is_deal:
            active_deals += 1
        badge_style = "color:#22c55e;border-color:#22c55e;" if is_deal else ""
        target_suffix = f"/{unit_lbl}" if (h.get("mode") == "variants" or raw_unit_lbl) else ""
        badge_text = "🔥 DEAL ALERT!" if is_deal else f"Target: {curr}{target:.2f}{target_suffix}" if target else "Tracking"

        if h.get("mode") == "variants":
            best = h.get("best_variant") or {}
            # Sort best deals (lowest £/serving) at the top so scrolling UP reveals better deals
            sorted_variants = sorted(
                h.get("variants", []),
                key=lambda v: (
                    v.get("price_per_serving") if v.get("price_per_serving") is not None else 999999,
                    v.get("price_per_kg") if v.get("price_per_kg") is not None else 999999,
                    v.get("price", 999999),
                ),
            )
            rows_html = ""
            for v in sorted_variants:
                is_best = v.get("label") == best.get("label") and v.get("price") == best.get("price")
                row_style = ' style="background:rgba(34,197,94,0.12);"' if is_best else ""
                star = "🏆 " if is_best else ""
                pps = f"{curr}{v['price_per_serving']:.2f}" if v.get("price_per_serving") else "—"
                ppk = f"{curr}{v['price_per_kg']:.2f}" if v.get("price_per_kg") else "—"
                flavs = v.get("flavours_at_price") or ([v["flavour"]] if v.get("flavour") else [])
                if len(flavs) > 2:
                    flav_str = f"{flavs[0]}, {flavs[1]} (+{len(flavs) - 2} more)"
                elif flavs:
                    flav_str = ", ".join(flavs)
                else:
                    flav_str = "—"
                sku_str = f" <span class='pill'>#{v['sku']}</span>" if v.get("sku") else ""
                rows_html += (
                    f"<tr{row_style}>"
                    f"<td>{star}{html.escape(str(v.get('label', '')))}</td>"
                    f"<td style='font-size:0.84rem;color:#cbd5e1;'>{html.escape(flav_str)}{sku_str}</td>"
                    f"<td><strong>{curr}{v['price']:.2f}</strong></td>"
                    f"<td style='color:var(--accent);font-weight:600;'>{pps}</td>"
                    f"<td>{ppk}</td>"
                    f"</tr>"
                )
            spark_html = build_sparkline_svg(h.get("samples", []), curr, unit_lbl)
            pct_avg = h.get("pct_vs_avg")
            pct_str = f" ({pct_avg:+.1f}% vs avg)" if isinstance(pct_avg, (int, float)) and pct_avg != 0 else ""
            cards += f"""
            <div class="card" style="margin-bottom:16px;">
              <div class="card-head">
                {title_html}
                <span class="badge" style="{badge_style}">{badge_text}</span>
              </div>
              <div class="muted" style="margin-bottom:8px;">
                Best: <strong style="color:var(--green);">{curr}{cur_unit:.2f}/{unit_lbl}</strong> ({html.escape(str(best.get('flavour', '')))}) ·
                30d Avg: {curr}{avg_val:.2f}/{unit_lbl}{pct_str} ·
                Tracked Low: {curr}{low_val:.2f}/{unit_lbl} ·
                Checked {checked} UTC
              </div>
              {spark_html}
              <div class="table-scroll">
                <table>
                  <thead><tr><th>Pack Size</th><th>Flavour (Cheapest)</th><th>Price</th><th>{curr}/Srv</th><th>{curr}/kg</th></tr></thead>
                  <tbody>{rows_html}</tbody>
                </table>
              </div>
            </div>"""
        else:
            cp = h.get("current_price", 0)
            unit_str = f" ({curr}{cur_unit:.2f}/{unit_lbl})" if cur_unit and raw_unit_lbl else ""
            spark_html = build_sparkline_svg(h.get("samples", []), curr, None)
            pct_avg = h.get("pct_vs_avg")
            pct_str = f" ({pct_avg:+.1f}% vs avg)" if isinstance(pct_avg, (int, float)) and pct_avg != 0 else ""
            cards += f"""
            <div class="card" style="margin-bottom:16px;">
              <div class="card-head">
                {title_html}
                <span class="badge" style="{badge_style}">{badge_text}</span>
              </div>
              <div class="kpi-val" style="color:var(--accent);font-size:1.35rem;margin-bottom:6px;">{curr}{cp:.2f}<span class="muted">{unit_str}</span></div>
              <div class="muted" style="margin-bottom:8px;">30d Avg: {curr}{avg_val:.2f}{pct_str} · Tracked Low: {curr}{low_val:.2f} · Checked {checked} UTC</div>
              {spark_html}
            </div>"""

    if not cards:
        cards = '<div class="card"><div class="muted">No products tracked yet. Add items to watchlist.json.</div></div>'

    if best_srv_prices:
        b_val, b_curr, b_lbl, b_name = min(best_srv_prices, key=lambda x: x[0])
        best_kpi = f"{b_curr}{b_val:.2f}/{b_lbl}"
        best_sub = html.escape(b_name)
    else:
        best_kpi, best_sub = "—", "No price data yet"

    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>UK Deals &amp; Price Tracker</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8; --green: #22c55e;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 24px; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    line-height: 1.5;
  }}
  .wrap {{ max-width: 1180px; margin: 0 auto; }}
  nav {{ display: flex; gap: 10px; margin-bottom: 20px; flex-wrap: wrap; }}
  .nav-link {{
    text-decoration: none; color: var(--muted); background: var(--card);
    border: 1px solid var(--border); padding: 8px 14px; border-radius: 10px;
    font-size: 0.9rem; font-weight: 600;
  }}
  .nav-link.active {{ color: var(--text); border-color: var(--accent); background: rgba(56,189,248,0.12); }}
  header {{ display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 12px; margin-bottom: 24px; }}
  h1 {{ margin: 0; font-size: 1.75rem; }}
  h3 {{ margin: 0; font-size: 1.05rem; }}
  .muted {{ color: var(--muted); font-size: 0.9rem; }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 14px; margin-bottom: 24px; }}
  .kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }}
  .kpi-lbl {{ color: var(--muted); font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.04em; }}
  .kpi-val {{ font-size: 1.5rem; font-weight: 700; margin-top: 4px; }}
  .kpi-sub {{ color: var(--muted); font-size: 0.8rem; margin-top: 2px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; }}
  .card-head {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 10px; flex-wrap: wrap; }}
  .prod-title {{ display: flex; align-items: center; gap: 12px; }}
  .prod-thumb {{ width: 48px; height: 48px; object-fit: contain; background: #fff; border-radius: 8px; padding: 3px; flex-shrink: 0; border: 1px solid var(--border); }}
  .badge {{ background: #0f172a; border: 1px solid var(--border); color: var(--accent); font-size: 0.78rem; padding: 3px 10px; border-radius: 999px; white-space: nowrap; }}
  .pill {{ color: var(--muted); font-size: 0.75rem; white-space: nowrap; }}
  .spark-wrap {{ background: #0f172a; border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px 6px; margin-bottom: 12px; }}
  .spark-svg {{ width: 100%; height: 46px; display: block; }}
  .spark-meta {{ display: flex; justify-content: space-between; font-size: 0.72rem; color: var(--muted); margin-top: 2px; }}
  .table-scroll {{ max-height: 245px; overflow-y: auto; overflow-x: auto; border-radius: 8px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
  th, td {{ text-align: left; padding: 10px 8px; border-bottom: 1px solid #263348; }}
  th {{ color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; position: sticky; top: 0; background: var(--card); z-index: 1; }}
</style>
</head>
<body>
<div class="wrap">
  <nav>
    <a class="nav-link" href="index.html">🏋️ Health &amp; Training</a>
    <a class="nav-link active" href="deals.html">🛒 UK Deals &amp; Price Tracker</a>
  </nav>
  <header>
    <div>
      <h1>🛒 UK Deals &amp; Pack-Size Value Tracker</h1>
      <div class="muted">Checked every 4 hours via GitHub Actions · Telegram alerts on target drops</div>
    </div>
    <div class="muted">Updated {updated_str}</div>
  </header>

  <section class="kpis">
    <div class="kpi">
      <div class="kpi-lbl">Tracked Products</div>
      <div class="kpi-val">{len(history)}</div>
      <div class="kpi-sub">UK GBP (£) watchlist</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">Active Deal Alerts</div>
      <div class="kpi-val" style="color:{'var(--green)' if active_deals else 'var(--text)'};">{active_deals}</div>
      <div class="kpi-sub">Items at or below target</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">Best Unit Value Now</div>
      <div class="kpi-val" style="color:var(--accent);">{best_kpi}</div>
      <div class="kpi-sub">{best_sub}</div>
    </div>
  </section>

  {cards}
</div>
<script>
  // Default each product table to the bottom (showing the last 5 rows); scroll up to see better deals
  document.querySelectorAll('.table-scroll').forEach(el => {{
    el.scrollTop = el.scrollHeight;
  }});
</script>
</body>
</html>
"""
    return page_html, active_deals


def build_html(workouts: list[dict], routines: list[dict], steps: list[tuple[str, int]], active_deals: int = 0) -> str:
    now = datetime.now(timezone.utc)
    six_weeks_ago = now - timedelta(days=42)

    recent_6w = [w for w in workouts if w.get("start_time") and parse_iso(w["start_time"]) >= six_weeks_ago]
    w_count_6w = len(recent_6w)
    freq_per_week = w_count_6w / 6.0

    durations_6w = []
    sets_6w = 0
    for w in recent_6w:
        try:
            dur = int((parse_iso(w["end_time"]) - parse_iso(w["start_time"])).total_seconds())
            durations_6w.append(dur)
        except Exception:
            pass
        for ex in w.get("exercises", []):
            sets_6w += len(ex.get("sets", []))

    avg_dur = int(sum(durations_6w) / len(durations_6w)) if durations_6w else 0

    week_counts = defaultdict(int)
    for w in workouts:
        if not w.get("start_time"):
            continue
        dt = parse_iso(w["start_time"])
        iso_y, iso_w, _ = dt.isocalendar()
        week_counts[f"{iso_y}-W{iso_w:02d}"] += 1

    last_8_weeks = []
    for i in range(7, -1, -1):
        d = now - timedelta(days=i * 7)
        iso_y, iso_w, _ = d.isocalendar()
        key = f"{iso_y}-W{iso_w:02d}"
        if not last_8_weeks or last_8_weeks[-1][0] != key:
            last_8_weeks.append((key, week_counts.get(key, 0)))

    latest_step_date, latest_steps = steps[-1] if steps else ("—", 0)
    last7_steps = steps[-7:]
    avg_steps_7 = round(sum(s for _, s in last7_steps) / len(last7_steps)) if last7_steps else 0
    step_goal = 8000

    max_wk = max([c for _, c in last_8_weeks] + [5])
    wk_bars_html = ""
    for label, count in last_8_weeks:
        pct = round((count / max_wk) * 100)
        color = "#22c55e" if count >= 4 else ("#eab308" if count >= 2 else "#64748b")
        wk_bars_html += f"""
        <div class="bar-col">
          <div class="bar-val">{count}</div>
          <div class="bar-track"><div class="bar-fill" style="height:{pct}%;background:{color};"></div></div>
          <div class="bar-lbl">{label.split('-')[1]}</div>
        </div>"""

    recent_steps = steps[-14:]
    max_st = max([s for _, s in recent_steps] + [step_goal])
    st_bars_html = ""
    for d, s in recent_steps:
        pct = round((s / max_st) * 100)
        color = "#22c55e" if s >= step_goal else "#38bdf8"
        st_bars_html += f"""
        <div class="bar-col">
          <div class="bar-val">{s:,}</div>
          <div class="bar-track"><div class="bar-fill" style="height:{pct}%;background:{color};"></div></div>
          <div class="bar-lbl">{d[5:]}</div>
        </div>"""
    if not st_bars_html:
        st_bars_html = '<div class="muted">No step data yet.</div>'

    routine_cards_html = ""
    for r in routines:
        exs = r.get("exercises", [])
        total_sets = sum(len(e.get("sets", [])) for e in exs)
        ex_items = "".join(
            f"<li><span>{html.escape(e.get('title', ''))}</span><span class='pill'>{len(e.get('sets', []))} sets</span></li>"
            for e in exs
        )
        routine_cards_html += f"""
        <div class="card">
          <div class="card-head">
            <h3>{html.escape(r.get('title', 'Routine'))}</h3>
            <span class="badge">{len(exs)} ex · {total_sets} sets</span>
          </div>
          <ul class="ex-list">{ex_items}</ul>
        </div>"""

    workout_rows_html = ""
    for w in workouts[:12]:
        dt_str = w.get("start_time", "")[:10]
        try:
            dur = fmt_duration(int((parse_iso(w["end_time"]) - parse_iso(w["start_time"])).total_seconds()))
        except Exception:
            dur = "—"
        exs = w.get("exercises", [])
        sc = sum(len(e.get("sets", [])) for e in exs)
        workout_rows_html += f"""
        <tr>
          <td>{html.escape(dt_str)}</td>
          <td><strong>{html.escape(w.get('title', ''))}</strong></td>
          <td>{dur}</td>
          <td>{len(exs)}</td>
          <td>{sc}</td>
        </tr>"""

    updated_str = now.strftime("%Y-%m-%d %H:%M UTC")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Health &amp; Training Dashboard</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8; --green: #22c55e;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 24px; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    line-height: 1.5;
  }}
  .wrap {{ max-width: 1180px; margin: 0 auto; }}
  nav {{ display: flex; gap: 10px; margin-bottom: 20px; flex-wrap: wrap; }}
  .nav-link {{
    text-decoration: none; color: var(--muted); background: var(--card);
    border: 1px solid var(--border); padding: 8px 14px; border-radius: 10px;
    font-size: 0.9rem; font-weight: 600;
  }}
  .nav-link.active {{ color: var(--text); border-color: var(--accent); background: rgba(56,189,248,0.12); }}
  header {{ display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 12px; margin-bottom: 24px; }}
  h1 {{ margin: 0; font-size: 1.75rem; }}
  h2 {{ margin: 28px 0 14px; font-size: 1.15rem; color: #e2e8f0; }}
  h3 {{ margin: 0; font-size: 1rem; }}
  .muted {{ color: var(--muted); font-size: 0.9rem; }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(185px, 1fr)); gap: 14px; }}
  .kpi {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }}
  .kpi-lbl {{ color: var(--muted); font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.04em; }}
  .kpi-val {{ font-size: 1.6rem; font-weight: 700; margin-top: 4px; }}
  .kpi-sub {{ color: var(--muted); font-size: 0.8rem; margin-top: 2px; }}
  .grid-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; }}
  .grid-routines {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 14px; }}
  .card {{ background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 18px; }}
  .card-head {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 12px; }}
  .badge {{ background: #0f172a; border: 1px solid var(--border); color: var(--accent); font-size: 0.75rem; padding: 3px 8px; border-radius: 999px; white-space: nowrap; }}
  .chart {{ display: flex; align-items: flex-end; gap: 10px; height: 170px; padding-top: 12px; }}
  .bar-col {{ flex: 1; display: flex; flex-direction: column; align-items: center; height: 100%; min-width: 28px; }}
  .bar-val {{ font-size: 0.72rem; color: var(--muted); margin-bottom: 4px; }}
  .bar-track {{ flex: 1; width: 100%; max-width: 38px; background: #0f172a; border-radius: 6px; display: flex; align-items: flex-end; overflow: hidden; }}
  .bar-fill {{ width: 100%; border-radius: 6px 6px 0 0; transition: height 0.3s; }}
  .bar-lbl {{ font-size: 0.72rem; color: var(--muted); margin-top: 6px; }}
  .ex-list {{ list-style: none; padding: 0; margin: 0; }}
  .ex-list li {{ display: flex; justify-content: space-between; gap: 8px; padding: 6px 0; border-bottom: 1px solid #263348; font-size: 0.88rem; }}
  .ex-list li:last-child {{ border-bottom: none; }}
  .pill {{ color: var(--muted); font-size: 0.78rem; white-space: nowrap; }}
  .spark-wrap {{ background: #0f172a; border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px 6px; margin-bottom: 12px; }}
  .spark-svg {{ width: 100%; height: 46px; display: block; }}
  .spark-meta {{ display: flex; justify-content: space-between; font-size: 0.72rem; color: var(--muted); margin-top: 2px; }}
  .table-scroll {{ max-height: 245px; overflow-y: auto; overflow-x: auto; border-radius: 8px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
  th, td {{ text-align: left; padding: 10px 8px; border-bottom: 1px solid #263348; }}
  th {{ color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; position: sticky; top: 0; background: var(--card); z-index: 1; }}
  .goals {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }}
  .goal-item {{ background: #0f172a; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-size: 0.86rem; }}
  .goal-item strong {{ color: var(--accent); display: block; margin-bottom: 2px; }}
</style>
</head>
<body>
<div class="wrap">
  <nav>
    <a class="nav-link active" href="index.html">🏋️ Health &amp; Training</a>
    <a class="nav-link" href="deals.html">🛒 UK Deals &amp; Price Tracker{' 🔥' if active_deals else ''}</a>
  </nav>
  <header>
    <div>
      <h1>🏋️ Health &amp; Training Dashboard</h1>
      <div class="muted">Hevy Workouts + iPhone Apple Health Steps · Auto-updated daily via GitHub Actions</div>
    </div>
    <div class="muted">Updated {updated_str}</div>
  </header>

  <section class="kpis">
    <div class="kpi">
      <div class="kpi-lbl">Latest Steps ({html.escape(latest_step_date)})</div>
      <div class="kpi-val" style="color:var(--accent);">{latest_steps:,}</div>
      <div class="kpi-sub">7-day avg: {avg_steps_7:,} / goal {step_goal:,}</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">Workouts (Last 6 Wks)</div>
      <div class="kpi-val">{w_count_6w}</div>
      <div class="kpi-sub">{freq_per_week:.1f} / week (target: 4–5/wk)</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">Avg Session Length</div>
      <div class="kpi-val">{fmt_duration(avg_dur)}</div>
      <div class="kpi-sub">Target: 60–75 min</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">Total Sets (Last 6 Wks)</div>
      <div class="kpi-val">{sets_6w}</div>
      <div class="kpi-sub">{len(routines)} active routines</div>
    </div>
  </section>

  <h2>Trends</h2>
  <section class="grid-2">
    <div class="card">
      <div class="card-head">
        <h3>Workouts per Week (Last 8 Weeks)</h3>
        <span class="badge">Target: 4–5/wk</span>
      </div>
      <div class="chart">{wk_bars_html}</div>
    </div>
    <div class="card">
      <div class="card-head">
        <h3>Daily Steps (Apple Health)</h3>
        <span class="badge">Goal: {step_goal:,}/day</span>
      </div>
      <div class="chart">{st_bars_html}</div>
    </div>
  </section>

  <h2>Current Focus Targets</h2>
  <section class="card">
    <div class="goals">
      <div class="goal-item"><strong>Lat Pulldown (Upper 1 #1)</strong>1 warm-up + 3×6–10 @ 50 kg → bump to 55 kg at 3×10</div>
      <div class="goal-item"><strong>Pull Ups (Upper 2 #1)</strong>Push past 3×12 or add +2.5–5 kg for 6–10 reps</div>
      <div class="goal-item"><strong>Forearms (2×/week)</strong>Reverse Curl (Cable) on Upper 2 + Wrist Curl superset on Arms</div>
      <div class="goal-item"><strong>Glutes &amp; Upper Back</strong>Hip Thrust on Lower 2 + Chest Supported Incline Row on Upper 1</div>
    </div>
  </section>

  <h2>Your 5-Day Split ({len(routines)} Routines)</h2>
  <section class="grid-routines">
    {routine_cards_html}
  </section>

  <h2>Recent Workouts</h2>
  <section class="card" style="overflow-x:auto;">
    <table>
      <thead><tr><th>Date</th><th>Workout</th><th>Duration</th><th>Exercises</th><th>Sets</th></tr></thead>
      <tbody>{workout_rows_html}</tbody>
    </table>
  </section>
</div>
</body>
</html>
"""


def main() -> None:
    hevy_key = os.environ["HEVY_API_KEY"]
    gist_id = os.environ["GIST_ID"]
    gist_token = os.environ["GIST_TOKEN"]

    steps = fetch_steps(gist_id, gist_token)
    workouts, routines = fetch_hevy(hevy_key)
    deals_html, active_deals = build_deals_page(Path("history.json"))

    Path("index.html").write_text(build_html(workouts, routines, steps, active_deals), encoding="utf-8")
    Path("deals.html").write_text(deals_html, encoding="utf-8")
    print(f"Generated index.html & deals.html ({len(steps)} step days, {len(workouts)} recent workouts, {len(routines)} routines, {active_deals} active deals)")


if __name__ == "__main__":
    main()
