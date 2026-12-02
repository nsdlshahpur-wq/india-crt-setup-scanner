"""Multi-timeframe CRT scanner using the user's approved CRT -> Entry map.

Monthly->Daily, Weekly->4H, Daily->30M, 4H->5M, 1H->5M.
CRT is evaluated on completed higher-timeframe candles. CISD and the
post-CISD FVG retest are both evaluated on the mapped entry timeframe.
Read-only: this module never places broker orders.
"""
from __future__ import annotations

from typing import Any
import pandas as pd
import yfinance as yf
from data_fetch import yahoo_ticker

# Yahoo Finance intervals and history windows. 4H bars are resampled from 60m.
PAIR_SPECS = [
    {"CRT": "Monthly", "period": "10y", "interval": "1mo", "duration": "1mo",
     "ENTRY": "Daily"},
    {"CRT": "Weekly", "period": "10y", "interval": "1wk", "duration": "7d",
     "ENTRY": "4H"},
    {"CRT": "Daily", "period": "5y", "interval": "1d", "duration": "1d",
     "ENTRY": "30M"},
    {"CRT": "4H", "period": "60d", "interval": "60m", "resample": "4h",
     "duration": "4h", "ENTRY": "5M"},
    {"CRT": "1H", "period": "60d", "interval": "60m", "duration": "1h",
     "ENTRY": "5M"},
]
CRT_SPECS = PAIR_SPECS
ENTRY_SPECS = {
    "Daily": {"period": "5y", "interval": "1d"},
    "4H": {"period": "730d", "interval": "60m", "resample": "4h"},
    "30M": {"period": "60d", "interval": "30m"},
    "5M": {"period": "60d", "interval": "5m"},
}
MIN_RR = 2.0
TARGET_R_MULTIPLE = 3.0


def clean_ohlc(frame: pd.DataFrame) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame()
    data = frame.copy()
    if isinstance(data.columns, pd.MultiIndex):
        names = {"open", "high", "low", "close", "volume"}
        data.columns = [
            next((str(x).title() for x in col if str(x).lower() in names), str(col[0]).title())
            for col in data.columns
        ]
    data.columns = [str(c).strip().title() for c in data.columns]
    required = ["Open", "High", "Low", "Close"]
    if not all(c in data.columns for c in required):
        return pd.DataFrame()
    data = data[required].copy()
    data.index = pd.to_datetime(data.index)
    if getattr(data.index, "tz", None) is not None:
        data.index = data.index.tz_localize(None)
    return data[~data.index.duplicated(keep="last")].sort_index().apply(
        pd.to_numeric, errors="coerce"
    ).dropna()


def closed_bars(frame: pd.DataFrame) -> pd.DataFrame:
    data = clean_ohlc(frame)
    return data.iloc[:-1] if len(data) > 1 else pd.DataFrame()


def resample_ohlc(frame: pd.DataFrame, rule: str) -> pd.DataFrame:
    data = clean_ohlc(frame)
    if data.empty:
        return data
    return data.resample(rule, label="right", closed="right").agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last"
    }).dropna()


def download(ticker: str, period: str, interval: str) -> pd.DataFrame:
    return clean_ohlc(yf.download(
        ticker, period=period, interval=interval, auto_adjust=False,
        progress=False, threads=False, timeout=25,
    ))


def _atr(frame: pd.DataFrame, length: int = 14) -> float:
    data = clean_ohlc(frame)
    if len(data) < 2:
        return 0.0
    prev_close = data.Close.shift(1)
    tr = pd.concat([
        data.High - data.Low,
        (data.High - prev_close).abs(),
        (data.Low - prev_close).abs(),
    ], axis=1).max(axis=1)
    value = tr.rolling(length, min_periods=2).mean().iloc[-1]
    return max(float(value) if pd.notna(value) else 0.0, 0.0)


def _find_cisd(frame: pd.DataFrame, direction: int, tf: str) -> dict[str, Any]:
    """CISD close through the open of the preceding opposing delivery run."""
    data = closed_bars(frame)
    wait = f"WAIT {tf} CISD"
    if len(data) < 4:
        return {"confirmed": False, "time": None, "line": None, "status": wait}
    # Prefer the most recent valid CISD so stale historical shifts do not
    # drive today's FVG search and trade plan.
    for i in range(len(data) - 1, 0, -1):
        row = data.iloc[i]
        if direction == 1:
            if float(row.Close) <= float(row.Open):
                continue
            j = i - 1
            if float(data.Close.iloc[j]) >= float(data.Open.iloc[j]):
                continue
            while j > 0 and float(data.Close.iloc[j - 1]) < float(data.Open.iloc[j - 1]):
                j -= 1
            line = float(data.Open.iloc[j])
            if float(row.Close) > line:
                return {"confirmed": True, "time": data.index[i], "line": line,
                        "status": f"BULLISH {tf} CISD"}
        else:
            if float(row.Close) >= float(row.Open):
                continue
            j = i - 1
            if float(data.Close.iloc[j]) <= float(data.Open.iloc[j]):
                continue
            while j > 0 and float(data.Close.iloc[j - 1]) > float(data.Open.iloc[j - 1]):
                j -= 1
            line = float(data.Open.iloc[j])
            if float(row.Close) < line:
                return {"confirmed": True, "time": data.index[i], "line": line,
                        "status": f"BEARISH {tf} CISD"}
    return {"confirmed": False, "time": None, "line": None, "status": wait}


def _find_15m_cisd(frame: pd.DataFrame, direction: int) -> dict[str, Any]:
    """Backward-compatible test/helper alias for the generic CISD detector."""
    result = _find_cisd(frame, direction, "15M")
    if result["confirmed"]:
        result["status"] = "BULLISH CISD" if direction == 1 else "BEARISH CISD"
    return result


def _find_fvg_retest(frame: pd.DataFrame, direction: int, cisd_time,
                     tf: str) -> dict[str, Any]:
    """Find a post-CISD three-candle FVG and a later confirmed retest candle."""
    data = closed_bars(frame)
    empty = {"confirmed": False, "status": f"WAIT {tf} FVG RETEST", "entry": None,
             "planned_entry": None, "entry_time": None, "fvg_low": None, "fvg_high": None}
    if data.empty or cisd_time is None:
        return empty
    data = data[data.index > pd.Timestamp(cisd_time)]
    if len(data) < 3:
        return {**empty, "status": f"WAIT {tf} FVG"}
    zones = []
    for i in range(2, len(data)):
        a, c = data.iloc[i - 2], data.iloc[i]
        if direction == 1 and float(c.Low) > float(a.High):
            zones.append((i, float(a.High), float(c.Low)))
        elif direction == -1 and float(c.High) < float(a.Low):
            zones.append((i, float(c.High), float(a.Low)))
    if not zones:
        return empty
    # Use the latest post-CISD FVG as the provisional limit-entry zone.
    formed_i, zone_low, zone_high = zones[-1]
    planned_mid = round((zone_low + zone_high) / 2, 2)
    pending = {
        "confirmed": False, "invalidated": False, "status": f"WAIT {tf} FVG RETEST",
        "entry": None, "planned_entry": planned_mid,
        "entry_time": None, "fvg_low": round(zone_low, 2),
        "fvg_high": round(zone_high, 2),
    }
    for i in range(formed_i + 1, len(data)):
        row = data.iloc[i]
        touched = float(row.Low) <= zone_high and float(row.High) >= zone_low
        if not touched:
            continue
        invalidated = (
            float(row.Close) <= zone_low if direction == 1
            else float(row.Close) >= zone_high
        )
        if invalidated:
            return {
                "confirmed": False, "invalidated": True,
                "status": f"{tf} FVG INVALIDATED",
                "entry": None, "planned_entry": None, "entry_time": None,
                "fvg_low": round(zone_low, 2), "fvg_high": round(zone_high, 2),
            }
        confirmed = (
            float(row.Close) > float(row.Open) and float(row.Close) > zone_low
            if direction == 1 else
            float(row.Close) < float(row.Open) and float(row.Close) < zone_high
        )
        if confirmed and i == len(data) - 1:
            return {
                "confirmed": True, "status": f"{tf} FVG RETEST CONFIRMED",
                "entry": round(float(row.Close), 2),
                "planned_entry": planned_mid,
                "entry_time": data.index[i].strftime("%Y-%m-%d %H:%M"),
                "fvg_low": round(zone_low, 2), "fvg_high": round(zone_high, 2),
            }
    return pending


def _find_5m_fvg_retest(frame: pd.DataFrame, direction: int, cisd_time) -> dict[str, Any]:
    """Backward-compatible alias for the generic mapped-timeframe FVG retest."""
    result = _find_fvg_retest(frame, direction, cisd_time, "5M")
    if result["confirmed"]:
        result["status"] = "5M FVG RETEST CONFIRMED"
    return result


def _bar_end(index_value, duration: str):
    stamp = pd.Timestamp(index_value)
    return stamp + pd.DateOffset(months=1) if duration == "1mo" else stamp + pd.Timedelta(duration)


def analyze_crt_cisd_pair(crt_frame: pd.DataFrame, entry_frame: pd.DataFrame,
                          duration: str, crt_name: str, entry_tf: str) -> dict[str, Any]:
    htf_all = clean_ohlc(crt_frame)
    htf = closed_bars(htf_all)
    empty = {
        "CRT Timeframe": crt_name, "Entry Timeframe": entry_tf,
        "CRT M1 High": None, "CRT M1 Low": None, "CRT M2 High": None,
        "CRT M2 Low": None, "CRT M2 Close": None, "CRT Sweep": "WAIT",
        "Sweep Direction": "—", "CISD Status": f"WAIT {entry_tf} CISD",
        "CISD Reference": None, "Entry-TF CHoCH": f"WAIT {entry_tf} CISD",
        "Entry Zone": "—", "FVG Low": None, "FVG High": None,
        "Entry Price": None, "Planned Entry": None, "Entry Time": None, "Stop Loss": None,
        "Target": None, "Target 1 (2R)": None, "Target 2 (3R)": None,
        "Risk Points": None, "RR": None, "Signal": "WAIT",
        "Alignment": "WAIT — CRT HISTORY", "Entry Status": "WAIT",
        "Setup Stage": "WAIT — CRT HISTORY",
        "CRT Close": None, "Entry-TF Close": None, "CISD Time": None,
    }
    if len(htf) < 2 or len(htf_all) < 3:
        return empty

    m1, m2 = htf.iloc[-2], htf.iloc[-1]
    m1_high, m1_low = float(m1.High), float(m1.Low)
    m2_high, m2_low, m2_close = float(m2.High), float(m2.Low), float(m2.Close)
    swept_low, swept_high = m2_low < m1_low, m2_high > m1_high
    reclaimed = m1_low < m2_close < m1_high
    entry_closed = closed_bars(entry_frame)
    marked = {
        "CRT M1 High": round(m1_high, 2), "CRT M1 Low": round(m1_low, 2),
        "CRT M2 High": round(m2_high, 2), "CRT M2 Low": round(m2_low, 2),
        "CRT M2 Close": round(m2_close, 2), "CRT Close": round(m2_close, 2),
        "Entry-TF Close": round(float(entry_closed.Close.iloc[-1]), 2) if not entry_closed.empty else None,
    }
    if swept_low and swept_high:
        return {**empty, **marked, "CRT Sweep": "DOUBLE SWEEP — REJECTED",
                "Alignment": "WAIT — AMBIGUOUS DOUBLE SWEEP", "Entry Status": "REJECTED"}
    if not (swept_low or swept_high) or not reclaimed:
        label = "SWEEP WITHOUT RECLAIM" if (swept_low or swept_high) else "NO SWEEP"
        return {**empty, **marked, "CRT Sweep": label,
                "Alignment": "WAIT — M2 MUST SWEEP ONE SIDE AND CLOSE INSIDE M1"}

    direction = 1 if swept_low else -1
    side = "BULLISH" if direction == 1 else "BEARISH"
    m2_end = _bar_end(htf.index[-1], duration)
    lower = clean_ohlc(entry_frame)
    lower = lower[lower.index >= m2_end]
    cisd = _find_cisd(lower, direction, entry_tf)
    base = {**empty, **marked, "CRT Sweep": f"{side} LIQUIDITY SWEEP",
            "Sweep Direction": side,
            "CISD Reference": round(cisd["line"], 2) if cisd["line"] is not None else None,
            "CISD Status": cisd["status"], "Entry-TF CHoCH": cisd["status"],
            "CISD Time": str(cisd["time"]) if cisd["time"] is not None else None}
    if not cisd["confirmed"]:
        base.update({"Alignment": f"WAIT — {entry_tf} CISD NOT CONFIRMED",
                     "Entry Status": f"WAIT — {entry_tf} CISD PENDING",
                     "Setup Stage": f"WAIT — {entry_tf} CISD PENDING"})
        return base

    entry_setup = _find_fvg_retest(lower[lower.index > pd.Timestamp(cisd["time"])],
                                   direction, cisd["time"], entry_tf)
    fvg_formed = entry_setup["fvg_low"] is not None and entry_setup["fvg_high"] is not None
    if entry_setup.get("invalidated"):
        return {
            **base, "Entry Zone": "FVG INVALIDATED",
            "FVG Low": entry_setup["fvg_low"], "FVG High": entry_setup["fvg_high"],
            "Setup Stage": f"REJECTED — {entry_tf} FVG INVALIDATED",
            "Alignment": f"REJECTED — {entry_tf} FVG INVALIDATED",
            "Entry Status": f"REJECTED — {entry_tf} FVG INVALIDATED",
        }
    base.update({
        "Entry Zone": "FVG" if fvg_formed else "NOT FORMED",
        "FVG Low": entry_setup["fvg_low"], "FVG High": entry_setup["fvg_high"],
        "Setup Stage": f"FVG FORMED — {entry_tf} RETEST PENDING" if fvg_formed
                       else f"WAIT — {entry_tf} FVG NOT FORMED",
        "Alignment": f"WAIT — {entry_tf} FVG RETEST" if fvg_formed
                     else f"WAIT — {entry_tf} FVG NOT FORMED",
        "Entry Status": entry_setup["status"] if fvg_formed
                        else f"WAIT — {entry_tf} FVG NOT FORMED",
    })
    # Publish a provisional trade plan as soon as a post-CISD FVG exists.
    # Keep Signal=WAIT until a completed retest candle confirms the entry.
    planned = entry_setup.get("planned_entry")
    if planned is None:
        return base
    entry = float(entry_setup["entry"] if entry_setup["confirmed"] else planned)
    atr = _atr(lower)
    if not np.isfinite(atr) or atr <= 0:
        return {
            **base,
            "Setup Stage": "WAIT — ATR NOT AVAILABLE",
            "Alignment": "WAIT — ATR NOT AVAILABLE",
            "Entry Status": "WAIT — ATR NOT AVAILABLE",
        }
    buffer = atr * 0.10
    sweep_extreme = m2_low if direction == 1 else m2_high
    stop = sweep_extreme - buffer if direction == 1 else sweep_extreme + buffer
    risk = entry - stop if direction == 1 else stop - entry
    if risk <= 0:
        return {**base, "Alignment": "REJECTED — INVALID STOP", "Entry Status": "REJECTED"}
    t1, t2 = entry + direction * 2.0 * risk, entry + direction * TARGET_R_MULTIPLE * risk
    base.update({
        "Entry Price": round(entry, 2) if entry_setup["confirmed"] else None,
        "Planned Entry": round(float(planned), 2),
        "Entry Time": entry_setup["entry_time"],
        "Stop Loss": round(stop, 2), "Target": round(t2, 2),
        "Target 1 (2R)": round(t1, 2), "Target 2 (3R)": round(t2, 2),
        "Risk Points": round(risk, 2), "RR": "1:2 / 1:3",
    })
    if entry_setup["confirmed"]:
        base.update({
            "Signal": "BUY" if direction == 1 else "SELL",
            "Alignment": f"CRT SWEEP + {entry_tf} CISD + {entry_tf} FVG RETEST CONFIRMED",
            "Entry Status": "ORDER",
        })
    else:
        base.update({
            "Signal": "WAIT",
            "Alignment": f"CRT SWEEP + {entry_tf} CISD + FVG FORMED; RETEST PENDING",
            "Entry Status": f"WAIT {entry_tf} FVG RETEST — PLAN ONLY",
        })
    return base


def analyze_mtf_symbol(symbol: str) -> tuple[pd.DataFrame, dict[str, str]]:
    ticker = yahoo_ticker(symbol)
    cache: dict[tuple[str, str], pd.DataFrame] = {}
    errors: dict[str, str] = {}

    def get_data(period: str, interval: str, resample: str | None = None) -> pd.DataFrame:
        key = (period, interval)
        if key not in cache:
            cache[key] = download(ticker, period, interval)
        return resample_ohlc(cache[key], resample) if resample else cache[key]

    rows = []
    for spec in PAIR_SPECS:
        name, entry_tf = spec["CRT"], spec["ENTRY"]
        try:
            higher = get_data(spec["period"], spec["interval"], spec.get("resample"))
            entry_spec = ENTRY_SPECS[entry_tf]
            lower = get_data(entry_spec["period"], entry_spec["interval"],
                             entry_spec.get("resample"))
            row = analyze_crt_cisd_pair(higher, lower, spec["duration"], name, entry_tf)
            row["HTF → LTF"] = f"{name} → {entry_tf} CISD → {entry_tf} FVG Entry"
            row["Entry Zone"] = row.get("Entry Zone", "—")
            row["Retest Zone"] = row["Entry Zone"]
            row["Retest Price"] = (
                round((row["FVG Low"] + row["FVG High"]) / 2, 2)
                if row.get("FVG Low") is not None and row.get("FVG High") is not None else None
            )
            row["LTF Liquidity"] = row["CRT Sweep"]
            row["LTF MSS"] = row["CISD Status"]
            rows.append(row)
        except Exception as exc:
            errors[name] = f"{type(exc).__name__}: {str(exc)[:180]}"
            rows.append({"CRT Timeframe": name, "Entry Timeframe": entry_tf,
                         "HTF → LTF": f"{name} → {entry_tf}",
                         "CRT Sweep": "DATA ERROR", "Entry-TF CHoCH": "—",
                         "Entry Zone": "—", "Entry Status": "WAIT",
                         "Signal": "WAIT", "Alignment": "DATA ERROR"})
    return pd.DataFrame(rows), errors
