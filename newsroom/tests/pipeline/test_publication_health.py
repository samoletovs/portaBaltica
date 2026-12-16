from datetime import datetime, timezone
import json
from pathlib import Path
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


def test_monitor_cli_reports_fetch_failure(monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(publication_health.urllib.request, "urlopen", fail)
    monkeypatch.setattr("sys.argv", ["publication_health"])
    publication_health.main()
    result = json.loads(capsys.readouterr().out)
    assert result["alert"] is True
    assert "could not be read" in result["headline"]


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
