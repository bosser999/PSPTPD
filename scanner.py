import os
import json
from datetime import datetime

import requests
import pandas as pd
import yfinance as yf

TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")
STATE_FILE = "sent_signals.json"

# ชื่อ -> สัญลักษณ์ใน yfinance
SYMBOLS = {
    "EURUSD": "EURUSD=X",
    "GBPUSD": "GBPUSD=X",
    "XAUUSD": "GC=F",
    "XAGUSD": "SI=F",
}

# คู่หลัก -> คู่เปรียบเทียบ
PAIRS = {
    "EURUSD": "GBPUSD",
    "GBPUSD": "EURUSD",
    "XAUUSD": "XAGUSD",
    "XAGUSD": "XAUUSD",
}

# ทามเฟรม -> (interval ของ yfinance, resample ถ้าต้องสร้างเอง)
TIMEFRAMES = {
    "M5": ("5m", None),
    "M15": ("15m", None),
    "H1": ("60m", None),
    "H4": ("60m", "4h"),
    "D1": ("1d", None),
}


def send_telegram(text):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    r = requests.post(url, data={"chat_id": TG_CHAT_ID, "text": text}, timeout=10)
    if r.status_code != 200:
        print("Telegram error:", r.text)


def load(name, tf_name):
    interval, resample = TIMEFRAMES[tf_name]
    period = "1y" if interval == "1d" else "60d"
    df = yf.download(SYMBOLS[name], period=period, interval=interval,
                     progress=False, auto_adjust=False)
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close"]].dropna()
    df.columns = ["open", "high", "low", "close"]
    if resample:
        df = df.resample(resample).agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}
        ).dropna()
    # ตัดแท่งที่กำลังวิ่งทิ้ง เหลือเฉพาะแท่งที่ปิดแล้ว
    return df.iloc[:-1]


def color(bar):
    if bar["close"] > bar["open"]:
        return 1
    if bar["close"] < bar["open"]:
        return -1
    return 0


def check_signal(sym, comp, tf_name):
    a = load(sym, tf_name)
    b = load(comp, tf_name)
    if a is None or b is None or len(a) < 3 or len(b) < 2:
        return None

    c1 = a.iloc[-3]   # C1
    c2 = a.iloc[-2]   # C2
    c3 = a.iloc[-1]   # C3 (แท่งที่ปิดล่าสุด)
    comp_c2 = b.iloc[-2]

    # PSP: C2 ของสองคู่ปิดคนละสี
    if color(c2) * color(comp_c2) != -1:
        return None

    # TPD: open ของ C3 เทียบกับ close ของ C1
    if c3["open"] > c1["close"]:
        direction = "ขึ้น"
    elif c3["open"] < c1["close"]:
        direction = "ลง"
    else:
        return None

    return direction, str(a.index[-1])


def main():
    if not TG_TOKEN or not TG_CHAT_ID:
        raise SystemExit("ยังไม่ได้ตั้งค่า TG_TOKEN และ TG_CHAT_ID")

    sent = set(json.load(open(STATE_FILE))) if os.path.exists(STATE_FILE) else set()

    for sym, comp in PAIRS.items():
        for tf_name in TIMEFRAMES:
            try:
                result = check_signal(sym, comp, tf_name)
            except Exception as e:
                print(f"error {sym} {tf_name}: {e}")
                continue
            if result is None:
                continue

            direction, bar_time = result
            key = f"{sym}|{tf_name}|{bar_time}|{direction}"
            if key in sent:
                continue
            sent.add(key)

            msg = (
                f"🔔 PSP + TPD\n"
                f"คู่: {sym} (เทียบกับ {comp})\n"
                f"ทามเฟรม: {tf_name}\n"
                f"ทิศทาง TPD: {direction}\n"
                f"แท่ง C3: {bar_time}"
            )
            send_telegram(msg)
            print(msg.replace("\n", " | "))

    # เก็บไว้แค่ 500 รายการล่าสุด กันไฟล์ใหญ่
    with open(STATE_FILE, "w") as f:
        json.dump(sorted(sent)[-500:], f)


if __name__ == "__main__":
    main()
