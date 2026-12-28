"""Statistics and avatar for the author page."""

import json
import re
from collections.abc import Sequence
from datetime import date, timedelta
from itertools import batched
from pathlib import Path
from typing import Any, cast

from core.addons.operations import GITHUB, SUMMARY_EVERY, kept
from core.utils.system import app_data_path
from settings import YASB_ADDONS_MIRROR

STATS_URL = f"{YASB_ADDONS_MIRROR}/stats.json"
AVATAR_EVERY = 7 * 24 * 60 * 60
_AUTHOR_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_RESERVED_NAMES: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{n}" for n in range(1, 10)}
    | {f"LPT{n}" for n in range(1, 10)}
)


def is_valid_author(author: str) -> bool:
    """Return True when author is a valid single-segment GitHub login safe for cache file paths."""
    return bool(_AUTHOR_NAME.fullmatch(author)) and author.upper() not in _RESERVED_NAMES


def _stats(data: bytes) -> dict[str, Any]:
    stats = json.loads(data)
    if not isinstance(stats, dict):
        raise ValueError("stats payload must be a JSON object")
    stats_obj = cast(dict[str, Any], stats)
    updated: object = stats_obj.get("updated")
    addons: object = stats_obj.get("addons")
    if not isinstance(updated, str) or len(updated) < 10:
        raise ValueError("stats payload missing ISO date string 'updated'")
    date.fromisoformat(updated[:10])
    if not isinstance(addons, dict):
        raise ValueError("stats payload missing object 'addons'")
    return {"updated": updated, "addons": cast(dict[str, Any], addons)}


def statistics() -> dict[str, Any]:
    return kept(STATS_URL, "addons/stats.json", SUMMARY_EVERY, _stats)


def avatar(author: str) -> Path:
    if not is_valid_author(author):
        raise ValueError(f"invalid author name: {author!r}")
    file = f"addons/avatars/{author}.png"
    kept(f"{GITHUB}{author}.png?size=168", file, AVATAR_EVERY, bytes)
    return app_data_path(file)


def _count_days(counts: list[dict[str, Any]], last: date, number: int) -> list[dict[str, Any]]:
    days: list[dict[str, Any]] = []
    for ago in reversed(range(number)):
        when = str(last - timedelta(ago))
        found = [addon["days"][when] for addon in counts if when in addon["days"]]
        days.append(_add_up(when, found))
    return days


def _count_weeks(counts: list[dict[str, Any]], last: date, number: int) -> list[dict[str, Any]]:
    return [_add_up(week[-1]["date"], week) for week in batched(_count_days(counts, last, 7 * number), 7)]


def _add_up(when: str, days: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {
        "date": when,
        "installs": sum(day["installs"] for day in days),
        "updates": sum(day["updates"] for day in days),
    }


def _rank_addons(counts: dict[str, dict[str, Any]], today: date) -> dict[str, int]:
    months = {
        addon_id: sum(day["installs"] for day in _count_days([found], today, 30)) for addon_id, found in counts.items()
    }
    popular = sorted(months, key=months.__getitem__, reverse=True)
    return {addon_id: place for place, addon_id in enumerate(popular, 1) if months[addon_id]}


def _build_row(addon: dict[str, Any], counts: dict[str, Any], place: int, today: date) -> dict[str, Any]:
    # Skip today, it isn't over yet
    trend = _count_days([counts], today - timedelta(1), 14)
    downloads = [day["installs"] + day["updates"] for day in trend]
    return {
        **addon,
        "installs": counts["installs"],
        "updates": counts["updates"],
        "place": place,
        "trend": trend,
        "falling": sum(downloads[7:]) < sum(downloads[:7]),
    }


def author_statistics(author: str, addons: list[dict[str, Any]], stats: dict[str, Any]) -> dict[str, Any]:
    today = date.fromisoformat(stats["updated"][:10])
    unused: dict[str, Any] = {"installs": 0, "updates": 0, "days": {}}
    counts = {addon["id"]: stats["addons"].get(addon["id"], unused) for addon in addons}
    places = _rank_addons(counts, today)
    own = [addon for addon in addons if addon["author"] == author]
    own_counts = [counts[addon["id"]] for addon in own]
    days = _count_days(own_counts, today, 30)
    return {
        "installs": sum(found["installs"] for found in own_counts),
        "updates": sum(found["updates"] for found in own_counts),
        "week": sum(day["installs"] for day in days[-7:]),
        "month": sum(day["installs"] for day in days),
        "addons": [_build_row(addon, counts[addon["id"]], places.get(addon["id"], 0), today) for addon in own],
        "days": days,
        "weeks": _count_weeks(own_counts, today, 13),
    }
