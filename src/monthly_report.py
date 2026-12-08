"""Monthly backup report, published as a pull request.

Two parts:

* ``build_summary()`` turns the report task's output into ``backup-summary.json``,
  which every backup run uploads as an artifact. This repository is public, so the
  summary names public repositories only: private ones appear by numeric ID, which
  survives a rename and means nothing without access to the organization.
* The CLI (``python -m src.monthly_report``) runs in ``monthly-report.yml``. It reads
  the files that workflow collects from the GitHub API and writes
  ``reports/<YYYY-MM>.md``, its data sidecar ``reports/<YYYY-MM>.json`` and the pull
  request body.

Standard library only, so the monthly workflow installs nothing and needs no AWS
credentials.
"""

from __future__ import annotations

import argparse
import calendar
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

# GitHub disables scheduled workflows in a public repository after this many days
# without repository activity.
INACTIVITY_DAYS = 60

# backup.yml runs weekly on Sunday (cron '0 2 * * 0').
BACKUP_WEEKDAY = calendar.SUNDAY

FAILED_CONCLUSIONS = {"failure", "cancelled", "timed_out", "startup_failure"}

RESOLVE_HINT = "resolve an ID with `gh api repositories/<ID> --jq .full_name`"


# ---------------------------------------------------------------------------
# Summary written by each backup run
# ---------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    """Return an ISO 8601 string for a datetime (naive means UTC), else str or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        stamp: datetime = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return stamp.isoformat()
    return str(value)


def build_summary(report: dict[str, Any], generated_at: datetime) -> dict[str, Any]:
    """
    Build the public-safe summary of a backup report.

    Args:
        report: Output of ``BackupManager.get_backup_report()``
        generated_at: When the report was generated

    Returns:
        A JSON-serialisable dict. Private repositories carry ``name: None``.
    """
    repos = []
    for repo in report.get("monitored", []):
        private = bool(repo["private"])
        repos.append(
            {
                "id": int(repo["id"]),
                "name": None if private else repo["name"],
                "private": private,
                "has_backup": bool(repo["has_backup"]),
                "latest_backup": _iso(repo.get("latest_backup")),
            }
        )
    repos.sort(key=lambda r: (r["private"], r["name"] or "", r["id"]))
    return {
        "schema_version": SCHEMA_VERSION,
        "organization": report.get("organization"),
        "generated_at": _iso(generated_at),
        "total_repos": report["total_repos"],
        "repos_with_backups": report["repos_with_backups"],
        "total_backup_size": report["total_backup_size"],
        "repos": repos,
    }


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


def parse_timestamp(value: str) -> datetime:
    """Parse a GitHub API timestamp. Python 3.9's fromisoformat() rejects a trailing Z."""
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_month(month: str) -> tuple[int, int]:
    """Split ``YYYY-MM`` into (year, month), or raise ValueError."""
    parts = month.split("-")
    if (
        len(parts) != 2
        or len(parts[0]) != 4
        or len(parts[1]) != 2
        or not (parts[0].isdigit() and parts[1].isdigit())
        or not 1 <= int(parts[1]) <= 12
    ):
        raise ValueError(f"month must be YYYY-MM, got {month!r}")
    return int(parts[0]), int(parts[1])


def previous_month(today: date) -> str:
    """The calendar month before the one ``today`` falls in, as ``YYYY-MM``."""
    last = today.replace(day=1) - timedelta(days=1)
    return f"{last.year:04d}-{last.month:02d}"


def month_title(month: str) -> str:
    """``2026-12`` -> ``December 2026``."""
    year, mon = parse_month(month)
    return f"{calendar.month_name[mon]} {year}"


def last_day(month: str) -> date:
    year, mon = parse_month(month)
    return date(year, mon, calendar.monthrange(year, mon)[1])


def backup_days(month: str, until: date) -> list[date]:
    """The days in ``month``, up to and including ``until``, when a backup is scheduled."""
    year, mon = parse_month(month)
    end = min(last_day(month), until)
    day = date(year, mon, 1)
    days = []
    while day <= end:
        if day.weekday() == BACKUP_WEEKDAY:
            days.append(day)
        day += timedelta(days=1)
    return days


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def analyse_runs(runs: list[dict[str, Any]], month: str, until: date) -> dict[str, Any]:
    """
    Sort the month's backup runs and find the scheduled days with no run.

    Args:
        runs: Workflow runs as the Actions API returns them (id, event, status,
            conclusion, created_at, html_url)
        month: ``YYYY-MM``
        until: Last day to check for a missed run

    Returns:
        ``runs`` (the month's, oldest first), ``failed``, ``unfinished`` and
        ``missed_days``.
    """
    year, mon = parse_month(month)
    in_month = []
    for run in runs:
        created = parse_timestamp(run["created_at"])
        if (created.year, created.month) == (year, mon):
            in_month.append({**run, "created": created})
    in_month.sort(key=lambda r: r["created"])

    run_days = {r["created"].date() for r in in_month}
    return {
        "runs": in_month,
        "failed": [r for r in in_month if r.get("conclusion") in FAILED_CONCLUSIONS],
        "unfinished": [r for r in in_month if r.get("status") != "completed"],
        "missed_days": [d for d in backup_days(month, until) if d not in run_days],
    }


def diff_repos(previous: list[dict[str, Any]], current: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Compare two summaries' repositories by ID, so a rename is not an add plus a drop.

    Returns:
        ``added`` and ``dropped`` (repo dicts) and ``renamed`` ((old, new) name pairs,
        public repositories only).
    """
    prev = {r["id"]: r for r in previous}
    cur = {r["id"]: r for r in current}

    def order(r: dict[str, Any]) -> tuple[bool, str, int]:
        return (r["private"], r["name"] or "", r["id"])

    renamed = sorted(
        (prev[i]["name"], cur[i]["name"])
        for i in prev.keys() & cur.keys()
        if prev[i]["name"] and cur[i]["name"] and prev[i]["name"] != cur[i]["name"]
    )
    return {
        "added": sorted((cur[i] for i in cur.keys() - prev.keys()), key=order),
        "dropped": sorted((prev[i] for i in prev.keys() - cur.keys()), key=order),
        "renamed": renamed,
    }


def find_month_issue(issues: list[dict[str, Any]], month: str) -> int | None:
    """The number of the month's ``Backup Reports - <Month> <Year>`` issue, if any."""
    title = f"Backup Reports - {month_title(month)}"
    for issue in issues:
        if issue.get("pull_request") is None and issue.get("title") == title:
            return int(issue["number"])
    return None


def load_previous_snapshot(reports_dir: Path, month: str) -> dict[str, Any] | None:
    """The newest earlier ``reports/<YYYY-MM>.json`` that holds a backup summary."""
    if not reports_dir.is_dir():
        return None
    earlier = sorted(
        p for p in reports_dir.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9].json") if p.stem < month
    )
    for path in reversed(earlier):
        snapshot: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        if snapshot.get("summary"):
            return snapshot
    return None


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _repo_label(repo: dict[str, Any]) -> str:
    if repo["private"]:
        return f"private repository ID {repo['id']}"
    return f"`{repo['name']}`"


def _repo_list(repos: list[dict[str, Any]]) -> str:
    return ", ".join(_repo_label(r) for r in repos)


def _gb(size: int) -> str:
    return f"{size / (1024**3):.2f} GB"


def _run_link(run: dict[str, Any]) -> str:
    return f"[{run['created'].strftime('%Y-%m-%d %H:%M')}]({run['html_url']})"


RESULT_ICONS = {"success": "✅", "skipped": "⏭️"}


def _result(run: dict[str, Any]) -> str:
    if run.get("status") != "completed":
        return f"⏳ {run.get('status') or 'unknown'}"
    conclusion = run.get("conclusion") or "unknown"
    return f"{RESULT_ICONS.get(conclusion, '❌')} {conclusion}"


def find_problems(ctx: dict[str, Any]) -> list[str]:
    """Everything a reviewer should act on, as markdown sentences."""
    problems = []
    state = ctx["workflow_state"]
    if state != "active":
        problems.append(
            f"`backup.yml` is `{state}`, so no scheduled backups run until it is "
            "re-enabled: `gh workflow enable backup.yml`."
        )
    runs = ctx["runs"]
    if runs["missed_days"]:
        days = ", ".join(d.isoformat() for d in runs["missed_days"])
        problems.append(f"No backup ran on scheduled day(s): {days}.")
    if runs["failed"]:
        links = ", ".join(_run_link(r) for r in runs["failed"])
        problems.append(f"{len(runs['failed'])} backup run(s) did not succeed: {links}.")
    if runs["unfinished"]:
        links = ", ".join(_run_link(r) for r in runs["unfinished"])
        problems.append(
            f"{len(runs['unfinished'])} backup run(s) had not finished when this report "
            f"was written: {links}."
        )
    summary = ctx["summary"]
    if summary is None:
        problems.append(
            "No backup summary: none of this month's runs uploaded a `backup-summary` "
            "artifact, so coverage is not reported."
        )
    else:
        diff = ctx["diff"]
        if diff and diff["dropped"]:
            problems.append(
                f"{len(diff['dropped'])} repository(ies) dropped out of the backup since "
                f"the {ctx['previous']['month']} report: {_repo_list(diff['dropped'])}. "
                "Check whether each was renamed (the lists in `config.yml` match by name), "
                f"archived or deleted; {RESOLVE_HINT}."
            )
        never = [r for r in summary["repos"] if not r["has_backup"]]
        if never:
            problems.append(
                f"{len(never)} monitored repository(ies) have no backup in S3: "
                f"{_repo_list(never)}."
            )
    return problems


def render_report(ctx: dict[str, Any]) -> str:
    """The report committed as ``reports/<YYYY-MM>.md``."""
    month = ctx["month"]
    problems = ctx["problems"]
    lines = [f"# Backup report: {month_title(month)}", ""]
    generated = ctx["generated_at"].strftime("%Y-%m-%d %H:%M UTC")
    by = f" by [Monthly Backup Report]({ctx['run_url']})" if ctx["run_url"] else ""
    lines += [f"Generated {generated}{by}.", ""]

    if problems:
        lines += [f"**Status: ⚠️ {len(problems)} problem(s)**", "", "## Problems", ""]
        lines += [f"- {p}" for p in problems]
    else:
        lines += ["**Status: ✅ no problems found**"]
    lines.append("")

    lines += ["## Runs", ""]
    runs = ctx["runs"]["runs"]
    if runs:
        lines += ["| Started (UTC) | Trigger | Result |", "|---|---|---|"]
        lines += [f"| {_run_link(r)} | {r.get('event', '')} | {_result(r)} |" for r in runs]
    else:
        lines.append("No backup runs this month.")
    lines.append("")

    lines += ["## Coverage", ""]
    summary = ctx["summary"]
    if summary is None:
        lines += ["No backup summary is available for this month.", ""]
        return "\n".join(lines)

    source = ctx["summary_run"]
    lines += [f"From the backup summary uploaded by the {_run_link(source)} run.", ""]
    public = sum(1 for r in summary["repos"] if not r["private"])
    private = len(summary["repos"]) - public
    lines += [
        "| | |",
        "|---|---|",
        f"| Repositories monitored | {summary['total_repos']} ({public} public, {private} private) |",
        f"| With a backup in S3 | {summary['repos_with_backups']} |",
        f"| Total backup size | {_gb(summary['total_backup_size'])} |",
        "",
    ]

    previous = ctx["previous"]
    if previous is None:
        lines += ["No earlier report to compare with.", ""]
        return "\n".join(lines)

    diff = ctx["diff"]
    lines += [f"### Changes since the {previous['month']} report", ""]
    if not (diff["added"] or diff["dropped"] or diff["renamed"]):
        lines += ["None.", ""]
        return "\n".join(lines)
    if diff["added"]:
        lines.append(f"- Added: {_repo_list(diff['added'])}")
    if diff["dropped"]:
        lines.append(f"- Dropped: {_repo_list(diff['dropped'])}")
    if diff["renamed"]:
        pairs = ", ".join(f"`{old}` → `{new}`" for old, new in diff["renamed"])
        lines.append(f"- Renamed, still backed up: {pairs}")
    if any(r["private"] for r in diff["added"] + diff["dropped"]):
        lines += [
            "",
            f"Private repositories are listed by ID because this repository is public; {RESOLVE_HINT}.",
        ]
    lines.append("")
    return "\n".join(lines)


def merge_deadline(last_commit: datetime | None) -> date | None:
    if last_commit is None:
        return None
    return (last_commit + timedelta(days=INACTIVITY_DAYS)).date()


def render_pr_body(ctx: dict[str, Any]) -> str:
    """The body of the monthly pull request."""
    month = ctx["month"]
    problems = ctx["problems"]
    status = f"⚠️ {len(problems)} problem(s)" if problems else "✅ no problems found"
    lines = [
        f"Backup report for **{month_title(month)}**: {status}.",
        "",
        f"Adds `reports/{month}.md` and its data sidecar `reports/{month}.json`.",
        "",
    ]
    if problems:
        lines += [f"- {p}" for p in problems]
        lines.append("")

    last_commit = ctx["last_commit"]
    deadline = merge_deadline(last_commit)
    why = (
        "GitHub disables scheduled workflows in a public repository after "
        f"{INACTIVITY_DAYS} days without activity. Merging this PR adds a commit to "
        "`main`, which keeps the weekly backup and this report running; leaving it "
        "open does not."
    )
    if deadline is None:
        lines += [f"**Merge this soon.** {why}", ""]
    elif deadline <= ctx["today"]:
        lines += [
            f"**Merge this now.** The last commit on `main` was on "
            f"{last_commit.date().isoformat()}, more than {INACTIVITY_DAYS} days ago. {why} "
            "Check that both workflows are still enabled.",
            "",
        ]
    else:
        lines += [
            f"**Merge by {deadline.isoformat()}.** The last commit on `main` was on "
            f"{last_commit.date().isoformat()}. {why}",
            "",
        ]

    if ctx["issue"] is not None:
        lines += [f"Closes #{ctx['issue']}, this month's backup run log.", ""]
    if ctx["run_url"]:
        lines += [f"Generated by [Monthly Backup Report]({ctx['run_url']}).", ""]
    return "\n".join(lines)


def build_snapshot(ctx: dict[str, Any]) -> dict[str, Any]:
    """The data sidecar committed as ``reports/<YYYY-MM>.json``."""
    source = ctx["summary_run"]
    return {
        "schema_version": SCHEMA_VERSION,
        "month": ctx["month"],
        "generated_at": _iso(ctx["generated_at"]),
        "workflow_state": ctx["workflow_state"],
        "runs": [
            {
                "id": r["id"],
                "created_at": r["created_at"],
                "event": r.get("event"),
                "status": r.get("status"),
                "conclusion": r.get("conclusion"),
            }
            for r in ctx["runs"]["runs"]
        ],
        "missed_days": [d.isoformat() for d in ctx["runs"]["missed_days"]],
        "summary_run": (
            None if source is None else {"id": source["id"], "created_at": source["created_at"]}
        ),
        "summary": ctx["summary"],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip() if path.exists() else ""


def build_context(
    month: str,
    data_dir: Path,
    reports_dir: Path,
    today: date,
    generated_at: datetime,
    run_url: str = "",
) -> dict[str, Any]:
    """
    Gather everything the report needs from the files monthly-report.yml collects.

    ``data_dir`` holds ``runs.json`` and ``workflow-state.txt`` (required), and
    optionally ``last-commit.txt``, ``issues.json``, ``summary-run-id.txt`` and
    ``summary/backup-summary.json``.
    """
    parse_month(month)
    if month > f"{today.year:04d}-{today.month:02d}":
        raise ValueError(f"cannot report on {month}: it has not started yet")

    runs_raw = json.loads((data_dir / "runs.json").read_text(encoding="utf-8"))
    until = min(last_day(month), today - timedelta(days=1))
    runs = analyse_runs(runs_raw, month, until)

    summary = None
    summary_run = None
    summary_id = _read_text(data_dir / "summary-run-id.txt")
    summary_path = data_dir / "summary" / "backup-summary.json"
    if summary_id and summary_path.exists():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary_run = next((r for r in runs["runs"] if str(r["id"]) == summary_id), None)
        if summary_run is None:
            summary = None

    previous = load_previous_snapshot(reports_dir, month)
    diff = None
    if summary is not None and previous is not None:
        diff = diff_repos(previous["summary"]["repos"], summary["repos"])

    issues_path = data_dir / "issues.json"
    issues = json.loads(issues_path.read_text(encoding="utf-8")) if issues_path.exists() else []
    last_commit_text = _read_text(data_dir / "last-commit.txt")

    ctx: dict[str, Any] = {
        "month": month,
        "today": today,
        "generated_at": generated_at,
        "run_url": run_url,
        "workflow_state": _read_text(data_dir / "workflow-state.txt") or "unknown",
        "runs": runs,
        "summary": summary,
        "summary_run": summary_run,
        "previous": previous,
        "diff": diff,
        "issue": find_month_issue(issues, month),
        "last_commit": parse_timestamp(last_commit_text) if last_commit_text else None,
    }
    ctx["problems"] = find_problems(ctx)
    return ctx


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the monthly backup report.")
    parser.add_argument("--month", default="", help="YYYY-MM (default: the previous month)")
    parser.add_argument(
        "--data-dir", type=Path, required=True, help="Files collected by the workflow"
    )
    parser.add_argument("--reports-dir", type=Path, default=Path("reports"))
    parser.add_argument("--pr-body", type=Path, required=True, help="Where to write the PR body")
    parser.add_argument("--run-url", default="", help="URL of the workflow run, for links")
    parser.add_argument("--today", default="", help="YYYY-MM-DD (default: today, UTC); for tests")
    args = parser.parse_args(argv)

    generated_at = datetime.now(timezone.utc)
    today = date.fromisoformat(args.today) if args.today else generated_at.date()
    month = args.month or previous_month(today)
    try:
        ctx = build_context(
            month, args.data_dir, args.reports_dir, today, generated_at, args.run_url
        )
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    args.reports_dir.mkdir(parents=True, exist_ok=True)
    (args.reports_dir / f"{month}.md").write_text(render_report(ctx), encoding="utf-8")
    (args.reports_dir / f"{month}.json").write_text(
        json.dumps(build_snapshot(ctx), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    args.pr_body.write_text(render_pr_body(ctx), encoding="utf-8")
    print(f"Wrote reports/{month}.md and reports/{month}.json: {len(ctx['problems'])} problem(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
