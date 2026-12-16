"""Daily original-publication health, carried in the existing run report."""

from __future__ import annotations

import argparse
import json
import re
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

REPORT_URL = "https://stportabalticabpmff5so.blob.core.windows.net/articles/runs/latest.json"
HISTORY_DAYS = 30
DEFAULT_ZERO_DAY_THRESHOLD = 2


def update_health(previous: Any, *, finished_at: str, trigger: str,
                  signals: int, published: int, errors: list[str]) -> dict:
    prior = previous.get("publication_health", {}) if isinstance(previous, dict) else {}
    prior = prior if isinstance(prior, dict) else {}
    today = datetime.fromisoformat(finished_at.replace("Z", "+00:00")).date()
    days = {
        key: dict(value) for key, value in prior.get("days", {}).items()
        if isinstance(key, str) and isinstance(value, dict)
        and (today - timedelta(days=HISTORY_DAYS - 1)).isoformat() <= key <= today.isoformat()
    } if isinstance(prior.get("days", {}), dict) else {}
    key = today.isoformat()
    day = days.setdefault(key, {"runs": 0, "signals": 0, "published": 0, "failures": []})
    day["runs"] += 1
    day["signals"] += signals
    day["published"] += published
    failures = set(day["failures"])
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
        if (not isinstance(day, dict) or not isinstance(day.get("failures"), list)
                or any(not isinstance(stage, str) or not re.fullmatch(r"[a-z_]{1,40}", stage)
                       for stage in day["failures"])):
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
        if any(type(day.get(k)) is not int or day[k] < 0 for k in ("runs", "signals", "published")):
            return result("Publication health is unavailable")
        if not day["runs"] or not day["signals"] or day["published"] or day.get("failures"):
            break
        streak += 1
    if streak == zero_day_threshold:
        return result(f"Zero original publications on {streak} consecutive days with selected signals")
    return result("Newsroom publication health is normal", False)


def main() -> None:
    parser = argparse.ArgumentParser(description="Check newsroom publication health")
    parser.add_argument("--zero-day-threshold", type=int, default=DEFAULT_ZERO_DAY_THRESHOLD)
    args = parser.parse_args()
    try:
        with urllib.request.urlopen(REPORT_URL, timeout=15) as response:
            document = json.loads(response.read(1024 * 1024 + 1))
        verdict = assess_health(document, now=datetime.now(timezone.utc), zero_day_threshold=args.zero_day_threshold)
    except Exception:  # noqa: BLE001 — an unreadable monitor must alert
        verdict = {"alert": True, "headline": "Publication health report could not be read"}
    print(json.dumps(verdict))


if __name__ == "__main__":
    main()
