"""Server-rendered dashboard.

No build step, no JS framework, no external assets -- it must render in a
locked-down environment and be readable over a screen share.
"""

from __future__ import annotations

import html
import json
from typing import Any

STATUS_STYLE = {
    "succeeded": ("#0b7a3b", "#d7f5e3"),
    "failed": ("#a11b1b", "#fbe0e0"),
    "timed_out": ("#8a5a00", "#fdf0d5"),
    "blocked": ("#7a4bbd", "#eee3fb"),
    "running": ("#1257a8", "#dceafb"),
    "pending": ("#555a61", "#e8eaed"),
}


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""))


def _pill(status: str) -> str:
    fg, bg = STATUS_STYLE.get(status, ("#555a61", "#e8eaed"))
    return (
        f'<span class="pill" style="color:{fg};background:{bg}">'
        f"{_esc(status)}</span>"
    )


def _stat(label: str, value: Any, sub: str = "", accent: str = "") -> str:
    shown = "—" if value is None else value
    cls = f" stat--{accent}" if accent else ""
    return f"""
      <div class="stat{cls}">
        <div class="stat__value">{_esc(shown)}</div>
        <div class="stat__label">{_esc(label)}</div>
        {f'<div class="stat__sub">{_esc(sub)}</div>' if sub else ''}
      </div>"""


def _rows_table(rows) -> str:
    if not rows:
        return (
            '<p class="empty">No remediations yet. Label an issue '
            '<code>devin-fix</code> in the target repo, or run the scanner.</p>'
        )

    body = []
    for row in rows:
        out = {}
        if row["structured_output"]:
            try:
                out = json.loads(row["structured_output"])
            except ValueError:
                out = {}

        pr = (
            f'<a href="{_esc(row["pr_url"])}" target="_blank" rel="noopener">PR ↗</a>'
            if row["pr_url"] else '<span class="muted">—</span>'
        )
        session = (
            f'<a href="{_esc(row["session_url"])}" target="_blank" rel="noopener">'
            f'{_esc((row["session_id"] or "")[:14])}…</a>'
            if row["session_id"] else '<span class="muted">—</span>'
        )
        conf = out.get("confidence")
        conf_html = f'<span class="conf conf--{_esc(conf)}">{_esc(conf)}</span>' if conf else ""
        detail = out.get("summary") or row["failure_reason"] or ""

        body.append(f"""
        <tr>
          <td class="num"><a href="{_esc(row['issue_url'])}" target="_blank"
              rel="noopener">#{_esc(row['issue_number'])}</a></td>
          <td class="title">
            <div>{_esc(row['issue_title'])}</div>
            {f'<div class="detail">{_esc(detail[:180])}</div>' if detail else ''}
          </td>
          <td><span class="tag">{_esc(row['category'])}</span></td>
          <td>{_pill(row['status'])} {conf_html}</td>
          <td>{session}</td>
          <td>{pr}</td>
        </tr>""")

    return f"""
    <table>
      <thead>
        <tr><th>Issue</th><th>Title</th><th>Category</th><th>Status</th>
            <th>Session</th><th>Output</th></tr>
      </thead>
      <tbody>{''.join(body)}</tbody>
    </table>"""


def _events_list(events) -> str:
    if not events:
        return '<p class="empty">No events recorded yet.</p>'
    items = []
    for ev in events[:25]:
        ts = (ev["created_at"] or "")[11:19]
        issue = f'#{ev["issue_number"]}' if ev["issue_number"] else "—"
        items.append(
            f'<li><code class="ts">{_esc(ts)}</code>'
            f'<span class="ev">{_esc(ev["kind"])}</span>'
            f'<span class="muted">{_esc(issue)}</span></li>'
        )
    return f'<ul class="events">{"".join(items)}</ul>'


def render_dashboard(snap: dict, rows, events) -> str:
    t = snap["totals"]
    r = snap["rates"]
    d = snap["duration_minutes"]

    warn = ""
    if t["stale_sessions"]:
        warn = (
            f'<div class="warn">⚠ {t["stale_sessions"]} session(s) past the '
            f'timeout with no verdict — worth a look.</div>'
        )

    cat_rows = "".join(
        f"<tr><td><span class='tag'>{_esc(name)}</span></td><td>{c['total']}</td>"
        f"<td>{c['succeeded']}</td><td>{c['with_pr']}</td></tr>"
        for name, c in sorted(snap["by_category"].items())
    ) or '<tr><td colspan="4" class="muted">no data</td></tr>'

    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="15">
<title>Devin Autofix — {_esc(snap['repo'])}</title>
<style>
  :root {{
    --bg:#f6f7f9; --card:#fff; --ink:#15181d; --muted:#666d78;
    --line:#e3e6ea; --accent:#1257a8;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg:#0f1216; --card:#171b21; --ink:#e8eaed; --muted:#9aa3ad;
             --line:#262c34; --accent:#5aa2ff; }}
  }}
  * {{ box-sizing:border-box }}
  body {{ margin:0; background:var(--bg); color:var(--ink);
    font:15px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Roboto,sans-serif; }}
  .wrap {{ max-width:1180px; margin:0 auto; padding:28px 20px 60px }}
  header {{ display:flex; justify-content:space-between; align-items:baseline;
    flex-wrap:wrap; gap:10px; margin-bottom:6px }}
  h1 {{ font-size:21px; margin:0; letter-spacing:-.01em }}
  h2 {{ font-size:14px; text-transform:uppercase; letter-spacing:.07em;
    color:var(--muted); margin:32px 0 12px }}
  .sub {{ color:var(--muted); font-size:13px }}
  .stats {{ display:grid; gap:12px; margin-top:18px;
    grid-template-columns:repeat(auto-fit,minmax(150px,1fr)) }}
  .stat {{ background:var(--card); border:1px solid var(--line);
    border-radius:10px; padding:14px 16px }}
  .stat--good {{ border-left:3px solid #0b7a3b }}
  .stat--warn {{ border-left:3px solid #a11b1b }}
  .stat__value {{ font-size:27px; font-weight:600; letter-spacing:-.02em }}
  .stat__label {{ color:var(--muted); font-size:12px; margin-top:3px }}
  .stat__sub {{ color:var(--muted); font-size:11px; margin-top:5px; opacity:.85 }}
  table {{ width:100%; border-collapse:collapse; background:var(--card);
    border:1px solid var(--line); border-radius:10px; overflow:hidden;
    font-size:14px }}
  th {{ text-align:left; font-size:11px; text-transform:uppercase;
    letter-spacing:.06em; color:var(--muted); padding:10px 12px;
    border-bottom:1px solid var(--line); font-weight:600 }}
  td {{ padding:11px 12px; border-bottom:1px solid var(--line);
    vertical-align:top }}
  tr:last-child td {{ border-bottom:none }}
  .num a {{ font-variant-numeric:tabular-nums; font-weight:600 }}
  .title div:first-child {{ font-weight:500 }}
  .detail {{ color:var(--muted); font-size:12.5px; margin-top:3px }}
  a {{ color:var(--accent); text-decoration:none }}
  a:hover {{ text-decoration:underline }}
  .muted {{ color:var(--muted) }}
  .pill {{ display:inline-block; padding:2px 9px; border-radius:99px;
    font-size:12px; font-weight:600 }}
  .tag {{ display:inline-block; padding:2px 8px; border-radius:5px;
    background:var(--bg); border:1px solid var(--line); font-size:12px;
    color:var(--muted) }}
  .conf {{ font-size:11px; color:var(--muted); margin-left:5px }}
  .conf--low {{ color:#a11b1b; font-weight:600 }}
  .events {{ list-style:none; padding:0; margin:0; background:var(--card);
    border:1px solid var(--line); border-radius:10px; font-size:13px }}
  .events li {{ display:flex; gap:12px; padding:7px 13px;
    border-bottom:1px solid var(--line) }}
  .events li:last-child {{ border-bottom:none }}
  .ts {{ color:var(--muted); font-size:12px }}
  .ev {{ flex:1 }}
  .warn {{ background:#fdf0d5; color:#8a5a00; border:1px solid #f0d9a8;
    padding:10px 14px; border-radius:8px; margin-top:16px; font-size:14px }}
  .empty {{ color:var(--muted); background:var(--card); padding:22px;
    border:1px dashed var(--line); border-radius:10px; text-align:center }}
  code {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12.5px }}
  .cols {{ display:grid; gap:22px; grid-template-columns:1.5fr 1fr }}
  @media (max-width:860px) {{ .cols {{ grid-template-columns:1fr }} }}
</style></head><body><div class="wrap">

<header>
  <h1>Autonomous Remediation Pipeline</h1>
  <div class="sub"><code>{_esc(snap['repo'])}</code> · refreshed
    {_esc(snap['generated_at'][11:19])} UTC · auto-refresh 15s</div>
</header>
{warn}

<div class="stats">
  {_stat("PRs opened", t["prs_opened"], "ready for human review", "good")}
  {_stat("Success rate", f"{r['success_rate_pct']}%" if r['success_rate_pct'] is not None else None,
         f"{t['succeeded']}/{t['resolved']} resolved attempts")}
  {_stat("In flight", t["running"], f"cap {snap['capacity']['max_concurrent']} concurrent")}
  {_stat("Blocked", t["blocked"], "awaiting a human decision",
         "warn" if t["blocked"] else "")}
  {_stat("Failed", t["failed"] + t["timed_out"], "incl. timeouts",
         "warn" if (t["failed"] + t["timed_out"]) else "")}
  {_stat("Median time to verdict",
         f"{d['median_session']}m" if d['median_session'] is not None else None,
         f"n={d['samples']} completed")}
</div>

<div class="cols">
  <div>
    <h2>Remediations</h2>
    {_rows_table(rows)}
  </div>
  <div>
    <h2>By category</h2>
    <table><thead><tr><th>Category</th><th>Total</th><th>OK</th><th>PR</th></tr>
      </thead><tbody>{cat_rows}</tbody></table>

    <h2>Recent events</h2>
    {_events_list(events)}
  </div>
</div>

<h2>Endpoints</h2>
<p class="sub"><code>POST /webhook/github</code> · <code>GET /api/metrics</code> ·
<code>GET /metrics</code> (Prometheus) · <code>GET /healthz</code> ·
<code>POST /api/scan</code> · <code>POST /api/poll</code></p>

</div></body></html>"""
