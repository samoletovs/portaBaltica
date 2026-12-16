from datetime import datetime, timezone
from types import SimpleNamespace

from newsroom.pipeline.publication_health import assess_health
from newsroom.pipeline.run import RunReport
from newsroom.pipeline.runreport import build_run_report


def report(day, *, previous=None, signals=0, published=False, errors=(), trigger="timer"):
    article = SimpleNamespace(id="original", tier="A")
    generated = [SimpleNamespace(article=article, publishable=True)] if published else []
    run = RunReport(
        series=[object()], signals=[object()] * signals, generated=generated,
        errors=list(errors),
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
