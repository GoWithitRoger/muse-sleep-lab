"""Standalone HTML rendering for aggregate Muse night analysis.

The renderer deliberately consumes the analysis result as data and never reads
the private artifact paths included in it.  Wall-clock stage geometry is based
only on each epoch's ``wall_spans``; compressed ``onset_s``/``duration_s``
values are not sufficient to draw across capture gaps.
"""

from __future__ import annotations

import html
import math
from datetime import datetime
from typing import Any

from .stages import SCORED_STAGES, SLEEP_STAGES, normalize_stage


N3_CAVEAT = "Muse 'deep sleep' (N3) is relative to this night: no epochs reach clinical slow-wave amplitude."
_STAGE_COLORS = {
    "WAKE": "#f59e0b",
    "N1": "#93c5fd",
    "N2": "#60a5fa",
    "N3": "#2563eb",
    "REM": "#c084fc",
}


def render_night_report(result: dict[str, Any]) -> str:
    """Return a self-contained, escaped HTML report for a night result."""

    result = result if isinstance(result, dict) else {}
    summary = _dict(result.get("summary"))
    start = _night_start(result)
    end = _night_end(result, start, summary)
    captured = _seconds(summary.get("captured_duration_s"))
    scored = _seconds(summary.get("scored_duration_s"))
    unscored = _seconds(summary.get("unscored_recorded_duration_s"), max(0.0, captured - scored))
    gaps = _seconds(summary.get("gap_duration_s"))
    timeline_end = max(_timeline_end(result), captured + gaps, 1.0)

    metrics = "".join(
        _metric(label, _minutes(value))
        for label, value in (
            ("Captured", captured),
            ("Scored", scored),
            ("Unscored EEG", unscored),
            ("Gap time", gaps),
        )
    )
    raw_parts = _list(result.get("parts"))
    parts = _part_groups(raw_parts, start)
    part_counts = _part_counts(raw_parts)

    title = f"Muse Sleep Lab · Night {_text(result.get('night_id'), 'report')}"
    date_line = _date_line(start, end)
    status = _text(result.get("status"), "unknown")
    validation = _dict(result.get("stage_validation"))
    disputed = validation.get("status") == "user_disputed"
    validation_notice = (
        '<div class="notice"><strong>Sleep staging unreliable.</strong> '
        + _e(_text(validation.get("message")))
        + ' Saved EEG and capture coverage remain available. The model outputs below are retained for diagnosis.</div>'
        if disputed else ""
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)}</title>
<style>
:root {{ color-scheme: light; --ink:#172033; --muted:#64748b; --line:#dbe2ea; --panel:#fff; --wash:#f5f7fa; --blue:#1d4ed8; }}
* {{ box-sizing:border-box; }} body {{ margin:0; background:#eef2f6; color:var(--ink); font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }}
main {{ max-width:1180px; margin:0 auto; padding:28px 20px 48px; }} header {{ display:flex; justify-content:space-between; gap:24px; align-items:flex-start; margin-bottom:20px; }}
h1 {{ margin:0; font-size:clamp(25px,4vw,38px); letter-spacing:-.025em; }} h2 {{ margin:28px 0 10px; font-size:19px; }} h3 {{ margin:0 0 8px; font-size:15px; }} p {{ margin:7px 0; }}
.eyebrow,.muted {{ color:var(--muted); }} .eyebrow {{ font-size:12px; font-weight:700; letter-spacing:.11em; text-transform:uppercase; }}
.status {{ border:1px solid var(--line); border-radius:999px; padding:5px 10px; color:#334155; font-size:12px; font-weight:700; white-space:nowrap; }}
.notice {{ border:1px solid #f0c36b; border-radius:10px; background:#fff8e7; padding:13px 15px; }} .notice strong {{ color:#713f12; }}
.cards {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; margin-top:17px; }} .card {{ border:1px solid var(--line); border-radius:10px; background:var(--panel); padding:13px; }} .card strong {{ display:block; font-size:21px; }} .card span {{ color:var(--muted); font-size:12px; }}
.panel {{ border:1px solid var(--line); border-radius:12px; background:var(--panel); padding:15px; margin-top:16px; overflow:hidden; }} .timeline {{ width:100%; height:auto; display:block; }}
table {{ width:100%; border-collapse:collapse; }} th,td {{ border-bottom:1px solid var(--line); padding:9px 8px; text-align:left; vertical-align:top; }} th {{ color:#475569; font-size:12px; text-transform:uppercase; letter-spacing:.05em; }}
.parts td {{ font-size:13px; }} details {{ margin-top:7px; }} summary {{ cursor:pointer; color:var(--blue); font-size:12px; }} ul {{ margin:6px 0 0 18px; padding:0; }} .footnote {{ color:var(--muted); font-size:12px; }} .part-counts {{ display:flex; flex-wrap:wrap; gap:8px; margin:8px 0 12px; }} .part-count {{ border:1px solid var(--line); border-radius:8px; background:var(--wash); padding:8px 10px; }} .part-count strong {{ display:block; font-size:18px; }} .part-count span {{ color:var(--muted); font-size:11px; }} .part-list {{ max-height:360px; overflow:auto; border:1px solid var(--line); border-radius:8px; }}
.method-tabs {{ margin-top:16px; }} .method-tabs input {{ position:absolute; opacity:0; pointer-events:none; }} .method-tabs nav {{ display:flex; flex-wrap:wrap; gap:6px; border-bottom:1px solid var(--line); }} .method-tabs label {{ cursor:pointer; border:1px solid transparent; border-bottom:0; border-radius:8px 8px 0 0; padding:9px 12px; color:var(--muted); font-weight:700; font-size:13px; }} .method-tabs label:hover {{ color:var(--blue); }} .method-tabs input:focus-visible + label {{ outline:3px solid #93c5fd; outline-offset:2px; }} .method-tabs input:checked + label {{ color:var(--blue); background:var(--panel); border-color:var(--line); margin-bottom:-1px; }} .method-panel {{ display:none; border:1px solid var(--line); border-top:0; border-radius:0 0 12px 12px; background:var(--panel); padding:15px; }} #method-yasa:checked ~ .method-panels #panel-yasa, #method-aisleep:checked ~ .method-panels #panel-aisleep {{ display:block; }}
@media (max-width:700px) {{ main {{ padding:20px 12px 36px; }} header {{ display:block; }} .status {{ display:inline-block; margin-top:10px; }} .cards {{ grid-template-columns:repeat(2,minmax(0,1fr)); }} .parts {{ min-width:760px; }} .panel.table-wrap {{ overflow:auto; }} }}
</style></head><body><main>
<header><div><div class="eyebrow">Local research report</div><h1>Muse Sleep Lab night</h1><p class="muted">{_e(date_line)} · Night {_e(_text(result.get('night_id'), 'unknown'))}</p></div><span class="status">{_e(status)}</span></header>
<div class="notice"><strong>Research and personal-wellness evidence only.</strong> Muse EEG stages are estimates and this report is not a clinical diagnosis, a full PSG report, or a replacement for polysomnography. EOG, EMG, ECG, respiration, and SpO2 were not recorded here unless separately supplied.</div>
{validation_notice}
<div class="cards">{metrics}</div>
{_method_tabs(result, timeline_end)}
<section class="panel"><h2>Recording parts</h2><p class="footnote">{part_counts["scored"]} scored · {part_counts["captured_unscored"]} captured but unscored · {part_counts["empty"]} empty attempts. Groups are collapsed to keep the report readable; all quality and error details remain available.</p><div class="part-counts"><div class="part-count"><strong>{part_counts["scored"]}</strong><span>scored parts</span></div><div class="part-count"><strong>{part_counts["captured_unscored"]}</strong><span>captured, unscored</span></div><div class="part-count"><strong>{part_counts["empty"]}</strong><span>empty attempts</span></div></div>{parts}</section>
<p class="footnote">Captured time reflects durable EEG evidence. Scored time reflects epochs returned by the configured research scorer. Review waveform quality, confidence, and interruptions before drawing conclusions.</p>
</main></body></html>"""


def _method_tabs(result: dict[str, Any], timeline_end: float) -> str:
    """Render both analysis methods in one keyboard-accessible report view."""
    experiment = _dict(result.get("aisleep_experiment"))

    # The report is static and may be served with a strict CSP, so these are
    # CSS radio tabs rather than a script-driven tab widget. The first method
    # is selected by default and remains usable with keyboard focus.
    uncertain = int(_seconds(_dict(result.get("summary")).get("uncertain_epoch_count")))
    total = int(_seconds(_dict(result.get("summary")).get("hypnogram_epoch_count")))
    experiment_stages = _dict(experiment.get("stage_minutes"))
    experiment_rows = "".join(f"<tr><th>{_e(stage)}</th><td>{_seconds(experiment_stages.get(stage)):.1f} min</td></tr>" for stage in SCORED_STAGES)
    experiment_notes = "".join(f"<li>{_e(note)}</li>" for note in experiment.get("notes", []) if isinstance(note, str))
    summary = _dict(result.get("summary"))
    stages = _stage_minutes(summary, result)
    stage_available = bool(summary.get("estimated_stage_minutes")) or any(
        _seconds(row.get("covered_duration_s"), _seconds(row.get("duration_s"))) > 0
        for row in _list(result.get("hypnogram"))
    )
    stage_rows = "".join(f"<tr><th>{_e(stage)}</th><td>{_e(_minutes(minutes * 60))}</td></tr>" for stage, minutes in stages.items()) if stage_available else '<tr><td colspan="2" class="muted">No YASA stage estimates were recovered.</td></tr>'
    stage_distribution = f'<h3>Estimated YASA stage distribution</h3><table><thead><tr><th>Stage</th><th>Minutes</th></tr></thead><tbody>{stage_rows}</tbody></table>'
    if stage_available:
        sleep_seconds = sum(stages.get(stage, 0.0) * 60 for stage in SLEEP_STAGES)
        stage_distribution += f'<p class="footnote">Estimated sleep time (N1 + N2 + N3 + REM): <strong>{_e(_minutes(sleep_seconds))}</strong>. Sleep efficiency is not reported because missing wall-clock time makes it misleading.</p>'
    numerical_status = str(experiment.get("numerical_status", "")).lower()
    aisleep_warning = '<p class="notice"><strong>KDE numerical instability detected.</strong> N3 absence is uninterpretable in this run, and AISleep labels are not a reliable measurement.</p>' if numerical_status == "numerically_suspect" else '<p class="notice"><strong>Numerical validity warning:</strong> Experimental result; accuracy unverified for this Muse workflow. It is an additional algorithm, not confirmation of sleep stages.</p>'
    primary_plot = _hypnogram(result, timeline_end) if _list(result.get("hypnogram")) else '<p class="muted">YASA hypnogram is unavailable for this night.</p>'
    aisleep_plot = _hypnogram({"night_started_at": result.get("night_started_at"), "hypnogram": experiment.get("hypnogram"), "gaps": result.get("gaps")}, timeline_end)
    return f'''<section class="panel method-tabs" role="radiogroup" aria-labelledby="methods-title">
<h2 id="methods-title">Analysis methods</h2>
<p class="footnote"><strong>{uncertain} of {total} primary epochs flagged uncertain.</strong> Choose a method to inspect its timeline and totals. These research outputs cannot establish clinical sleep duration.</p>
<input type="radio" name="analysis-method" id="method-yasa" aria-labelledby="tab-yasa" checked><label id="tab-yasa" for="method-yasa">YASA · primary EEG</label>
<input type="radio" name="analysis-method" id="method-aisleep" aria-labelledby="tab-aisleep"><label id="tab-aisleep" for="method-aisleep">AISleep · experimental</label>
<div class="method-panels">
<section class="method-panel" id="panel-yasa" aria-labelledby="tab-yasa"><h3>Machine learning · YASA primary-channel hypnogram</h3><p class="footnote">{_e(_yasa_input_note(result))} This is an unvalidated Muse stage estimate; model confidence does not establish accuracy. Gray regions are missing capture time; no stage is assigned across a gap.</p>{primary_plot}<p class="footnote">{_e(N3_CAVEAT)}</p>{stage_distribution}</section>
<section class="method-panel" id="panel-aisleep" aria-labelledby="tab-aisleep"><h3>AISleep experiment · {_e(_text(experiment.get('channel'), 'available channel'))}</h3>{aisleep_warning if experiment else '<p class="muted">AISleep experimental results are unavailable for this night.</p>'}{aisleep_plot if experiment else ''}{f'<details><summary>AISleep stage totals and limitations</summary><table><tbody>{experiment_rows}</tbody></table><ul class="footnote">{experiment_notes}</ul></details>' if experiment else ''}</section>
</div></section>'''


def _yasa_input_note(result: dict[str, Any]) -> str:
    whole_night = _dict(result.get("whole_night_scoring"))
    if whole_night.get("status") != "done":
        return "Whole-night staging did not complete, so no YASA stages are shown."
    scoring_input = _dict(whole_night.get("input"))
    derivation = _text(scoring_input.get("eeg_derivation"), "unknown")
    reference = _text(scoring_input.get("reference"), "unknown reference")
    eog = scoring_input.get("eog_derivation")
    eog_text = f" with {eog} as an eye-movement proxy" if eog else " without an eye-movement channel"
    artifact_epochs = int(_seconds(scoring_input.get("artifact_epoch_count")))
    scored_parts = len(_list(whole_night.get("parts")))
    skipped_parts = sum(1 for error in _list(whole_night.get("errors")) if error.get("reason") != "shorter_than_epoch")
    noun = "recovered part was" if scored_parts == 1 else "recovered parts were"
    coverage = f"{scored_parts} {noun}" if not skipped_parts else f"{scored_parts} {noun} ({skipped_parts} left out; see part errors)"
    return (
        f"{coverage} scored as one continuous recording using {derivation} ({reference}){eog_text}. "
        f"{artifact_epochs} epochs with saturated, flat, or grossly disturbed signal are left unscored rather than staged."
    )


def _hypnogram(result: dict[str, Any], timeline_end: float) -> str:
    width, height, left, right, top, bottom = 1040, 300, 58, 18, 34, 42
    plot_w, plot_h = width - left - right, height - top - bottom
    rows = _list(result.get("hypnogram"))
    gaps = _list(result.get("gaps"))
    scale = plot_w / timeline_end
    pieces = [f'<svg class="timeline" viewBox="0 0 {width} {height}" role="img" aria-label="Wall-clock estimated sleep stages">']
    pieces.append(f'<rect x="{left}" y="{top}" width="{plot_w}" height="{plot_h}" fill="#f8fafc" stroke="#cbd5e1"/>')
    for gap in gaps:
        onset, duration = _span(gap)
        if duration <= 0:
            continue
        x, w = left + onset * scale, duration * scale
        pieces.append(f'<rect x="{x:.2f}" y="{top}" width="{w:.2f}" height="{plot_h}" fill="#cbd5e1" opacity=".8"><title>Missing capture: {_e(_minutes(duration))}</title></rect>')
    for index, stage in enumerate(SCORED_STAGES):
        y = top + (index + .5) * plot_h / len(SCORED_STAGES)
        pieces.append(f'<line x1="{left}" y1="{y:.2f}" x2="{left+plot_w}" y2="{y:.2f}" stroke="#e2e8f0"/>')
        pieces.append(f'<text x="{left-8}" y="{y+4:.2f}" text-anchor="end" font-size="12" fill="#475569">{stage}</text>')
    for row in rows:
        stage = _canonical_stage(row.get("stage"))
        if stage not in SCORED_STAGES:
            continue
        y = top + (SCORED_STAGES.index(stage) + .16) * plot_h / len(SCORED_STAGES)
        bar_h = plot_h / len(SCORED_STAGES) * .68
        for span in _list(row.get("wall_spans")):
            onset, duration = _span(span)
            if duration <= 0:
                continue
            x, w = left + onset * scale, duration * scale
            pieces.append(f'<rect x="{x:.2f}" y="{y:.2f}" width="{max(w, .5):.2f}" height="{bar_h:.2f}" rx="2" fill="{_STAGE_COLORS[stage]}"><title>{stage} · {_e(_minutes(duration))}</title></rect>')
    axis_start = _parse_datetime(_night_start(result))
    for tick in _ticks(timeline_end):
        x = left + tick * scale
        label = _local_clock(axis_start, tick) if axis_start else _clock(tick)
        pieces.append(f'<line x1="{x:.2f}" y1="{top+plot_h}" x2="{x:.2f}" y2="{top+plot_h+5}" stroke="#64748b"/><text x="{x:.2f}" y="{height-10}" text-anchor="middle" font-size="11" fill="#64748b">{_e(label)}</text>')
    pieces.append("</svg>")
    return "".join(pieces)


def _part_counts(parts: list[dict[str, Any]]) -> dict[str, int]:
    parts = [part for part in parts if not part.get("analysis_exclusion_reason")]
    scored = sum(1 for part in parts if _seconds(part.get("scored_duration_s")) > 0)
    captured_unscored = sum(1 for part in parts if _seconds(part.get("captured_duration_s")) > 0 and _seconds(part.get("scored_duration_s")) <= 0)
    return {"scored": scored, "captured_unscored": captured_unscored, "empty": max(0, len(parts) - scored - captured_unscored)}


def _part_groups(parts: list[dict[str, Any]], night_start: str | None) -> str:
    if not parts:
        return '<p class="muted">No recording parts were returned.</p>'
    groups: dict[str, list[tuple[int, dict[str, Any]]]] = {"Scored parts": [], "Captured but unscored": [], "Empty attempts": [], "Excluded duplicate attempts": []}
    for index, part in enumerate(parts, 1):
        captured, scored = _seconds(part.get("captured_duration_s")), _seconds(part.get("scored_duration_s"))
        group = "Excluded duplicate attempts" if part.get("analysis_exclusion_reason") else "Scored parts" if scored > 0 else "Captured but unscored" if captured > 0 else "Empty attempts"
        groups[group].append((index, part))
    output: list[str] = []
    for label, rows in groups.items():
        if not rows:
            continue
        body = "".join(_part_row(part, index, night_start) for index, part in rows)
        output.append(f'<details><summary>{_e(label)} · {len(rows)} parts</summary><div class="part-list"><table class="parts"><thead><tr><th>Part / start</th><th>Capture</th><th>Quality</th><th>Confidence</th><th>Errors</th></tr></thead><tbody>{body}</tbody></table></div></details>')
    return "".join(output)


def _part_row(part: dict[str, Any], index: int, night_start: str | None) -> str:
    captured = _seconds(part.get("captured_duration_s"))
    source_status = _text(part.get("source_status"), "unknown")
    capture_status = "Captured, interrupted" if source_status.lower() in {"failed", "partial"} and captured > 0 else source_status.replace("_", " ").title()
    if part.get("analysis_exclusion_reason"):
        capture_status = "Excluded: " + str(part["analysis_exclusion_reason"])
    quality = _dict(part.get("quality"))
    errors = _list(part.get("errors"))
    error_html = str(len(errors))
    if errors:
        items = "".join(f"<li>{_e(_text(_dict(error).get('error'), str(error)))}</li>" for error in errors[:8])
        error_html += f'<details><summary>show</summary><ul>{items}</ul></details>'
    start_label = _part_start_label(part, index, night_start)
    raw_id = _text(part.get('session_id'), 'unknown')
    return f"<tr><td><strong>Part {index}</strong><br><span class='muted'>{_e(start_label)}</span><details><summary>raw ID</summary><span class='muted'>{_e(raw_id)}</span></details></td><td>{_e(capture_status)}<br><span class='muted'>{_e(_duration_label(captured))} captured · {_e(_duration_label(_seconds(part.get('scored_duration_s'))))} scored</span></td><td>{_e(_text(quality.get('signal_quality'), 'unavailable'))}</td><td>{_e(_percent(quality.get('mean_confidence')))}</td><td>{error_html}</td></tr>"


def _part_start_label(part: dict[str, Any], index: int, night_start: str | None) -> str:
    offset = _seconds(part.get("wall_start_s"), _seconds(part.get("part_offset_s"), math.nan))
    start = _parse_datetime(night_start)
    if start and math.isfinite(offset):
        from datetime import timedelta
        return (start + timedelta(seconds=offset)).astimezone().strftime("%b %d · %I:%M %p")
    return "Start unavailable"


def _stage_minutes(summary: dict[str, Any], result: dict[str, Any]) -> dict[str, float]:
    source = summary.get("estimated_stage_minutes")
    if isinstance(source, dict):
        values = {str(key).upper(): _seconds(value) for key, value in source.items()}
        return {stage: values.get(stage, 0.0) for stage in SCORED_STAGES}
    totals = {stage: 0.0 for stage in SCORED_STAGES}
    for row in _list(result.get("hypnogram")):
        stage = _canonical_stage(row.get("stage"))
        if stage in totals:
            totals[stage] += _seconds(row.get("covered_duration_s"), _seconds(row.get("duration_s"))) / 60
    return totals


def _timeline_end(result: dict[str, Any]) -> float:
    end = 0.0
    for gap in _list(result.get("gaps")):
        onset, duration = _span(gap)
        end = max(end, onset + duration)
    for row in _list(result.get("hypnogram")):
        for span in _list(row.get("wall_spans")):
            onset, duration = _span(span)
            end = max(end, onset + duration)
    return end


def _night_start(result: dict[str, Any]) -> str | None:
    for key in ("night_started_at", "nightStartedAt", "night_start", "started_at", "startedAt"):
        value = result.get(key)
        if value:
            return str(value)
    return None


def _night_end(result: dict[str, Any], start: str | None, summary: dict[str, Any]) -> str | None:
    for key in ("night_stopped_at", "nightStoppedAt", "night_ended_at", "nightEndedAt", "ended_at"):
        value = result.get(key)
        if value:
            return str(value)
    if start:
        return start
    return None


def _date_line(start: str | None, end: str | None) -> str:
    if not start:
        return "Wall-clock start unavailable"
    start_date, end_date = _parse_datetime(start), _parse_datetime(end)
    if start_date:
        start = start_date.astimezone().strftime("%b %d, %Y · %I:%M %p")
    if end_date:
        end = end_date.astimezone().strftime("%b %d, %Y · %I:%M %p %Z")
    if not end or end == start:
        return start
    return f"{start} → {end}"


def _metric(label: str, value: str) -> str:
    return f'<div class="card"><strong>{_e(value)}</strong><span>{_e(label)}</span></div>'


def _span(value: Any) -> tuple[float, float]:
    item = _dict(value)
    return max(0.0, _seconds(item.get("onset_s"))), max(0.0, _seconds(item.get("duration_s")))


def _ticks(end: float) -> list[float]:
    step = 3600.0 if end > 4 * 3600 else 1800.0 if end > 90 * 60 else 900.0
    return [value * step for value in range(int(end // step) + 1)]


def _clock(seconds: float) -> str:
    minutes = int(round(seconds / 60))
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed
    except ValueError:
        return None


def _local_clock(start: datetime, seconds: float) -> str:
    from datetime import timedelta

    return (start + timedelta(seconds=seconds)).astimezone().strftime("%H:%M")


def _canonical_stage(value: Any) -> str | None:
    return normalize_stage(value)


def _minutes(seconds: float) -> str:
    return f"{max(0.0, seconds) / 60:.1f} min"


def _duration_label(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.0f}s"
    return _minutes(seconds)


def _percent(value: Any) -> str:
    number = _seconds(value, math.nan)
    return "Unavailable" if not math.isfinite(number) else f"{number * 100:.0f}%" if number <= 1 else f"{number:.0f}%"


def _seconds(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _text(value: Any, default: str = "") -> str:
    return str(value) if value is not None and str(value).strip() else default


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)
