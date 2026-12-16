import os
import json

import pandas as pd
import requests
import yfinance as yf

TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT_ID = os.getenv("TG_CHAT_ID")
STATE_FILE = "sent_signals.json"
ACTIVE_FILE = "active_crt.json"
NY = "America/New_York"
AGG = {"open": "first", "high": "max", "low": "min", "close": "last"}

# ===== ตั้งค่า =====
MODE_CRT = False         # โหมด CRT + TBS + คอนเฟิร์ม + PSP+TPD ใน C3 ของ HTF
MODE_PSP_ALL = True      # โหมด PSP+TPD ทั้งวัน
FRESH_MINUTES = 1440       # ส่งเฉพาะสัญญาณที่เกิดภายในกี่นาทีล่าสุด
H4_ANCHORS = [2, 1]         # 2 = ชุดแรก (เปิด 02/06/10 NY), 1 = ชุดสอง, [2, 1] = ทั้งสองชุด
PSP_TFS = ["M5", "M10", "M15", "M20", "M30", "H1", "H2", "H3", "H4_2", "D1"]

RAW_SYMS = {"XAUUSD": "GC=F", "XAGUSD": "SI=F", "GBPUSD": "GBPUSD=X", "EURUSD": "EURUSD=X"}
DERIVED = {"XAUGBP": ("XAUUSD", "GBPUSD"), "XAUEUR": ("XAUUSD", "EURUSD")}
ASSETS = ["XAUUSD", "XAGUSD", "XAUGBP", "XAUEUR"]
PEER = {"XAUUSD": "XAGUSD", "XAGUSD": "XAUUSD", "XAUGBP": "XAUEUR", "XAUEUR": "XAUGBP"}
PAIRS_HTF_LTF = [("W1", "H4"), ("D1", "H1"), ("H4", "M5"), ("H1", "M1")]

REGISTER = []    # CRT H4 ใหม่ที่รอนำเข้า active
ACTIVE_NOW = []  # CRT ที่ค้างอยู่ ใช้แสดงในข้อความ PSP


def expand(name):
    return [f"H4_{a}" for a in H4_ANCHORS] if name == "H4" else [name]


PAIRS = [(h, l) for htf, ltf in PAIRS_HTF_LTF for h in expand(htf) for l in expand(ltf)]


def tf_minutes(tf):
    if tf.startswith("H4"):
        return 240
    if tf == "D1":
        return 1440
    if tf == "W1":
        return 10080
    if tf.startswith("H"):
        return int(tf[1:]) * 60
    return int(tf[1:])


# ===== ข้อมูล =====
def clean(df):
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df[["Open", "High", "Low", "Close"]].dropna()
    df.columns = ["open", "high", "low", "close"]
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    return df.sort_index()


def fetch(sym, interval, period):
    try:
        df = yf.download(sym, period=period, interval=interval, progress=False, auto_adjust=False)
        return clean(df)
    except Exception as e:
        print("fetch error", sym, interval, e)
        return None


def resample_fixed(m1, minutes):
    return m1.resample(f"{minutes}min", label="left", closed="left").agg(AGG).dropna()


def resample_h4(m1, anchor):
    local = m1.copy()
    local.index = m1.index.tz_convert(NY).tz_localize(None)
    delta = pd.Timedelta(hours=anchor)
    bucket = (local.index - delta).floor("4h") + delta
    g = local.groupby(bucket).agg(AGG).dropna()
    idx = g.index.tz_localize(NY, ambiguous="NaT", nonexistent="shift_forward")
    ok = ~idx.isna()
    g = g[ok]
    g.index = idx[ok].tz_convert("UTC")
    return g


def make_series(raw):
    m1 = raw.get("m1")
    if m1 is None:
        return None
    s = {"M1": m1, "H1": resample_fixed(m1, 60)}
    for tf in PSP_TFS:
        s[tf] = resample_fixed(m1, tf_minutes(tf))
    for a in H4_ANCHORS:
        s[f"H4_{a}"] = resample_h4(m1, a)
    s["D1"] = raw.get("d1")
    s["W1"] = raw.get("w1")
    return s


def ratio(a, b):
    if a is None or b is None:
        return None
    idx = a.index.intersection(b.index)
    a, b = a.loc[idx], b.loc[idx]
    return pd.DataFrame({
        "open": a["open"] / b["open"],
        "high": a["high"] / b["low"],
        "low": a["low"] / b["high"],
        "close": a["close"] / b["close"],
    }, index=idx)


def load_all():
    raw = {}
    for name, sym in RAW_SYMS.items():
        raw[name] = {"m1": fetch(sym, "1m", "7d"), "d1": fetch(sym, "1d", "2y"), "w1": fetch(sym, "1wk", "5y")}
        n = 0 if raw[name]["m1"] is None else len(raw[name]["m1"])
        print(name, "m1 rows:", n)
    series = {}
    for name in ("XAUUSD", "XAGUSD"):
        series[name] = make_series(raw[name])
    for name, (a, b) in DERIVED.items():
        r = {k: ratio(raw[a][k], raw[b][k]) for k in ("m1", "d1", "w1")}
        series[name] = make_series(r)
    return series


def split(df, tf, now):
    ends = df.index + pd.Timedelta(minutes=tf_minutes(tf))
    done = df[ends <= now]
    live = df[ends > now]
    if len(live) == 0:
        return done, None, None
    return done, live.iloc[-1], live.index[-1]


# ===== ตรรกะร่วม =====
def color(r):
    if r["close"] > r["open"]:
        return 1
    if r["close"] < r["open"]:
        return -1
    return 0


def fmt(t):
    return t.tz_convert("Asia/Bangkok").strftime("%d/%m %H:%M น.")


def dir_th(d):
    return "ขาขึ้น" if d == "BULL" else "ขาลง"


def ctx_line(asset):
    items = [x for x in ACTIVE_NOW if x["asset"] == asset]
    if not items:
        return ""
    parts = [f"{x['htf']} {dir_th(x['dir'])}" for x in items]
    return "\nCRT ค้างอยู่: " + ", ".join(parts)


# ===== CRT H4 ที่ค้างอยู่ =====
def crt_dir(c1, c2):
    if c2["low"] < c1["low"] and c1["low"] < c2["close"] <= c1["high"]:
        return "BULL"
    if c2["high"] > c1["high"] and c1["low"] <= c2["close"] < c1["high"]:
        return "BEAR"
    return None


def load_active():
    if os.path.exists(ACTIVE_FILE):
        return json.load(open(ACTIVE_FILE))
    return []


def save_active(items):
    with open(ACTIVE_FILE, "w") as f:
        json.dump(items, f, ensure_ascii=False)


def track_h4(asset, S, now):
    out = []
    for a in H4_ANCHORS:
        htf = f"H4_{a}"
        if S.get(htf) is None:
            continue
        hdone, hform, hstart = split(S[htf], htf, now)
        if hform is None or len(hdone) < 2:
            continue
        c1p, c2p = hdone.iloc[-2], hdone.iloc[-1]
        dp = crt_dir(c1p, c2p)
        if not dp:
            continue
        c2_start = hdone.index[-1]
        key = f"ACT|{asset}|{htf}|{c2_start.isoformat()}"
        REGISTER.append({
            "key": key,
            "asset": asset,
            "htf": htf,
            "dir": dp,
            "crh": float(c1p["high"]),
            "crl": float(c1p["low"]),
            "c2_end": hstart.isoformat(),
        })
        out.append((
            f"CRT|{asset}|{htf}|{c2_start}|{dp}",
            f"🔔 CRT {htf} | {asset} | {dir_th(dp)}\nC2 ปิดแล้ว เริ่ม: {fmt(c2_start)}",
            hstart,
        ))
    return out


def merge_registered(active):
    keys = {x["key"] for x in active}
    for r in REGISTER:
        if r["key"] in keys:
            continue
        active.append(r)
        keys.add(r["key"])
    REGISTER.clear()


def check_touches(active, series, now):
    out = []
    keep = []
    for item in active:
        S = series.get(item["asset"])
        m1 = S.get("M1") if S else None
        if m1 is None:
            keep.append(item)
            continue
        c2_end = pd.Timestamp(item["c2_end"])
        bars = m1[m1.index >= c2_end]
        if len(bars) == 0:
            keep.append(item)
            continue
        cand = []
        hi = bars[bars["high"] >= item["crh"]]
        lo = bars[bars["low"] <= item["crl"]]
        if len(hi):
            cand.append((hi.index[0], "CRH"))
        if len(lo):
            cand.append((lo.index[0], "CRL"))
        if not cand:
            keep.append(item)
            continue
        t, side = min(cand, key=lambda x: x[0])
        msg = (
            f"🎯 ไส้ชน {side} | {item['asset']} CRT {item['htf']} {dir_th(item['dir'])} จบอายุแล้ว\n"
            f"เวลาที่ชน: {fmt(t)}"
        )
        out.append((f"TOUCH|{item['key']}", msg, t))
    return out, keep


# ===== โหมด PSP+TPD ทั้งวัน =====
def scan_psp_all(asset, S, P, now):
    out = []
    peer = PEER[asset]
    for tf in PSP_TFS:
        if S.get(tf) is None or P.get(tf) is None:
            continue
        ldone, lform, lstart = split(S[tf], tf, now)
        if lform is None or len(ldone) < 2:
            continue
        c1 = ldone.iloc[-2]
        c2 = ldone.iloc[-1]
        c2_t = ldone.index[-1]
        if lform["open"] > c1["close"]:
            tpd = "BULL"
        elif lform["open"] < c1["close"]:
            tpd = "BEAR"
        else:
            continue
        pdone, _, _ = split(P[tf], tf, now)
        if c2_t not in pdone.index:
            continue
        if color(c2) * color(pdone.loc[c2_t]) != -1:
            continue
        key = f"PSPALL|{asset}|{tf}|{c2_t}|{tpd}"
        msg = (
            f"🎯 PSP+TPD | {asset} เทียบ {peer} | {tf}\n"
            f"ทิศทาง TPD: {dir_th(tpd)}\n"
            f"C2 ปิด: {fmt(c2_t + pd.Timedelta(minutes=tf_minutes(tf)))}\n"
            f"C3 เปิด: {fmt(lstart)}"
            + ctx_line(asset)
        )
        label = signal_label(c2_sweep_dir(c1, c2))
        if label:
            msg += f"\nสัญญาณ: {label}"
        out.append((key, msg, lstart))
    return out


def signal_label(d):
    if d == "BULL":
        return "🟢 BUY"
    if d == "BEAR":
        return "🔴 SELL"
    return ""


def c2_sweep_dir(c1, c2):
    d = crt_dir(c1, c2)
    if d:
        return d
    if c2["low"] < c1["low"] and c2["high"] <= c1["high"]:
        return "BULL"
    if c2["high"] > c1["high"] and c2["low"] >= c1["low"]:
        return "BEAR"
    return None


# ===== แจ้ง PSP ตอน C2 ปิด (ใส่ TPD ถ้า C3 มีข้อมูลแล้ว) =====
def scan_psp_c2_close(asset, S, P, now):
    out = []
    peer = PEER[asset]
    for tf in PSP_TFS:
        if S.get(tf) is None or P.get(tf) is None:
            continue
        ldone, lform, lstart = split(S[tf], tf, now)
        if len(ldone) < 2:
            continue
        c1 = ldone.iloc[-2]
        c2 = ldone.iloc[-1]
        c2_t = ldone.index[-1]
        pdone, _, _ = split(P[tf], tf, now)
        if c2_t not in pdone.index:
            continue
        if color(c2) * color(pdone.loc[c2_t]) != -1:
            continue
        c2_dir = c2_sweep_dir(c1, c2)
        if c2_dir is None:
            continue
        close_t = c2_t + pd.Timedelta(minutes=tf_minutes(tf))
        tpd_ok = (
            lform is not None
            and lstart == close_t
            and lform["open"] != c1["close"]
        )
        tpd_line = "TPD" if tpd_ok else "รอ TPD"
        key = f"PSPC2|{asset}|{tf}|{c2_t}"
        msg = (
            f"🟡 PSP (C2 ปิด) | {asset} เทียบ {peer} | {tf}\n"
            f"ทิศทาง C2: {dir_th(c2_dir)}\n"
            f"C2 ปิด: {fmt(close_t)}\n"
            f"{tpd_line}"
            + ctx_line(asset)
        )
        label = signal_label(c2_dir)
        if label:
            msg += f"\nสัญญาณ: {label}"
        out.append((key, msg, close_t))
    return out


# ===== โหมด CRT (ของเดิม) =====
def crt_c2(asset, htf, ltf, d, c1, c2_start, c2_end, ldone, lform, lstart):
    out = []
    crh, crl = c1["high"], c1["low"]
    out.append((
        f"CRT|{asset}|{htf}|{c2_start}|{d}",
        f"🔔 CRT {htf} | {asset} | {dir_th(d)}\nC2 เริ่ม: {fmt(c2_start)}",
        c2_start,
    ))

    win = ldone[(ldone.index >= c2_start) & (ldone.index < c2_end)]
    rows = [(t, r, True) for t, r in win.iterrows()]
    if lform is not None and c2_start <= lstart < c2_end:
        rows.append((lstart, lform, False))

    for i, (t, r, _) in enumerate(rows):
        body_hi = max(r["open"], r["close"])
        body_lo = min(r["open"], r["close"])
        is_tbs = (d == "BEAR" and body_hi > crh) or (d == "BULL" and body_lo < crl)
        if not is_tbs:
            continue
        out.append((
            f"TBS|{asset}|{htf}|{ltf}|{t}|{d}",
            f"⚡ TBS {ltf} | {asset} (CRT {htf} {dir_th(d)})\nแท่ง TBS: {fmt(t)}",
            t,
        ))
        for t2, r2, done2 in rows[i + 1:]:
            if not done2:
                continue
            if (d == "BEAR" and r2["close"] < r["open"]) or (d == "BULL" and r2["close"] > r["open"]):
                out.append((
                    f"CONF|{asset}|{htf}|{ltf}|{t}|{d}",
                    f"✅ คอนเฟิร์ม #1 | {asset} {ltf} (CRT {htf} {dir_th(d)})\nแท่ง TBS: {fmt(t)}\nแท่งที่ปิดทับ: {fmt(t2)}",
                    t2 + pd.Timedelta(minutes=tf_minutes(ltf)),
                ))
                break
    return out


def psp_c3(asset, htf, d, c1p, c3_start, c3_end, S, P, now):
    out = []
    peer = PEER[asset]
    for tf in PSP_TFS:
        if S.get(tf) is None or P.get(tf) is None:
            continue
        ldone, lform, lstart = split(S[tf], tf, now)
        if lform is None or len(ldone) < 2:
            continue
        if not (c3_start <= lstart < c3_end):
            continue
        c1 = ldone.iloc[-2]
        c2 = ldone.iloc[-1]
        t2 = ldone.index[-1]
        if lform["open"] > c1["close"]:
            tpd = "BULL"
        elif lform["open"] < c1["close"]:
            tpd = "BEAR"
        else:
            continue
        if tpd != d:
            continue
        pdone, _, _ = split(P[tf], tf, now)
        if t2 not in pdone.index:
            continue
        if color(c2) * color(pdone.loc[t2]) != -1:
            continue
        out.append((
            f"PSP|{asset}|{htf}|{c3_start}|{tf}|{d}",
            f"🎯 PSP+TPD ใน C3 HTF | {asset} เทียบ {peer} | {tf}\nทิศทาง: {dir_th(d)} (HTF {htf})\nC3 HTF เริ่ม: {fmt(c3_start)}"
            + ctx_line(asset),
            lstart,
        ))
    return out


def scan_pair(asset, S, P, htf, ltf, now):
    out = []
    if S.get(htf) is None or S.get(ltf) is None:
        return out
    hdone, hform, hstart = split(S[htf], htf, now)
    if hform is None or len(hdone) < 2:
        return out
    hend = hstart + pd.Timedelta(minutes=tf_minutes(htf))
    ldone, lform, lstart = split(S[ltf], ltf, now)

    d = crt_dir(hdone.iloc[-1], hform)
    if d:
        out += crt_c2(asset, htf, ltf, d, hdone.iloc[-1], hstart, hend, ldone, lform, lstart)

    c1p, c2p = hdone.iloc[-2], hdone.iloc[-1]
    dp = crt_dir(c1p, c2p)
    if dp:
        out.append((
            f"CRT|{asset}|{htf}|{hdone.index[-1]}|{dp}",
            f"🔔 CRT {htf} | {asset} | {dir_th(dp)} (C2 ปิดแล้ว)",
            hdone.index[-1] + pd.Timedelta(minutes=tf_minutes(htf)),
        ))
        out += psp_c3(asset, htf, dp, c1p, hstart, hend, S, P, now)
    return out


# ===== ส่งข้อความ =====
def send_telegram(text):
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    r = requests.post(url, data={"chat_id": TG_CHAT_ID, "text": text}, timeout=10)
    if r.status_code != 200:
        print("Telegram error:", r.text)


def main():
    global ACTIVE_NOW
    if not TG_TOKEN or not TG_CHAT_ID:
        raise SystemExit("ยังไม่ได้ตั้งค่า TG_TOKEN และ TG_CHAT_ID")

    now = pd.Timestamp.now(tz="UTC")
    first_run = not os.path.exists(STATE_FILE)
    sent_list = [] if first_run else json.load(open(STATE_FILE))
    sent = set(sent_list)

    active = load_active()
    ACTIVE_NOW = active

    series = load_all()
    candidates = []
    for asset in ASSETS:
        S = series.get(asset)
        P = series.get(PEER[asset])
        if S is None or P is None:
            print("ไม่มีข้อมูล:", asset)
            continue

        try:
            candidates += track_h4(asset, S, now)
        except Exception as e:
            print("error track_h4", asset, e)

        if MODE_PSP_ALL:
            try:
                candidates += scan_psp_all(asset, S, P, now)
            except Exception as e:
                print("error psp_all", asset, e)
            try:
                candidates += scan_psp_c2_close(asset, S, P, now)
            except Exception as e:
                print("error psp_c2", asset, e)

        if MODE_CRT:
            for htf, ltf in PAIRS:
                try:
                    candidates += scan_pair(asset, S, P, htf, ltf, now)
                except Exception as e:
                    print("error", asset, htf, ltf, e)

    merge_registered(active)
    touch_cands, active = check_touches(active, series, now)
    candidates += touch_cands

    to_send = []
    saved = 0
    skipped = 0
    for key, msg, event_t in candidates:
        if key in sent:
            continue
        sent.add(key)
        sent_list.append(key)
        saved += 1
        if first_run:
            continue
        age_min = (now - event_t).total_seconds() / 60
        if age_min <= FRESH_MINUTES:
            to_send.append(msg)
        else:
            skipped += 1

    if first_run:
        print(f"รอบแรก: บันทึก {saved} สัญญาณโดยไม่ส่ง")
    else:
        print(f"ส่ง {len(to_send)} สัญญาณ | ข้ามสัญญาณเก่าเกิน {FRESH_MINUTES} นาที {skipped} รายการ")
    for msg in to_send:
        send_telegram(msg)
        print(msg.replace("\n", " | "))

    save_active(active)
    with open(STATE_FILE, "w") as f:
        json.dump(sent_list[-2000:], f)


if __name__ == "__main__":
    main()
