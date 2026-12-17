"""Daily original-publication health, carried in the existing run report."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HISTORY_DAYS = 30
DEFAULT_ZERO_DAY_THRESHOLD = 2


def _valid_day(day: Any) -> bool:
    return (
        isinstance(day, dict)
        and all(type(day.get(k)) is int and day[k] >= 0 for k in ("runs", "signals", "published"))
        and isinstance(day.get("failures"), list)
        and all(isinstance(s, str) and re.fullmatch(r"[a-z_]{1,40}", s) for s in day["failures"])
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
    key = today.isoformat()
    day = days.setdefault(key, {"runs": 0, "signals": 0, "published": 0, "failures": []})
    day["runs"] += 1
    day["signals"] += signals
    day["published"] += published
    failures = set(day["failures"])
    if corrupt:
        failures.add("health_history")
    for error in errors:
        stage = str(error).split(":", 1)[0].split(" ", 1)[0]
        failures.add(stage if re.fullmatch(r"[a-z_]{1,40}", stage) else "run")
    day["failures"] = sorted(failures)
    return {
        "days": days,
        "last_timer_at": finished_at if trigger == "timer" else prior.get("last_timer_at"),
    }


def assess_health(document: Any, *, now: datetime, zero_day_threshold: int = DEFAULT_ZERO_DAY_THRESHOLD) -> dict:
    if not 1 <= zero_day_threshold < HISTORY_DAYS:
        raise ValueError(f"zero-day threshold must be between 1 and {HISTORY_DAYS - 1}")

    def result(headline: str, alert: bool = True) -> dict:
        return {"alert": alert, "headline": headline}

    health = document.get("publication_health") if isinstance(document, dict) else None
    if not isinstance(health, dict) or not isinstance(health.get("days"), dict):
        return result("Publication health is unavailable")
    days = health["days"]
    for offset in range(2):
        date = (now.date() - timedelta(days=offset)).isoformat()
        day = days.get(date)
        if day is None:
            continue
        if not _valid_day(day):
            return result("Publication health is unavailable")
        if day["failures"]:
            return result(f"Newsroom run failed: {', '.join(day['failures'])}")

    try:
        timer = datetime.fromisoformat(health["last_timer_at"].replace("Z", "+00:00"))
        age = now - timer
        if timer.tzinfo is None or age < timedelta(0):
            raise ValueError("invalid timer timestamp")
    except (AttributeError, KeyError, TypeError, ValueError):
        return result("Newsroom timer timestamp is unavailable")
    if age > timedelta(hours=26):
        return result("Newsroom timer is overdue")

    streak = 0
    for offset in range(1, zero_day_threshold + 1):
        day = days.get((now.date() - timedelta(days=offset)).isoformat())
        if not isinstance(day, dict):
            break
        if not _valid_day(day):
            return result("Publication health is unavailable")
        if not day["runs"] or not day["signals"] or day["published"] or day.get("failures"):
            break
        streak += 1
    if streak == zero_day_threshold:
        return result(f"Zero original publications on {streak} consecutive days with selected signals")
    return result("Newsroom publication health is normal", False)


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
