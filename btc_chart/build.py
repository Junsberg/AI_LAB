"""Collect data, compute indicators, and write a self-contained ``index.html``."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import sources as src
from . import ai, context, derivs, flow, freshness
from .publish import PublishError, origin_url, publish
from .indicators import align, cumulate, ema, find_fvgs, nearest, premium_pct
from .sources import HOUR, SourceError

EMA_PERIODS = (20, 50, 100, 200)
WARMUP = 400  # extra 1H bars so EMA200 has converged by the first visible candle
FVG_FRAMES = (("4H", "4h", 4 * HOUR, 500), ("1D", "1d", 24 * HOUR, 365))
HERE = Path(__file__).parent

# key, title, colour — order is the order of the panels on the page.
CVD_PANELS = (
    ("binance_spot", "Binance 현물 CVD", "s1"),
    ("binance_fut", "Binance 선물 CVD", "s2"),
)

# Non-CVD panels: key, title, colour, subtitle, value format ("big" = 1.2M, "pct" = 0.05%).
EXTRA_PANELS = (
    ("binance_oi", "Binance 선물 미결제약정", "s5", "시점 값 · USD", "big"),
    ("cb_premium", "Coinbase 프리미엄", "s3", "Coinbase(USD) − Binance(USDT) 종가 %", "pct"),
)


def collect_extra(key: str, hours: int, now_ms: int, hour_ts: list[int], spot_bars: list[src.Candle]):
    if key == "binance_oi":
        return align(src.binance_oi(hours), hour_ts)
    if key == "cb_premium":
        cb = src.coinbase_closes(hours, now_ms)
        return premium_pct(cb, {b.t: b.close for b in spot_bars}, hour_ts)
    raise ValueError(key)


def collect_cvd(key: str, fut_bars: list[src.Candle], spot_bars: list[src.Candle]):
    if key == "binance_spot":
        return src.klines_cvd(spot_bars)
    if key == "binance_fut":
        return src.klines_cvd(fut_bars)
    raise ValueError(key)


def build(hours: int, out_path: Path, utc_offset: int, skip: set[str], fvg_per_tf: int, ai_mode: str = "off") -> dict:
    now_ms = int(time.time() * 1000)
    out_dir = out_path.parent

    # The chart is Binance USDT-M perpetual futures; spot is only used for the spot CVD and the Coinbase premium.
    bars = src.binance_klines(src.BINANCE_FUT_KLINES, "BTCUSDT", "1h", min(hours + WARMUP, 1000))
    try:   # spot only feeds the spot CVD and the premium: its outage must not stop the whole page
        spot_bars = src.binance_klines(src.BINANCE_SPOT_KLINES, "BTCUSDT", "1h", min(hours + WARMUP, 1000))
        spot_error = None
    except SourceError as e:
        spot_bars, spot_error = [], f"현물 시세 없음: {e}"
        print(f"[spot] {spot_error}", file=sys.stderr)
    closes = [b.close for b in bars]
    view = bars[-hours:]
    hour_ts = [b.t for b in view]
    emas = {str(n): ema(closes, n)[-hours:] for n in EMA_PERIODS}

    fvgs = []
    last_price = bars[-1].close
    for label, interval, tf_ms, limit in FVG_FRAMES:
        try:   # one failing timeframe only drops its own FVG zones
            candles = src.binance_klines(src.BINANCE_FUT_KLINES, "BTCUSDT", interval, limit)
        except SourceError as e:
            print(f"[fvg {label}] {e}", file=sys.stderr)
            continue
        zones = find_fvgs(candles, label, tf_ms, now_ms)
        fvgs += [z._asdict() for z in nearest(zones, last_price, fvg_per_tf)]

    panels = []
    for key, title, color in CVD_PANELS:
        error, values = None, None
        if key in skip:
            error = "건너뜀"
        elif key == "binance_spot" and spot_error:
            error = spot_error
        else:
            try:
                deltas = collect_cvd(key, bars, spot_bars)
                values = cumulate(deltas, hour_ts)
            except SourceError as e:
                error = str(e)
                print(f"[{key}] {error}", file=sys.stderr)
        panels.append(
            {"key": key, "title": title, "color": color, "values": values, "error": error}
        )

    extra = []
    for key, title, color, sub, fmt in EXTRA_PANELS:
        error, values = None, None
        if key in skip:
            error = "건너뜀"
        elif key == "cb_premium" and spot_error:
            error = spot_error
        else:
            try:
                values = collect_extra(key, hours, now_ms, hour_ts, spot_bars)
                if not any(v is not None for v in values):
                    values, error = None, "데이터 없음"
            except SourceError as e:
                error = str(e)
                print(f"[{key}] {error}", file=sys.stderr)
        extra.append(
            {"key": key, "title": title, "color": color, "sub": sub, "fmt": fmt,
             "values": values, "error": error}
        )

    tz = timezone(timedelta(hours=utc_offset))
    payload = {
        "generated": datetime.now(tz).strftime("%Y. %m. %d. %H:%M:%S"),
        "generated_ms": now_ms,
        "tz": f"UTC{utc_offset:+d}",
        "utc_offset": utc_offset,
        "candles": [[b.t, b.open, b.high, b.low, b.close] for b in view],
        "ema": emas,
        "fvg": fvgs,
        "cvd": panels,
        "extra": extra,
        "market": {},
        "market_rows": [],
        "derivs": {},
        "flow": {},
        "flow_spot": {},
        "ai": None,
        "freshness": [],
    }
    if "derivs" not in skip:   # OI candles (5 m archive) for the sub-chart
        payload["derivs"] = derivs.collect(out_dir / "cache", now_ms, skip)
    if "flow" not in skip:   # order-size CVD from Binance aggregated trades (bounded work per build)
        for market, key in (("spot", "flow_spot"), ("fut", "flow")):   # each market on its own: one failing never blocks the other
            try:
                payload[key] = flow.collect(out_dir / "cache", now_ms, market=market, archive_budget_sec=300.0)
            except Exception as e:   # a failing source must never break the chart build
                print(f"[flow:{market}] {type(e).__name__}: {str(e)[:150]}", file=sys.stderr)
    if "context" not in skip:
        payload["market"] = context.collect(skip)   # a failing free API only blanks its own group
        payload["market_rows"] = context.display_rows(payload["market"])
    payload["freshness"] = freshness.assess(payload, now_ms)   # per-source "final as of" for the page chip and the AI fact sheet
    if ai_mode == "compare":   # one-off: same facts at several effort levels, report in out/ai_compare.md
        ai.compare(payload, out_dir)
    elif ai_mode != "off":
        info = ai.run(payload, out_dir, mode=ai_mode, now_ms=now_ms)
        if info:   # the page shows the reports only: internal status text (key path, SDK errors) and spend stay local
            payload["ai"] = {k: v for k, v in info.items() if k != "status"}
            for j in payload["ai"].values():
                if isinstance(j, dict):
                    j.pop("last_cost_usd", None)
    html = (HERE / "template.html").read_text(encoding="utf-8")
    # every "<" is escaped so injected text can never close the <script> block or open a comment inside it.
    data = json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c")
    echarts_js = (HERE / "vendor" / "echarts.min.js").read_text(encoding="utf-8")
    html = html.replace("/*__ECHARTS__*/", echarts_js).replace("/*__DATA__*/null", data)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html, encoding="utf-8")
    return payload


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="btc_chart", description="Personal BTC chart builder")
    ap.add_argument("--hours", type=int, default=72, help="visible 1H candles (default 72)")
    ap.add_argument("--out", type=Path, default=HERE / "out" / "index.html")
    ap.add_argument("--utc-offset", type=int, default=9, help="label timezone (default KST +9)")
    ap.add_argument("--skip", default="", help="comma list of panel keys to skip, e.g. cb_premium,context")
    ap.add_argument("--fvg-per-tf", type=int, default=6, help="FVG zones kept per timeframe")
    ap.add_argument(
        "--publish", action="store_true", help="push the built page to the gh-pages branch"
    )
    ap.add_argument(
        "--ai", choices=["auto", "off", "force", "compare"], default="auto",
        help="Claude market commentary via the Batches API (needs an API key; auto = when due, force = now, compare = effort comparison report)",
    )
    args = ap.parse_args(argv)

    payload = build(
        args.hours,
        args.out,
        args.utc_offset,
        {k for k in args.skip.split(",") if k},
        args.fvg_per_tf,
        args.ai,
    )
    missing = [p["key"] for p in payload["cvd"] + payload["extra"] if p["values"] is None]
    print(f"wrote {args.out}" + (f" (no data: {', '.join(missing)})" if missing else ""))
    if args.publish:
        try:
            publish(args.out, args.out.parent / "pages", origin_url(HERE.parent))
        except PublishError as e:
            sys.exit(f"publish failed: {e}")
        print("published to gh-pages")


if __name__ == "__main__":
    main()
