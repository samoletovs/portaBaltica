from datetime import datetime, timezone
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from newsroom.pipeline import publication_health
from newsroom.pipeline.publication_health import assess_health
from newsroom.pipeline.run import RunReport
from newsroom.pipeline.runreport import build_run_report


def report(day, *, previous=None, signals=0, published=False, errors=(), trigger="timer"):
    article = SimpleNamespace(id="original", tier="A")
    generated = [SimpleNamespace(article=article, publishable=True)] if published else []
    run = RunReport(
        series=[object()], signals=[object()] * signals, generated=generated,
        errors=list(errors), ranking=SimpleNamespace(selected=[object()] * signals),
    )
    return build_run_report(
        run, trigger=trigger, previous=previous,
        finished_at=f"2026-12-{day:02d}T12:00:00Z",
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


def test_missing_day_does_not_count_as_an_unexpected_zero():
    first = report(9, signals=1)
    second = report(11, previous=first, signals=1)
    today = report(12, previous=second)
    assert verdict(today, 12)["alert"] is False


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


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"BLOB_ACCOUNT_URL": "https://primary.blob.core.windows.net/",
          "NEWSROOM_STORAGE_ACCOUNT_URL": "https://old.blob.core.windows.net",
          "NEWSROOM_CONTAINER_ARTICLES": "news"},
         "https://primary.blob.core.windows.net/news/runs/latest.json"),
        ({"NEWSROOM_STORAGE_ACCOUNT_URL": "https://fallback.blob.core.windows.net"},
         "https://fallback.blob.core.windows.net/articles/runs/latest.json"),
    ],
)
def test_workflow_fetch_uses_live_settings_and_authenticated_blob(tmp_path, settings, expected):
    root = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load((root / ".github/workflows/publication-alert.yml").read_text())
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
    env = dict(os.environ, PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
               PYTHONPATH=str(root), EXPECTED_URL=expected,
               FAKE_SETTINGS=json.dumps([{"name": k, "value": v} for k, v in settings.items()]))
    result = subprocess.run(["bash", "-e", "-c", script], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "report.json").read_text()) == {}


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
