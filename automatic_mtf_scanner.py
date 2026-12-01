"""Hourly read-only MTF CRT scanner with independent Index and Stock universes."""
from __future__ import annotations
import json, os
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo
import pandas as pd
import requests
from mtf_analysis import analyze_mtf_symbol
from universe import make_universe

IST = ZoneInfo("Asia/Kolkata")
KIND = os.getenv("AUTO_MTF_UNIVERSE", "stocks").strip().lower()
if KIND not in {"indices", "stocks"}:
    raise ValueError("AUTO_MTF_UNIVERSE must be indices or stocks")
STATE_PATH = Path(f".auto_mtf_state/{KIND}/seen.json")
OUTPUT_PATH = Path(f"automatic_mtf_{KIND}_scan.csv")
ERROR_PATH = Path(f"automatic_mtf_{KIND}_errors.csv")
BATCH_SIZE = max(1, int(os.getenv("AUTO_MTF_BATCH_SIZE", "20")))

def load_seen():
    try: return set(json.loads(STATE_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError): return set()

def save_seen(seen):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(sorted(seen)[-20000:], indent=2), encoding="utf-8")

def send_telegram(message):
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram secrets not configured; results are in the CSV artifact.")
        return
    response = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": message, "disable_web_page_preview": True}, timeout=20)
    response.raise_for_status()

def main():
    now = datetime.now(IST)
    if now.weekday() >= 5 or not (time(9, 0) <= now.time() <= time(15, 30)):
        print(f"Outside Indian cash-market session: {now.isoformat()}")
        return 0
    mode = "All Indian indices" if KIND == "indices" else "All NSE + BSE stocks + SME"
    universe = make_universe(mode)
    expected = "index" if KIND == "indices" else "stock"
    universe = universe[universe["Symbol"].fillna("").astype(str).str.strip().ne("")
        & universe["Type"].astype(str).str.lower().eq(expected)]
    universe = universe.drop_duplicates(subset=["Symbol"]).reset_index(drop=True)
    if universe.empty: raise RuntimeError(f"No {KIND} with supported symbols in universe")
    total = len(universe)
    batches = max(1, (total + BATCH_SIZE - 1) // BATCH_SIZE)
    batch_no = int(now.timestamp() // 3600) % batches
    selected = universe.iloc[batch_no * BATCH_SIZE : min((batch_no + 1) * BATCH_SIZE, total)]
    print(f"{KIND}: {len(selected)}/{total} symbols, batch {batch_no+1}/{batches}, {now.isoformat()}")
    seen, rows, fresh, errors = load_seen(), [], [], []
    for item in selected.itertuples(index=False):
        symbol, name = str(item.Symbol), str(getattr(item, "Name", item.Symbol))
        try:
            result, symbol_errors = analyze_mtf_symbol(symbol)
            errors.extend({"Symbol": symbol, "Timeframe": tf, "Error": msg}
                for tf, msg in symbol_errors.items())
            if result.empty: continue
            result.insert(0, "Name", name); result.insert(0, "Symbol", symbol)
            rows.extend(result.to_dict("records"))
            for rec in result.to_dict("records"):
                signal = str(rec.get("Signal", "WAIT"))
                if signal not in {"BULL ORDER", "BEAR ORDER", "BUY", "SELL"}: continue
                candle = str(rec.get("Entry Time", rec.get("LTF Candle", "")))
                key = f"{symbol}|{rec.get('HTF → LTF')}|{signal}|{candle}"
                if key in seen: continue
                seen.add(key)
                fresh.append((symbol, name, signal, rec, candle))
        except Exception as exc:
            errors.append({"Symbol": symbol, "Timeframe": "ALL", "Error": f"{type(exc).__name__}: {str(exc)[:180]}"})
    columns = ["Symbol","Name","HTF → LTF","HTF Liquidity","HTF MSS","LTF Liquidity","LTF MSS",
        "Entry Zone","Retest Zone","Retest Price","Entry Price","Entry Time","Alignment",
        "Entry Status","Signal","HTF Close","LTF Close","HTF Candle","LTF Candle",
        "CRT Timeframe","CRT Sweep","15M CISD","5M Entry Status","Stop Loss",
        "Target 1 (2R)","Target 2 (3R)","RR"]
    pd.DataFrame(rows, columns=columns).to_csv(OUTPUT_PATH, index=False, encoding="utf-8-sig")
    pd.DataFrame(errors, columns=["Symbol","Timeframe","Error"]).to_csv(ERROR_PATH, index=False, encoding="utf-8-sig")
    save_seen(seen)
    print(f"{KIND}: rows={len(rows)}, new signals={len(fresh)}, errors={len(errors)}")
    lines = [f"INDIA CRT MTF — {KIND.upper()} — SCAN COMPLETE",
             f"Completed: {datetime.now(IST):%d-%b-%Y %I:%M:%S %p} IST",
             f"Batch {batch_no+1}/{batches} | scanned {len(selected)} of {total} symbols",
             f"Rows: {len(rows)} | New confirmed signals: {len(fresh)} | Errors: {len(errors)}", ""]
    if fresh:
        for symbol, name, signal, rec, candle in fresh[:35]:
            side = "BUY" if signal in {"BULL ORDER","BUY"} else "SELL"
            lines.append(f"{side} | {symbol} — {name} | {rec.get('HTF → LTF')} | "
                f"{rec.get('CRT Sweep',rec.get('LTF Liquidity',''))} | "
                f"Zone: {rec.get('5M Entry Status',rec.get('Retest Zone',''))} | "
                f"Entry: {rec.get('Entry Price')} | Candle: {candle}")
        if len(fresh)>35: lines.append(f"...and {len(fresh)-35} more.")
    else:
        lines.append("No new confirmed MTF entry signal in this batch.")
    lines.append("Full scan rows and errors are attached as GitHub Actions artifacts. Read-only; no broker orders are placed.")
    send_telegram("\\n".join(lines))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
