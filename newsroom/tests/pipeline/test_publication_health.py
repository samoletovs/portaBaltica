from datetime import datetime, timezone
import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from newsroom.pipeline import publication_health
from newsroom.pipeline.publication_health import assess_health
from newsroom.pipeline.run import RunReport
from newsroom.pipeline.runreport import LATEST_BLOB, build_run_report


def report(day, *, previous=None, signals=0, published=False, errors=(), trigger="timer", hour=12):
    article = SimpleNamespace(id="original", tier="A")
    generated = [SimpleNamespace(article=article, publishable=True)] if published else []
    run = RunReport(
        series=[object()], signals=[object()] * signals, generated=generated,
        errors=list(errors), ranking=SimpleNamespace(selected=[object()] * signals),
    )
    return build_run_report(
        run, trigger=trigger, previous=previous,
        finished_at=f"2026-12-{day:02d}T{hour:02d}:00:00Z",
    )


def verdict(document, day, threshold=2):
    return assess_health(
        document, now=datetime(2026, 12, day, 13, tzinfo=timezone.utc),
        zero_day_threshold=threshold,
    )


def test_quiet_days_do_not_alert():
    first = report(10)
    second = report(11, previous=first)
    third = report(12, previous=second)
    assert verdict(third, 12)["alert"] is False


def test_failure_survives_later_success_on_same_day():
    failed = report(11, errors=["collect_open_data: unavailable"])
    later = report(11, previous=failed)
    result = verdict(later, 11)
    assert result["alert"] is True
    assert "collect_open_data" in result["headline"]


def test_two_completed_unexpected_zero_days_alert_and_threshold_is_configurable():
    first = report(10, signals=1)
    second = report(11, previous=first, signals=2)
    today = report(12, previous=second)
    result = verdict(today, 12)
    assert result["alert"] is True
    assert "zero" in result["headline"].lower()
    assert verdict(today, 12, threshold=3)["alert"] is False


def test_publication_or_quiet_day_breaks_the_streak():
    first = report(9, signals=1)
    quiet = report(10, previous=first)
    second = report(11, previous=quiet, signals=1)
    today = report(12, previous=second, published=True)
    assert verdict(today, 12)["alert"] is False


def test_already_published_findings_are_not_new_opportunities():
    first = report(10)
    run = RunReport(series=[object()], signals=[object()], ranking=SimpleNamespace(selected=[]))
    second = build_run_report(run, trigger="timer", previous=first, finished_at="2026-12-11T12:00:00Z")
    today = report(12, previous=second)
    assert verdict(today, 12)["alert"] is False


def test_missing_completed_day_alerts_without_counting_it_as_a_zero_day():
    first = report(9, signals=1)
    second = report(11, previous=first, signals=1)
    today = report(12, previous=second)
    result = verdict(today, 12)
    assert result["alert"] is True
    assert "2026-12-10" in result["headline"]


def test_manual_run_does_not_hide_a_stalled_timer():
    timer = report(10)
    manual = report(12, previous=timer, trigger="manual")
    result = verdict(manual, 12)
    assert result["alert"] is True
    assert "timer" in result["headline"].lower()


def test_unavailable_health_is_not_a_quiet_day():
    result = verdict({}, 12)
    assert result["alert"] is True
    assert "unavailable" in result["headline"].lower()


def test_current_report_without_health_is_unavailable():
    document = report(12)
    del document["publication_health"]
    result = verdict(document, 12)
    assert result["alert"] is True
    assert "unavailable" in result["headline"].lower()


@pytest.mark.parametrize(("legacy", "alert", "words"), [
    ({"finished_at": "2026-12-12T12:00:00Z", "errors": []}, False, "current"),
    ({"finished_at": "2026-12-12T12:00:00Z", "errors": ["generate: failed"]}, True, "generate"),
    ({"finished_at": "2026-12-10T12:00:00Z", "errors": []}, True, "overdue"),
])
def test_report_from_before_health_tracking_is_judged_on_errors_and_age(legacy, alert, words):
    result = verdict({"version": 1, "stale_after_hours": 26, **legacy}, 12)
    assert result["alert"] is alert
    assert words in result["headline"].lower()


def test_first_health_report_after_upgrade_keeps_the_timer_and_does_not_alert():
    legacy = {"version": 1, "trigger": "timer", "finished_at": "2026-12-11T14:00:00Z", "errors": []}
    manual = report(12, previous=legacy, trigger="manual")
    assert manual["publication_health"]["last_timer_at"] == "2026-12-11T14:00:00Z"
    assert verdict(manual, 12)["alert"] is False


def test_completed_day_without_a_run_alerts():
    first = report(10)
    today = report(12, previous=first, hour=1)
    result = verdict(today, 12)
    assert result["alert"] is True
    assert "2026-12-11" in result["headline"]


def test_overdue_bound_comes_from_the_report():
    document = report(12, hour=2)
    assert verdict(document, 12)["alert"] is False
    document["stale_after_hours"] = 6
    result = verdict(document, 12)
    assert result["alert"] is True
    assert "overdue" in result["headline"]


def test_missed_scheduled_run_alerts_before_the_staleness_bound():
    first = report(10, hour=17)
    document = report(11, previous=first, hour=17)
    document["schedule"] = "0 0 5,11,17 * * *"
    result = assess_health(document, now=datetime(2026, 12, 12, 16, 37, tzinfo=timezone.utc))
    assert result["alert"] is True
    assert "2026-12-12 11:00" in result["headline"]


def test_run_still_in_its_grace_window_is_not_missed():
    document = report(11, hour=14)
    assert assess_health(document, now=datetime(2026, 12, 12, 14, 20, tzinfo=timezone.utc))["alert"] is False


def test_missed_run_is_checked_on_a_report_from_before_health_tracking():
    legacy = {"version": 1, "trigger": "timer", "schedule": "0 0 14 * * *",
              "finished_at": "2026-12-11T14:03:00Z", "errors": []}
    result = assess_health(legacy, now=datetime(2026, 12, 12, 16, 37, tzinfo=timezone.utc))
    assert result["alert"] is True
    assert "2026-12-12 14:00" in result["headline"]


@pytest.mark.parametrize(("schedule", "expected"), [
    ("0 0 5,11,17 * * *", datetime(2026, 12, 12, 11, tzinfo=timezone.utc)),
    ("0 */20 9-17 * * *", datetime(2026, 12, 12, 16, 20, tzinfo=timezone.utc)),
    ("0 0 18 * * *", datetime(2026, 12, 11, 18, tzinfo=timezone.utc)),
    ("0 0 15 * * 0", None),
    ("00:05:00", None),
    ("0 0 25 * * *", None),
])
def test_only_daily_schedules_define_an_expected_run(schedule, expected):
    before = datetime(2026, 12, 12, 16, 37, tzinfo=timezone.utc)
    assert publication_health._latest_scheduled_run(schedule, before) == expected


@pytest.mark.asyncio
async def test_uncaught_run_failure_is_reported(monkeypatch):
    from newsroom import function_app

    written = []

    async def fail():
        raise RuntimeError("detector failed")

    async def write(run, *, trigger):
        written.append(build_run_report(run, trigger=trigger, finished_at="2026-12-12T12:00:00Z"))

    monkeypatch.setattr(function_app, "run_once", fail)
    monkeypatch.setattr(function_app, "write_run_report", write)
    await function_app._run_and_report("timer")
    assert len(written) == 1
    result = verdict(written[0], 12)
    assert result["alert"] is True
    assert "run" in result["headline"]


@pytest.mark.asyncio
async def test_partial_collection_failure_is_reported(monkeypatch):
    from newsroom.pipeline.collect import opendata

    async def failed(*args, **kwargs):
        raise RuntimeError("unavailable")

    async def healthy(*args, **kwargs):
        return [object()]

    monkeypatch.setattr(opendata, "collect_elering", failed)
    monkeypatch.setattr(opendata, "collect_eurostat", healthy)
    errors = []
    assert len(await opendata.collect_open_data(None, errors=errors)) == 1
    result = verdict(report(12, errors=errors), 12)
    assert result["alert"] is True
    assert "collect_elering" in result["headline"]


def test_monitor_cli_reports_missing_file(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr("sys.argv", ["publication_health", "--report-file", str(tmp_path / "missing.json")])
    publication_health.main()
    result = json.loads(capsys.readouterr().out)
    assert result["alert"] is True
    assert "could not be read" in result["headline"]


@pytest.mark.parametrize("bad_day", [
    {}, {"runs": "1", "signals": 0, "published": 0, "failures": []},
    {"runs": -1, "signals": 0, "published": 0, "failures": []},
    {"runs": True, "signals": 0, "published": 0, "failures": []},
    {"runs": 1, "signals": 0, "published": 0, "failures": [None]},
    {"runs": 1, "signals": 0, "published": 0, "failures": [["bad"]]},
])
def test_corrupt_previous_day_does_not_prevent_reporting(bad_day):
    previous = report(11)
    previous["publication_health"]["days"]["2026-12-12"] = bad_day
    result = report(12, previous=previous, errors=["generate: failed"])
    assert result["publication_health"]["days"]["2026-12-12"]["runs"] == 1
    assert "generate" in verdict(result, 12)["headline"]
    assert "health_history" in verdict(result, 12)["headline"]
    assert "2026-12-11" in result["publication_health"]["days"]


def test_corrupt_older_history_is_not_silently_reported_healthy():
    previous = report(11)
    previous["publication_health"]["days"]["2026-12-10"] = {"runs": "bad"}
    result = report(12, previous=previous)
    assert "2026-12-10" not in result["publication_health"]["days"]
    assert "health_history" in verdict(result, 12)["headline"]


@pytest.mark.parametrize("health", [None, {}, {"days": []}])
def test_corrupt_history_container_is_reported(health):
    result = report(12, previous={"publication_health": health})
    assert "health_history" in verdict(result, 12)["headline"]


def test_monitor_uses_independent_schedule_and_shared_notifier():
    root = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load((root / ".github/workflows/publication-alert.yml").read_text())
    assert workflow[True]["schedule"]
    notify = workflow["jobs"]["notify"]
    assert notify["if"] == "always()"
    assert notify["uses"] == "./.github/workflows/alert-notify.yml"
    assert "needs.check.result != 'success'" in notify["with"]["alert"]
    assert "needs.check.outputs.alert != 'false'" in notify["with"]["alert"]
    assert notify["with"]["label"] == "publication-alert"


def test_monitor_reads_the_configured_report_with_oidc_and_storage_login(tmp_path):
    root = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load((root / ".github/workflows/publication-alert.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"]["check"]
    assert job["permissions"]["id-token"] == "write"
    assert any(step.get("uses") == "azure/login@v2" for step in job["steps"])
    script = next(step["run"] for step in job["steps"] if step.get("id") == "fetch")
    az = tmp_path / "az"
    az.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:4] == ['functionapp', 'config', 'appsettings', 'list']:\n"
        "    print(os.environ['FAKE_SETTINGS'])\n"
        "elif args[:3] == ['storage', 'blob', 'download']:\n"
        "    assert args[args.index('--auth-mode') + 1] == 'login'\n"
        "    assert args[args.index('--blob-url') + 1] == os.environ['EXPECTED_URL']\n"
        "    open(args[args.index('--file') + 1], 'w').write('{}')\n"
        "else:\n"
        "    raise SystemExit(1)\n",
        encoding="utf-8",
    )
    az.chmod(0o755)
    settings_cases = [
        ({"BLOB_ACCOUNT_URL": "https://primary.blob.core.windows.net/",
          "NEWSROOM_STORAGE_ACCOUNT_URL": "https://old.blob.core.windows.net",
          "NEWSROOM_CONTAINER_ARTICLES": "news"},
         "https://primary.blob.core.windows.net/news/runs/latest.json"),
        ({"NEWSROOM_STORAGE_ACCOUNT_URL": "https://fallback.blob.core.windows.net"},
         "https://fallback.blob.core.windows.net/articles/runs/latest.json"),
    ]
    for settings, expected in settings_cases:
        env = dict(os.environ, PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
                   PYTHONPATH=str(root), EXPECTED_URL=expected,
                   FAKE_SETTINGS=json.dumps([{"name": k, "value": v} for k, v in settings.items()]))
        result = subprocess.run(
            ["bash", "-e", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        assert json.loads((tmp_path / "report.json").read_text()) == {}


def _judge_script() -> str:
    root = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load((root / ".github/workflows/publication-alert.yml").read_text(encoding="utf-8"))
    step = next(s for s in workflow["jobs"]["check"]["steps"] if s.get("id") == "judge")
    return re.search(r"<<'PY'\n(.*?)\nPY\b", step["run"], re.S).group(1)


@pytest.mark.parametrize(("headline", "accepted"), [
    ("Newsroom timer missed its 2026-12-12 11:00 UTC run", True),
    ("Newsroom run is current; publication history starts with the next run", True),
    ("Newsroom run failed: collect_open_data, generate", True),
    ("normal\nalert=false", False),
    ("alert=false", False),
    ("<b>x</b>", False),
    ("", False),
])
def test_judge_step_passes_on_only_plain_headlines(tmp_path, headline, accepted):
    (tmp_path / "verdict.json").write_text(json.dumps({"alert": True, "headline": headline}), encoding="utf-8")
    output = tmp_path / "output.txt"
    result = subprocess.run([sys.executable, "-c", _judge_script()], cwd=tmp_path,
                            env={**os.environ, "GITHUB_OUTPUT": str(output)},
                            capture_output=True, text=True)
    assert (result.returncode == 0) is accepted, result.stderr
    written = output.read_text(encoding="utf-8").splitlines() if output.exists() else []
    if accepted:
        assert written == ["alert=true", f"headline={headline}",
                           f"message=portaBaltica newsroom: {headline}."]
    else:
        assert written == []


def test_successful_report_file_is_assessed(monkeypatch, capsys, tmp_path):
    path = tmp_path / "report.json"
    path.write_text(json.dumps({}), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["publication_health", "--report-file", str(path)])
    publication_health.main()
    assert json.loads(capsys.readouterr().out)["headline"] == "Publication health is unavailable"


@pytest.mark.asyncio
async def test_concurrent_local_reports_preserve_both_outcomes(tmp_path):
    from newsroom.pipeline.publish import ArticleStore
    from newsroom.pipeline.runreport import write_run_report

    store = ArticleStore(local_dir=tmp_path, account_url="")
    await asyncio.gather(*[
        write_run_report(
            RunReport(errors=[f"{stage}: failed"]), trigger="timer", store=store,
            finished_at="2026-12-12T12:00:00Z",
        )
        for stage in ("collect_elering", "generate")
    ])
    latest = await store.read_json("runs/latest.json")
    day = latest["publication_health"]["days"]["2026-12-12"]
    assert day["runs"] == 2
    assert day["failures"] == ["collect_elering", "generate"]


@pytest.mark.asyncio
async def test_history_write_failure_is_reported_without_double_counting_the_run():
    from newsroom.pipeline.runreport import write_run_report

    class Store:
        latest = None

        async def update_json(self, name, update):
            assert name == LATEST_BLOB
            self.latest = update(self.latest)
            return self.latest

        async def put_json(self, name, payload):
            assert name == "runs/2026-12-12/120000.json"
            raise OSError("history storage unavailable")

    store = Store()
    with pytest.raises(OSError, match="history storage unavailable"):
        await write_run_report(
            RunReport(), trigger="timer", store=store,
            finished_at="2026-12-12T12:00:00Z",
        )

    day = store.latest["publication_health"]["days"]["2026-12-12"]
    assert day["runs"] == 1
    assert day["failures"] == ["report_history"]
    assert verdict(store.latest, 12)["alert"] is True
    assert "report_history" in verdict(store.latest, 12)["headline"]


@pytest.mark.asyncio
async def test_blob_conflict_reloads_and_merges_before_retry(tmp_path):
    from azure.core import MatchConditions
    from azure.core.exceptions import ResourceModifiedError
    from newsroom.pipeline.publish import ArticleStore
    from newsroom.pipeline.runreport import write_run_report

    first = report(12)
    competing = report(12, previous=first, errors=["collect_elering: failed"])

    class Blob:
        def __init__(self):
            self.value = first
            self.version = 1
            self.conflicts = 0

        def download_blob(self, name):
            assert name == "runs/latest.json"
            body = json.dumps(self.value).encode()
            return SimpleNamespace(properties=SimpleNamespace(etag=str(self.version)), readall=lambda: body)

        def upload_blob(self, *, name, data, **kwargs):
            if name != "runs/latest.json":
                return
            assert kwargs["match_condition"] == MatchConditions.IfNotModified
            if not self.conflicts:
                self.conflicts += 1
                self.value = competing
                self.version += 1
                raise ResourceModifiedError("conflict")
            assert kwargs["etag"] == str(self.version)
            self.value = json.loads(data)

    store = ArticleStore(local_dir=tmp_path, account_url="https://storage.invalid")
    blob = Blob()
    store._blob = blob
    result = await write_run_report(
        RunReport(errors=["generate: failed"]), trigger="timer", store=store,
        finished_at="2026-12-12T12:00:00Z",
    )
    day = result["publication_health"]["days"]["2026-12-12"]
    assert blob.conflicts == 1
    assert day["runs"] == 3
    assert day["failures"] == ["collect_elering", "generate"]
