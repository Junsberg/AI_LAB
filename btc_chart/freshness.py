"""How old is each data source on the page? One list, used by the AI fact sheet (stale data is left out) and by the page chip."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

HOUR = 3_600_000
DAY = 24 * HOUR


def _day_end(day: str) -> int | None:
    """A daily metric labelled with a UTC date is complete at the end of that date."""
    try:
        return int(datetime.strptime(day[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000) + DAY
    except ValueError:
        return None


def assess(payload: dict[str, Any], now_ms: int) -> list[dict[str, Any]]:
    """[{key, label, asof_ms, max_age_ms, stale}] for the sources that are cached or published daily.

    Live sources (candles, klines CVD, funding, long/short, sentiment) are fetched in this very build, so a failure
    shows as missing data instead; they are not listed. ``asof_ms`` is when the newest value became final.
    """
    rows: list[dict[str, Any]] = []

    def add(key: str, label: str, asof: int | None, max_age: int) -> None:
        if asof is not None:
            rows.append({"key": key, "label": label, "asof_ms": asof, "max_age_ms": max_age, "stale": now_ms - asof > max_age})

    oi = (payload.get("derivs") or {}).get("oi") or {}
    if oi.get("15m"):
        add("oi", "미결제약정(OI)", oi["15m"][-1][0] + 15 * 60_000, 90 * 60_000)
    for key, label in (("flow_spot", "주문 크기별 CVD · 현물"), ("flow", "주문 크기별 CVD · 선물")):
        f = payload.get(key) or {}
        if f.get("t"):
            add(key, label, f["t"][-1] + HOUR, 3 * HOUR)
    stable = (payload.get("derivs") or {}).get("stable") or []
    if stable:
        add("stable", "스테이블 공급", stable[-1][0] + DAY, 48 * HOUR)
    oc = (payload.get("market") or {}).get("onchain") or {}
    if oc.get("as_of"):
        add("onchain", "온체인", _day_end(oc["as_of"]), 36 * HOUR)
    return rows


def stale_keys(rows: list[dict[str, Any]]) -> set[str]:
    return {r["key"] for r in rows if r["stale"]}
