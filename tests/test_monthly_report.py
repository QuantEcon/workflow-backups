"""Unit tests for the monthly backup report."""

import json
from datetime import date, datetime, timezone

import pytest

from src.monthly_report import (
    analyse_runs,
    backup_days,
    build_summary,
    diff_repos,
    find_month_issue,
    load_previous_snapshot,
    main,
    parse_month,
    parse_timestamp,
    previous_month,
)

PRIVATE_NAME = "secret-private-repo"


def _report():
    return {
        "organization": "QuantEcon",
        "total_repos": 3,
        "repos_with_backups": 2,
        "total_backup_size": 3 * 1024**3,
        "monitored": [
            {
                "id": 30,
                "name": "lecture-python.myst",
                "private": False,
                "has_backup": True,
                "latest_backup": datetime(2026, 12, 27, 2, 30),
            },
            {
                "id": 20,
                "name": PRIVATE_NAME,
                "private": True,
                "has_backup": True,
                "latest_backup": None,
            },
            {
                "id": 10,
                "name": "action-new",
                "private": False,
                "has_backup": False,
                "latest_backup": None,
            },
        ],
    }


def _run(run_id, created_at, conclusion="success", status="completed", event="schedule"):
    return {
        "id": run_id,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "created_at": created_at,
        "html_url": f"https://github.com/QuantEcon/workflow-backups/actions/runs/{run_id}",
    }


class TestBuildSummary:
    def test_private_names_are_dropped(self):
        summary = build_summary(_report(), datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc))
        assert PRIVATE_NAME not in json.dumps(summary)
        private = [r for r in summary["repos"] if r["private"]]
        assert private == [
            {"id": 20, "name": None, "private": True, "has_backup": True, "latest_backup": None}
        ]

    def test_public_first_sorted_by_name_with_iso_dates(self):
        summary = build_summary(_report(), datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc))
        assert [r["name"] for r in summary["repos"]] == ["action-new", "lecture-python.myst", None]
        assert summary["repos"][1]["latest_backup"] == "2026-12-27T02:30:00+00:00"
        assert summary["generated_at"] == "2026-12-27T03:00:00+00:00"
        assert summary["schema_version"] == 1
        assert summary["total_backup_size"] == 3 * 1024**3


class TestDates:
    def test_parse_month(self):
        assert parse_month("2026-12") == (2026, 12)

    @pytest.mark.parametrize("bad", ["2026-13", "2026-1", "26-12", "2026/12", "december", ""])
    def test_parse_month_rejects(self, bad):
        with pytest.raises(ValueError):
            parse_month(bad)

    def test_previous_month_wraps_the_year(self):
        assert previous_month(date(2027, 1, 1)) == "2026-12"
        assert previous_month(date(2026, 12, 31)) == "2026-11"

    def test_backup_days_are_sundays(self):
        assert backup_days("2026-12", date(2026, 12, 31)) == [
            date(2026, 12, 6),
            date(2026, 12, 13),
            date(2026, 12, 20),
            date(2026, 12, 27),
        ]

    def test_backup_days_stop_at_until(self):
        assert backup_days("2026-12", date(2026, 12, 13)) == [date(2026, 12, 6), date(2026, 12, 13)]

    def test_parse_timestamp_accepts_z(self):
        assert parse_timestamp("2026-12-13T02:41:00Z") == datetime(
            2026, 12, 13, 2, 41, tzinfo=timezone.utc
        )


class TestAnalyseRuns:
    def test_missed_failed_and_unfinished(self):
        runs = [
            _run(3, "2026-12-27T02:40:00Z", conclusion=None, status="in_progress"),
            _run(1, "2026-12-13T02:41:00Z"),
            _run(2, "2026-12-20T02:39:00Z", conclusion="failure"),
            _run(9, "2026-11-29T02:39:00Z"),  # outside the month
        ]
        result = analyse_runs(runs, "2026-12", date(2026, 12, 31))
        assert [r["id"] for r in result["runs"]] == [1, 2, 3]
        assert result["missed_days"] == [date(2026, 12, 6)]
        assert [r["id"] for r in result["failed"]] == [2]
        assert [r["id"] for r in result["unfinished"]] == [3]

    def test_a_dispatch_on_the_day_counts(self):
        runs = [_run(1, "2026-12-06T09:00:00Z", event="workflow_dispatch")]
        result = analyse_runs(runs, "2026-12", date(2026, 12, 6))
        assert result["missed_days"] == []


class TestDiffRepos:
    def test_rename_is_not_an_add_and_a_drop(self):
        previous = [
            {"id": 1, "name": "QuantEcon.notes", "private": False},
            {"id": 2, "name": None, "private": True},
            {"id": 3, "name": "old-tool", "private": False},
        ]
        current = [
            {"id": 1, "name": "notes", "private": False},
            {"id": 4, "name": None, "private": True},
        ]
        diff = diff_repos(previous, current)
        assert diff["renamed"] == [("QuantEcon.notes", "notes")]
        assert [r["id"] for r in diff["added"]] == [4]
        assert [r["id"] for r in diff["dropped"]] == [3, 2]  # public first

    def test_no_changes(self):
        repos = [{"id": 1, "name": "a", "private": False}]
        assert diff_repos(repos, repos) == {"added": [], "dropped": [], "renamed": []}


class TestFindMonthIssue:
    def test_matches_title_and_skips_pull_requests(self):
        issues = [
            {"number": 30, "title": "Backup Reports - December 2026", "pull_request": {"url": "x"}},
            {"number": 19, "title": "Backup Reports - December 2026", "pull_request": None},
            {"number": 16, "title": "Backup Reports - October 2026", "pull_request": None},
        ]
        assert find_month_issue(issues, "2026-12") == 19
        assert find_month_issue(issues, "2026-11") is None


class TestLoadPreviousSnapshot:
    def test_newest_earlier_snapshot_with_a_summary(self, tmp_path):
        (tmp_path / "2026-10.json").write_text(
            json.dumps({"month": "2026-10", "summary": {"repos": []}})
        )
        (tmp_path / "2026-11.json").write_text(json.dumps({"month": "2026-11", "summary": None}))
        (tmp_path / "2027-01.json").write_text(
            json.dumps({"month": "2027-01", "summary": {"repos": []}})
        )
        (tmp_path / "notes.json").write_text("{}")
        assert load_previous_snapshot(tmp_path, "2026-12")["month"] == "2026-10"

    def test_none_when_no_reports(self, tmp_path):
        assert load_previous_snapshot(tmp_path / "missing", "2026-12") is None


def _write_data(data_dir, *, state="active", summary=True, last_commit="2026-12-08T06:49:49Z"):
    data_dir.mkdir()
    runs = [
        _run(101, "2026-12-13T02:41:00Z"),
        _run(102, "2026-12-20T02:39:00Z"),
        _run(103, "2026-12-27T02:40:00Z"),
    ]
    (data_dir / "runs.json").write_text(json.dumps(runs))
    (data_dir / "workflow-state.txt").write_text(state + "\n")
    (data_dir / "last-commit.txt").write_text(last_commit + "\n")
    issues = [{"number": 19, "title": "Backup Reports - December 2026", "pull_request": None}]
    (data_dir / "issues.json").write_text(json.dumps(issues))
    if summary:
        (data_dir / "summary-run-id.txt").write_text("103\n")
        (data_dir / "summary").mkdir()
        built = build_summary(_report(), datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc))
        (data_dir / "summary" / "backup-summary.json").write_text(json.dumps(built))
    else:
        (data_dir / "summary-run-id.txt").write_text("")


def _run_main(tmp_path, *extra):
    return main(
        [
            "--data-dir",
            str(tmp_path / "data"),
            "--reports-dir",
            str(tmp_path / "reports"),
            "--pr-body",
            str(tmp_path / "pr-body.md"),
            "--run-url",
            "https://github.com/QuantEcon/workflow-backups/actions/runs/999",
            *extra,
        ]
    )


class TestMain:
    def test_end_to_end(self, tmp_path):
        _write_data(tmp_path / "data")
        reports = tmp_path / "reports"
        reports.mkdir()
        previous_summary = {
            "repos": [
                {"id": 30, "name": "lecture-python.myst", "private": False},
                {"id": 20, "name": None, "private": True},
                {"id": 40, "name": None, "private": True},  # dropped since
            ]
        }
        (reports / "2026-11.json").write_text(
            json.dumps({"month": "2026-11", "summary": previous_summary})
        )

        assert _run_main(tmp_path, "--today", "2027-01-01") == 0

        report = (reports / "2026-12.md").read_text()
        body = (tmp_path / "pr-body.md").read_text()
        snapshot = json.loads((reports / "2026-12.json").read_text())

        assert report.startswith("# Backup report: December 2026")
        assert "Status: ⚠️ 3 problem(s)" in report
        assert "No backup ran on scheduled day(s): 2026-12-06." in report
        assert (
            "dropped out of the backup since the 2026-11 report: private repository ID 40" in report
        )
        assert "have no backup in S3: `action-new`" in report
        assert "- Added: `action-new`" in report
        assert "| Repositories monitored | 3 (2 public, 1 private) |" in report
        assert "| Total backup size | 3.00 GB |" in report

        assert "**Merge by 2027-02-06.**" in body
        assert "Closes #19" in body

        assert snapshot["month"] == "2026-12"
        assert snapshot["summary_run"] == {"id": 103, "created_at": "2026-12-27T02:40:00Z"}
        assert snapshot["missed_days"] == ["2026-12-06"]

        for text in (report, body, json.dumps(snapshot)):
            assert PRIVATE_NAME not in text

    def test_first_report_without_summary_and_disabled_workflow(self, tmp_path):
        _write_data(tmp_path / "data", state="disabled_inactivity", summary=False)
        assert _run_main(tmp_path, "--month", "2026-12", "--today", "2027-01-01") == 0
        report = (tmp_path / "reports" / "2026-12.md").read_text()
        assert "`backup.yml` is `disabled_inactivity`" in report
        assert "No backup summary is available for this month." in report
        snapshot = json.loads((tmp_path / "reports" / "2026-12.json").read_text())
        assert snapshot["summary"] is None

    def test_no_earlier_report_to_compare(self, tmp_path):
        _write_data(tmp_path / "data")
        assert _run_main(tmp_path, "--today", "2027-01-01") == 0
        report = (tmp_path / "reports" / "2026-12.md").read_text()
        assert "No earlier report to compare with." in report

    def test_deadline_already_passed(self, tmp_path):
        _write_data(tmp_path / "data", last_commit="2026-10-01T00:00:00Z")
        assert _run_main(tmp_path, "--today", "2027-01-01") == 0
        body = (tmp_path / "pr-body.md").read_text()
        assert "**Merge this now.**" in body

    @staticmethod
    def _write_all_clear(tmp_path, extra_runs=()):
        """A month with every Sunday run, every repo backed up, and no earlier report."""
        _write_data(tmp_path / "data")
        report_data = _report()
        report_data["monitored"][2]["has_backup"] = True
        built = build_summary(report_data, datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc))
        (tmp_path / "data" / "summary" / "backup-summary.json").write_text(json.dumps(built))
        runs = [_run(100, "2026-12-06T02:41:00Z")] + json.loads(
            (tmp_path / "data" / "runs.json").read_text()
        )
        (tmp_path / "data" / "runs.json").write_text(json.dumps(runs + list(extra_runs)))

    def test_all_clear(self, tmp_path):
        self._write_all_clear(tmp_path)

        assert _run_main(tmp_path, "--today", "2027-01-01") == 0
        assert (
            "**Status: ✅ no problems found**" in (tmp_path / "reports" / "2026-12.md").read_text()
        )
        assert "✅ no problems found" in (tmp_path / "pr-body.md").read_text()

    def test_unfinished_run_is_a_problem(self, tmp_path):
        """A run still going (or stuck in the queue) must not read as all clear."""
        stuck = _run(104, "2026-12-30T09:00:00Z", conclusion=None, status="queued")
        self._write_all_clear(tmp_path, extra_runs=[stuck])

        assert _run_main(tmp_path, "--today", "2027-01-01") == 0
        report = (tmp_path / "reports" / "2026-12.md").read_text()
        body = (tmp_path / "pr-body.md").read_text()
        assert "Status: ⚠️ 1 problem(s)" in report
        assert "1 backup run(s) had not finished when this report was written" in report
        assert "actions/runs/104" in body
        assert "no problems found" not in body

    def test_future_month_is_refused(self, tmp_path):
        _write_data(tmp_path / "data")
        assert _run_main(tmp_path, "--month", "2027-02", "--today", "2027-01-01") == 2

    def test_current_month_ignores_days_not_yet_reached(self, tmp_path):
        _write_data(tmp_path / "data")
        assert _run_main(tmp_path, "--month", "2026-12", "--today", "2026-12-14") == 0
        report = (tmp_path / "reports" / "2026-12.md").read_text()
        assert "2026-12-06" in report  # missed
        assert "2026-12-20" not in report.split("## Runs")[0]  # not yet due
