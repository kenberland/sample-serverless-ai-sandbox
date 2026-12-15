#!/usr/bin/env python3
# kiro-classification: public
"""Print a one-paragraph, data-only narrative of a bench run.

Reads `summary.json` (written by `python -m bench`) and `sessions.jsonl` from a run directory.
Wall-clock time, offered rate, throughput, peak concurrency and the per-phase failure breakdown
are derived from `sessions.jsonl`; latencies and harness lag are quoted from `summary.json`.
Phase latencies cover completed sessions only, as `bench/record.py` computes them.

Every timestamp in `sessions.jsonl` is milliseconds from the start of the run, so the wall-clock
time is the latest timestamp in any record.

Usage:
    uv run python scripts/narrate-bench-run.py bench-runs/<run>
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

#: Phase key in summary.json -> words used in the paragraph, in lifecycle order.
_PHASE_WORDS: tuple[tuple[str, str], ...] = (
    ("control_plane", "create call"),
    ("start", "sandbox becoming ready"),
    ("suspend", "suspend"),
    ("resume", "resume"),
    ("exec", "command"),
    ("terminate", "terminate"),
)

_TIMESTAMP_FIELDS: tuple[str, ...] = (
    "create_sent_ms",
    "create_ok_ms",
    "serving_ms",
    "suspend_sent_ms",
    "suspend_ok_ms",
    "resume_sent_ms",
    "resume_ok_ms",
    "exec_sent_ms",
    "exec_ok_ms",
    "terminate_sent_ms",
    "terminate_ok_ms",
)

_SCHEDULE_WORDS: dict[str, str] = {
    "poisson": "at random intervals (Poisson arrivals)",
    "constant": "at evenly spaced intervals",
    "burst": "in bursts",
    "ramp": "at a steadily increasing rate",
}


def _duration(ms: float, *, aggregate: bool = False) -> str:
    """A duration in words.

    Under 1 s: milliseconds (two significant figures for aggregates). From 1 s: seconds, with
    one decimal only for a single measurement under 10 s; aggregates and anything from 10 s on
    are rounded to the second. From 1 min: minutes and seconds.
    """
    if ms < 1000:
        if aggregate and ms >= 100:
            return f"{round(ms, -1):.0f} ms"
        return f"{ms:.0f} ms"
    seconds = ms / 1000
    if seconds < 10 and not aggregate:
        return f"{seconds:.1f} s"
    whole = round(seconds)
    if whole < 60:
        return f"{whole} s"
    minutes, rest = divmod(whole, 60)
    return f"{minutes} min {rest} s" if rest else f"{minutes} min"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _stamps(row: dict[str, Any]) -> list[int]:
    return [row[f] for f in _TIMESTAMP_FIELDS if row.get(f) is not None]


def _peak_concurrency(rows: list[dict[str, Any]]) -> int:
    """Most sessions alive at once, each from create sent to its last recorded timestamp."""
    events: list[tuple[int, int]] = []
    for row in rows:
        stamps = _stamps(row)
        if not stamps:
            continue
        events.append((min(stamps), 1))
        events.append((max(stamps), -1))
    # At the same millisecond, an end (-1) sorts before a start (+1).
    events.sort()
    current = peak = 0
    for _, delta in events:
        current += delta
        peak = max(peak, current)
    return peak


def _run_label(run_dir: Path) -> str:
    """The run directory's UTC timestamp (e.g. 20261216T171717Z) as 2026-12-16 17:17:17 UTC."""
    try:
        stamp = datetime.strptime(run_dir.name, "%Y%m%dT%H%M%SZ")
    except ValueError:
        return run_dir.name
    return stamp.strftime("%Y-%m-%d %H:%M:%S UTC")


def narrate(run_dir: Path) -> str:
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    rows = [
        json.loads(line)
        for line in (run_dir / "sessions.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    sentences: list[str] = []

    # Load offered.
    attempted = summary["attempted"]
    if summary["open_loop"]:
        how = _SCHEDULE_WORDS.get(summary["schedule"], f"on a {summary['schedule']} schedule")
        opening = f"The run of {_run_label(run_dir)} started {attempted} sessions {how}"
        due = sorted(r["due_ms"] for r in rows)
        if len(due) > 1 and due[-1] > due[0]:
            span_ms = due[-1] - due[0]
            # n arrivals span n-1 gaps, matching describe() in bench/cli.py.
            opening += (
                f" over {_duration(span_ms, aggregate=True)}, averaging "
                f"{(len(due) - 1) * 1000 / span_ms:.2f} sessions/s"
            )
        opening += ", each on its own schedule without waiting for earlier sessions to finish"
    else:
        opening = (
            f"The run of {_run_label(run_dir)} ran {attempted} sessions from a fixed pool of workers, each "
            f"starting a new session only after its previous one finished"
        )
    sentences.append(opening + ".")
    if summary.get("warmup_excluded"):
        sentences.append(f"The first {summary['warmup_excluded']} were excluded as warmup.")

    # Outcome and wall clock.
    completed, failed = summary["completed"], summary["failed"]
    wall_ms = max((max(s) for s in map(_stamps, rows) if s), default=0)
    outcome = f"{completed} of {completed + failed} completed"
    if failed:
        by_cause = Counter(
            (r.get("failed_phase") or "unknown", r.get("error_class") or "unknown")
            for r in rows
            if not r["ok"]
        )
        outcome += f" and {failed} failed (" + ", ".join(
            f"{n} during {phase}, {error_class}"
            for (phase, error_class), n in by_cause.most_common()
        ) + ")"
    else:
        outcome += " with no failures"
    if wall_ms:
        outcome += (
            f"; the run took {_duration(wall_ms, aggregate=True)} of wall-clock time, "
            f"{completed * 1000 / wall_ms:.2f} completed sessions/s"
        )
    outcome += f", with at most {_plural(_peak_concurrency(rows), 'session')} alive at once"
    sentences.append(outcome + ".")

    # Phase latencies.
    phases = summary.get("phase_ms", {})
    total = phases.get("total")
    if total:
        sentences.append(
            f"A completed session took {_duration(total['p50_ms'], aggregate=True)} at the "
            f"median and {_duration(total['p95_ms'], aggregate=True)} at p95 from create to "
            f"terminated (longest {_duration(total['max_ms'])})."
        )
    parts = [
        f"{words} {_duration(phases[key]['p50_ms'], aggregate=True)}"
        f" (p95 {_duration(phases[key]['p95_ms'], aggregate=True)})"
        for key, words in _PHASE_WORDS
        if key in phases
    ]
    if parts:
        sentences.append("Median by phase: " + "; ".join(parts) + ".")

    # Harness lag: how late the load generator sent each create relative to its scheduled time.
    skew = phases.get("skew")
    backlog = summary.get("backlog", {})
    if summary["open_loop"] and skew:
        kept = "stayed on schedule" if backlog.get("kept_up") else "fell behind schedule"
        sentences.append(
            f"The load generator {kept}: each create request went out a median "
            f"{skew['p50_ms']:.0f} ms after its scheduled time "
            f"(p99 {backlog.get('skew_p99_ms', 0):.0f} ms, worst {skew['max_ms']:.0f} ms)."
        )

    return " ".join(sentences)


def _arrival_histogram(rows: list[dict[str, Any]], *, target_bins: int = 15, width: int = 40) -> str:
    """Sessions per time bucket by scheduled start (`due_ms`); █ completed, ░ failed."""
    if not rows:
        return ""
    last_ms = max(r["due_ms"] for r in rows)
    # The smallest readable bucket that keeps the chart near `target_bins` rows.
    bucket_s = next(
        (s for s in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600) if last_ms / 1000 / s <= target_bins),
        600,
    )
    bucket_ms = bucket_s * 1000
    bins = int(last_ms // bucket_ms) + 1
    ok = Counter(int(r["due_ms"] // bucket_ms) for r in rows if r["ok"])
    bad = Counter(int(r["due_ms"] // bucket_ms) for r in rows if not r["ok"])
    top = max((ok[i] + bad[i] for i in range(bins)), default=1) or 1
    labels = [_clock(i * bucket_s) for i in range(bins)]
    label_width = max(len(label) for label in labels)
    lines = [
        f"Sessions started per {bucket_s} s, by scheduled start "
        f"(█ completed, ░ failed):"
    ]
    for i, label in enumerate(labels):
        n_ok, n_bad = ok[i], bad[i]
        bar = "█" * round(n_ok * width / top) + "░" * round(n_bad * width / top)
        count = f"{n_ok + n_bad}" + (f" ({n_bad} failed)" if n_bad else "")
        lines.append(f"  {label:>{label_width}} {bar} {count}")
    return "\n".join(lines)


def _clock(seconds: int) -> str:
    """Seconds from run start as m:ss."""
    minutes, rest = divmod(seconds, 60)
    return f"{minutes}:{rest:02d}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_dir", type=Path, help="A bench-runs/<timestamp> directory")
    args = parser.parse_args()
    print(narrate(args.run_dir), flush=True)
    rows = [
        json.loads(line)
        for line in (args.run_dir / "sessions.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    print("\n" + _arrival_histogram(rows), flush=True)


if __name__ == "__main__":
    main()
