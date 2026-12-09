import io
import json
import zipfile
from datetime import datetime, timezone

import pytest

from btc_chart import flow

H = flow.HOUR


def test_size_buckets_edges():
    assert flow.size_bucket(99.99) == -1
    assert [flow.size_bucket(x) for x in (100, 999.99, 1000, 9999, 10_000, 99_999, 100_000, 999_999, 1_000_000, 50_000_000)] == [0, 0, 1, 1, 2, 2, 3, 3, 4, 4]


def test_add_trade_splits_taker_side_and_size():
    hours = {}
    flow.add_trade(hours, 5, 80_100.0, 0.5, False)      # 40 050 USD, taker BUY (buyer is not the maker)
    flow.add_trade(hours, 6, 80_100.0, 0.001, True)     # 80 USD, taker SELL, tiny: only in "all"
    flow.add_trade(hours, H + 1, 79_999.0, 20.0, True)  # 1.6M USD, taker sell, next hour
    h0, h1 = hours[0], hours[H]
    assert h0["all"] == pytest.approx([40_050.0, 80.1])
    assert h0["b"][2] == pytest.approx([40_050.0, 0.0]) and sum(sum(x) for x in h0["b"]) == pytest.approx(40_050.0)
    assert h1["b"][4] == pytest.approx([0.0, 79_999.0 * 20])


def test_aggregate_csv_skips_header_and_returns_last_id():
    csv = ["agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker",
           "100,80000.0,1.0,1,1,1000,true", "101,80010.0,2.0,2,3,2000,false", ""]
    hours, last = flow.aggregate_csv(csv)
    assert last == 101 and hours[0]["all"] == pytest.approx([160_020.0, 80_000.0])


def _zip(day_ms: int, n: int = 3) -> bytes:
    lines = ["agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker"]
    for i in range(n):
        lines.append(f"{1000 + i},80000.0,0.1,1,1,{day_ms + i * 1000},{'true' if i % 2 else 'false'}")
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("x.csv", "\n".join(lines))
    return b.getvalue()


def test_load_day_caches_the_aggregate_not_the_raw_file(tmp_path):
    calls = []

    def fetch(day):
        calls.append(day)
        return _zip(int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000))

    d = flow.load_day("2026-11-08", tmp_path, fetch)
    assert d["last_id"] == 1002 and len(d["hours"]) == 1
    assert flow.load_day("2026-11-08", tmp_path, fetch)["last_id"] == 1002 and calls == ["2026-11-08"]   # second call hits the cache
    assert flow.load_day("2026-11-09", tmp_path, lambda day: None) is None                                # not published yet


def test_catch_up_pages_by_id_stops_at_now_and_resumes_from_the_cursor():
    now = 10_000_000
    data = [{"a": i, "p": "80000.0", "q": "0.01", "T": 1_000_000 + i * 1000, "m": bool(i % 2)} for i in range(2500)]
    seen = []

    def rest(from_id):
        seen.append(from_id)
        return data[from_id:from_id + 1000]

    live = {"hours": {}, "cursor": 0}
    t = [0.0]
    flow.catch_up(live, 0, now, 30.0, rest, sleep=lambda s: None, clock=lambda: t[0])
    assert seen == [0, 1000, 2000] and live["cursor"] == 2500        # the short last page ends the loop
    total = sum(h["all"][0] + h["all"][1] for h in live["hours"].values())
    assert total == pytest.approx(2500 * 800.0)

    seen.clear()
    ticks = iter([0.0, 0.0, 99.0, 99.0])                              # budget exhausted after the first call
    live2 = {"hours": {}, "cursor": 0}
    flow.catch_up(live2, 0, now, 5.0, rest, sleep=lambda s: None, clock=lambda: next(ticks))
    assert seen == [0] and live2["cursor"] == 1000                    # a later build continues from here
    flow.catch_up(live2, 0, now, 30.0, rest, sleep=lambda s: None, clock=lambda: t[0])
    assert live2["cursor"] == 2500


def _hours(n=48, start=0):
    out = {}
    for i in range(n):
        h = flow._hour()
        h["all"] = [100.0 + i, 90.0]
        for b in range(5):
            h["b"][b] = [10.0 * (b + 1) * (i % 3 + 1), 5.0 * (b + 1)]
        out[start + i * H] = h
    return out


def test_build_payload_has_raw_hourly_cumulative_for_the_three_big_buckets():
    now = 47 * H + 1000
    p = flow.build_payload(_hours(), now, days=2)
    assert len(p["t"]) == 48 and p["labels"] == ["$10k – $100k", "$100k – $1M", "$1M +"] and set(p["series"]) == set(p["labels"])
    s = p["series"]["$10k – $100k"]
    assert s[0] == pytest.approx(round((10.0 * 3 * 1 - 5.0 * 3) / 1e6, 3), abs=1e-3) and s[-1] > s[0]     # cumulative USD millions, not normalised
    assert flow.build_payload({}, now) == {}


def test_collect_merges_archive_and_live_and_archive_wins(tmp_path):
    now = int(datetime(2026, 11, 10, 6, tzinfo=timezone.utc).timestamp() * 1000)

    def fetch(day):
        ms = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
        lines = ["agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker"]
        for h in range(24):
            lines.append(f"{5000 + h},80000.0,1.0,1,1,{ms + h * H + 5},false")
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            z.writestr("x.csv", "\n".join(lines))
        return b.getvalue()

    day_start = int(datetime(2026, 11, 9, tzinfo=timezone.utc).timestamp() * 1000)
    live_rows = [{"a": 6000 + i, "p": "80000.0", "q": "1.0", "T": day_start + H + i * 600_000, "m": False} for i in range(6)]   # today 00:00-ish
    p = flow.collect(tmp_path, now, 10.0, days=2, fetch=fetch, rest=lambda fid: live_rows if fid == 5000 + 23 + 1 else [], sleep=lambda s: None)
    assert p and p["t"][-1] <= now
    assert json.loads((tmp_path / "flow" / "live.json").read_text())["cursor"] == 6006


def test_spot_archive_rows_use_microseconds_and_capitalised_booleans():
    csv = ["agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker,is_best_match",
           "1,80000.0,1.0,1,1,1700000000123456,True,True", "2,80000.0,2.0,2,2,1700000000999999,False,True"]
    hours, last = flow.aggregate_csv(csv)
    assert last == 2 and list(hours) == [1_700_000_000_123 - 1_700_000_000_123 % H]
    assert hours[1_699_999_200_000]["all"] == pytest.approx([160_000.0, 80_000.0])      # False = taker buy, True = taker sell


def test_collect_keeps_each_market_in_its_own_cache_and_skips_downloads_past_the_budget(tmp_path):
    now = int(datetime(2026, 11, 10, 6, tzinfo=timezone.utc).timestamp() * 1000)
    got = []

    def fetch(day):
        got.append(day)
        ms = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
        lines = ["agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker"]
        lines += [f"{5000 + h},80000.0,1.0,1,1,{(ms + h * H + 5) * 1000},false" for h in range(24)]
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            z.writestr("x.csv", "\n".join(lines))
        return b.getvalue()

    ticks = iter([0.0, 0.0, 99.0, 99.0, 99.0, 99.0])           # the first download fits the budget, the older ones do not
    p = flow.collect(tmp_path, now, 1.0, days=3, market="spot", fetch=fetch, rest=lambda fid: [], sleep=lambda s: None,
                     clock=lambda: next(ticks, 99.0), archive_budget_sec=5.0)
    assert got == ["2026-11-09"] and (tmp_path / "flow_spot" / "2026-11-09.json").exists() and not (tmp_path / "flow").exists()
    assert len(p["t"]) == 24                                     # the one downloaded day is enough to draw


def test_catch_up_starts_after_the_archive_even_when_the_saved_cursor_is_older():
    seen = []
    live = {"hours": {}, "cursor": 10}
    flow.catch_up(live, 5000, 10_000_000, 5.0, lambda fid: seen.append(fid) or [], sleep=lambda s: None)
    assert seen == [5000]


def test_catch_up_keeps_progress_when_the_api_errors_midway():
    from btc_chart import sources

    n = []

    def rest(fid):
        n.append(fid)
        if len(n) == 2:
            raise sources.SourceError("HTTP 429")
        return [{"a": fid + i, "p": "80000.0", "q": "0.01", "T": 1_000_000 + i, "m": False} for i in range(1000)]

    live = {"hours": {}, "cursor": 0}
    flow.catch_up(live, 0, 10**12, 30.0, rest, sleep=lambda s: None)
    assert live["cursor"] == 1000 and live["hours"]


def test_one_failing_archive_day_does_not_blank_the_chart(tmp_path):
    now = int(datetime(2026, 11, 10, 6, tzinfo=timezone.utc).timestamp() * 1000)

    def fetch(day):
        if day == "2026-11-08":
            raise TimeoutError("slow archive")
        if day == "2026-11-07":
            return b"not a zip"
        ms = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
        lines = ["agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker"]
        lines += [f"{5000 + h},80000.0,1.0,1,1,{ms + h * H + 5},false" for h in range(24)]
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            z.writestr("x.csv", "\n".join(lines))
        return b.getvalue()

    p = flow.collect(tmp_path, now, 1.0, days=4, fetch=fetch, rest=lambda fid: [], sleep=lambda s: None)
    assert len(p["t"]) >= 24    # the good days are still drawn
