"""Daily original-publication health, carried in the existing run report."""

from __future__ import annotations

import argparse
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HISTORY_DAYS = 30
DEFAULT_ZERO_DAY_THRESHOLD = 2
#: For a report that does not state its own ``stale_after_hours``.
DEFAULT_STALE_AFTER_HOURS = 26
#: How long after its scheduled time a run may still be in progress.
RUN_GRACE = timedelta(minutes=30)
#: The first run-report version that carries ``publication_health``.
HEALTH_REPORT_VERSION = 2
_STAGE = re.compile(r"[a-z_]{1,40}")


def _verdict(headline: str, alert: bool = True) -> dict:
    return {"alert": alert, "headline": headline}


def _stage(error: Any) -> str:
    stage = str(error).split(":", 1)[0].split(" ", 1)[0]
    return stage if _STAGE.fullmatch(stage) else "run"


def _iso_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _instant(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None


def _stale_after(document: dict) -> timedelta:
    hours = document.get("stale_after_hours")
    if type(hours) in (int, float) and 0 < hours <= 24 * 7:
        return timedelta(hours=hours)
    return timedelta(hours=DEFAULT_STALE_AFTER_HOURS)


def _cron_field(spec: str, low: int, high: int) -> set[int] | None:
    """The values of one NCRONTAB field: ``*``, numbers, ranges, steps and lists."""
    values: set[int] = set()
    for part in spec.split(","):
        base, slash, step_text = part.partition("/")
        if slash and not step_text.isdigit():
            return None
        step = int(step_text) if slash else 1
        if base == "*":
            start, end = low, high
        elif base.isdigit():
            start = int(base)
            end = high if slash else start
        else:
            first, dash, last = base.partition("-")
            if not (dash and first.isdigit() and last.isdigit()):
                return None
            start, end = int(first), int(last)
        if step < 1 or not low <= start <= end <= high:
            return None
        values.update(range(start, end + 1, step))
    return values


def _latest_scheduled_run(schedule: Any, before: datetime) -> datetime | None:
    """The latest slot of a daily UTC NCRONTAB schedule at or before ``before``.

    Only schedules that fire every day are read. For any other schedule this
    returns None, and the report's ``stale_after_hours`` is the only bound.
    """
    fields = schedule.split() if isinstance(schedule, str) else []
    if len(fields) != 6 or fields[3:] != ["*", "*", "*"]:
        return None
    seconds, minutes, hours = (_cron_field(fields[0], 0, 59), _cron_field(fields[1], 0, 59),
                               _cron_field(fields[2], 0, 23))
    if not (seconds and minutes and hours):
        return None
    before = before.astimezone(timezone.utc)
    for offset in range(2):
        day = before.date() - timedelta(days=offset)
        for hour in sorted(hours, reverse=True):
            for minute in sorted(minutes, reverse=True):
                for second in sorted(seconds, reverse=True):
                    slot = datetime(day.year, day.month, day.day, hour, minute, second,
                                    tzinfo=timezone.utc)
                    if slot <= before:
                        return slot
    return None


def _missed_run(document: dict, last_timer: datetime, now: datetime) -> dict | None:
    expected = _latest_scheduled_run(document.get("schedule"), now - RUN_GRACE)
    if expected is not None and last_timer < expected:
        return _verdict(f"Newsroom timer missed its {expected:%Y-%m-%d %H:%M} UTC run")
    return None


def _valid_day(day: Any) -> bool:
    valid = (
        isinstance(day, dict)
        and all(type(day.get(k)) is int and day[k] >= 0 for k in ("runs", "signals", "published"))
        and isinstance(day.get("failures"), list)
        and all(isinstance(s, str) and _STAGE.fullmatch(s) for s in day["failures"])
    )
    if not valid or "missed_days" not in day:
        return valid
    missed_days = day["missed_days"]
    return isinstance(missed_days, list) and all(
        isinstance(item, str) and (parsed := _iso_date(item)) is not None and parsed.isoformat() == item
        for item in missed_days
    )


def update_health(previous: Any, *, finished_at: str, trigger: str,
                  signals: int, published: int, errors: list[str]) -> dict:
    prior = previous.get("publication_health", {}) if isinstance(previous, dict) else {}
    prior = prior if isinstance(prior, dict) else {}
    today = datetime.fromisoformat(finished_at.replace("Z", "+00:00")).date()
    source = prior.get("days", {})
    corrupt = not isinstance(source, dict)
    if isinstance(previous, dict) and "publication_health" in previous:
        corrupt = corrupt or not isinstance(previous["publication_health"], dict) or "days" not in prior
    days = {}
    for key, value in source.items() if isinstance(source, dict) else ():
        if not isinstance(key, str):
            corrupt = True
        elif (today - timedelta(days=HISTORY_DAYS - 1)).isoformat() <= key <= today.isoformat():
            if _valid_day(value):
                days[key] = dict(value)
            else:
                corrupt = True

    since = _iso_date(prior.get("since"))
    if corrupt or since is None or since > today:
        since = today
    missed_days = []
    start = max(since, today - timedelta(days=HISTORY_DAYS - 1))
    for offset in range((today - start).days):
        completed_day = (start + timedelta(days=offset)).isoformat()
        entry = days.get(completed_day)
        if entry is None or not entry["runs"]:
            missed_days.append(completed_day)

    key = today.isoformat()
    day = days.setdefault(key, {"runs": 0, "signals": 0, "published": 0, "failures": []})
    day["runs"] += 1
    day["signals"] += signals
    day["published"] += published
    if missed_days:
        day["missed_days"] = sorted(set(day.get("missed_days", ())) | set(missed_days))
    failures = set(day["failures"])
    if corrupt:
        failures.add("health_history")
    failures.update(_stage(error) for error in errors)
    day["failures"] = sorted(failures)
    # The first report with health follows one without it. Carry that report's
    # timer completion so a manual run then does not hide the timer's state.
    legacy_timer = None
    if isinstance(previous, dict) and "publication_health" not in previous \
            and previous.get("trigger") == "timer":
        legacy_timer = previous.get("finished_at")
    return {
        "since": since.isoformat(),
        "days": days,
        "last_timer_at": finished_at if trigger == "timer"
        else prior.get("last_timer_at") or legacy_timer,
    }


def record_failure(health: Any, *, day: str, stage: str) -> dict:
    """Add a report-writing failure to the daily aggregate without counting a run."""
    data = health if isinstance(health, dict) else {}
    source_days = data.get("days")
    days = dict(source_days) if isinstance(source_days, dict) else {}
    existing = days.get(day)
    if _valid_day(existing):
        entry = dict(existing)
    else:
        entry = {"runs": 0, "signals": 0, "published": 0, "failures": []}
        if existing is not None:
            entry["failures"].append("health_history")
    entry["failures"] = sorted(set(entry["failures"]) | {stage})
    days[day] = entry

    day_date = _iso_date(day)
    since = _iso_date(data.get("since"))
    if day_date is None:
        raise ValueError(f"invalid health day: {day}")
    if since is None or since > day_date:
        since = day_date
    return {**data, "since": since.isoformat(), "days": days}


def _assess_legacy(document: dict, *, now: datetime, stale_after: timedelta) -> dict:
    """A report from before publication health: judge its errors and age only."""
    errors = document.get("errors", [])
    if not isinstance(errors, list):
        return _verdict("Publication health is unavailable")
    if errors:
        return _verdict(f"Newsroom run failed: {', '.join(sorted({_stage(e) for e in errors}))}")
    finished = _instant(document.get("finished_at"))
    if finished is None or finished > now:
        return _verdict("Newsroom run time is unavailable")
    if document.get("trigger") == "timer" and (missed := _missed_run(document, finished, now)):
        return missed
    if now - finished > stale_after:
        return _verdict("Newsroom run is overdue")
    return _verdict("Newsroom run is current; publication history starts with the next run", False)


def assess_health(document: Any, *, now: datetime, zero_day_threshold: int = DEFAULT_ZERO_DAY_THRESHOLD) -> dict:
    if not 1 <= zero_day_threshold < HISTORY_DAYS:
        raise ValueError(f"zero-day threshold must be between 1 and {HISTORY_DAYS - 1}")
    if not isinstance(document, dict):
        return _verdict("Publication health is unavailable")
    stale_after = _stale_after(document)
    version = document.get("version")
    if "publication_health" not in document and type(version) is int \
            and version < HEALTH_REPORT_VERSION:
        return _assess_legacy(document, now=now, stale_after=stale_after)

    health = document.get("publication_health")
    if not isinstance(health, dict) or not isinstance(health.get("days"), dict):
        return _verdict("Publication health is unavailable")
    days = health["days"]
    today = now.date()
    for offset in range(2):
        day = days.get((today - timedelta(days=offset)).isoformat())
        if day is None:
            continue
        if not _valid_day(day):
            return _verdict("Publication health is unavailable")
        if day["failures"]:
            return _verdict(f"Newsroom run failed: {', '.join(day['failures'])}")

    timer = _instant(health.get("last_timer_at"))
    if timer is None or timer > now:
        return _verdict("Newsroom timer timestamp is unavailable")
    if missed := _missed_run(document, timer, now):
        return missed
    if now - timer > stale_after:
        return _verdict("Newsroom timer is overdue")

    for offset in range(2):
        day = days.get((today - timedelta(days=offset)).isoformat())
        if day and day.get("missed_days"):
            return _verdict(f"No newsroom run recorded on {day['missed_days'][0]}")

    # Yesterday must have a report even if the schedule parser cannot identify
    # a daily slot. Missing older days are carried forward by update_health.
    yesterday = today - timedelta(days=1)
    since = _iso_date(health.get("since"))
    if since is not None and since <= yesterday:
        day = days.get(yesterday.isoformat())
        if day is None or not day["runs"]:
            return _verdict(f"No newsroom run recorded on {yesterday.isoformat()}")

    streak = 0
    for offset in range(1, zero_day_threshold + 1):
        day = days.get((today - timedelta(days=offset)).isoformat())
        if not isinstance(day, dict):
            break
        if not _valid_day(day):
            return _verdict("Publication health is unavailable")
        if not day["runs"] or not day["signals"] or day["published"] or day.get("failures"):
            break
        streak += 1
    if streak == zero_day_threshold:
        return _verdict(f"Zero original publications on {streak} consecutive days with selected signals")
    return _verdict("Newsroom publication health is normal", False)


def main() -> None:
    parser = argparse.ArgumentParser(description="Check newsroom publication health")
    parser.add_argument("--report-file", required=True, type=Path)
    parser.add_argument("--zero-day-threshold", type=int, default=DEFAULT_ZERO_DAY_THRESHOLD)
    args = parser.parse_args()
    try:
        with args.report_file.open("rb") as report:
            document = json.loads(report.read(1024 * 1024 + 1))
        verdict = assess_health(document, now=datetime.now(timezone.utc), zero_day_threshold=args.zero_day_threshold)
    except Exception:  # noqa: BLE001 — an unreadable monitor must alert
        verdict = {"alert": True, "headline": "Publication health report could not be read"}
    print(json.dumps(verdict))


if __name__ == "__main__":
    main()
