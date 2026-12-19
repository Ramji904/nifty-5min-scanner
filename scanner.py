import csv
import os
import time
from datetime import datetime, timedelta, timezone
import pyotp
import requests
from SmartApi import SmartConnect

# ---------------- CONFIG ----------------
SESSION = os.getenv("SCAN_SESSION", "MORNING").upper()  # MORNING or AFTERNOON
API_KEY = os.environ["ANGEL_API_KEY"]
CLIENT_ID = os.environ["ANGEL_CLIENT_ID"]
PIN = os.environ["ANGEL_PIN"]
TOTP_KEY = os.environ["ANGEL_TOTP_KEY"]

IST = timezone(timedelta(hours=5, minutes=30))
LOT_SIZE = 65
MIN_PREMIUM = 20.0
MAX_PREMIUM = 200.0
ENTRY_INTERVAL_MIN = 5
HOLD_MINUTES = 30
POLL_SECONDS = 20
STRIKE_OFFSET_ITM = 250   # ATM - 250 (CE) / ATM + 250 (PE)
STRIKE_OFFSET_OTM = 750   # ATM + 750 (CE) / ATM - 750 (PE) -> max 42 strikes (1 API batch)

# Illustrative friction assumptions (verify via actual broker contract note)
BROK_PLUS_GST_RT = 47.20     # Rs 20 buy + Rs 20 sell + 18% GST
SLIPPAGE_PER_QTY_RT = 1.00   # Rs 0.50/qty entry + Rs 0.50/qty exit (Rs 65/lot)

if SESSION == "MORNING":
    ENTRY_START_HM = (9, 20)
    ENTRY_END_HM = (12, 15)
    FORCE_EXIT_HM = (12, 46)
    CSV_FILE = "morning_scan_log.csv"
else:
    ENTRY_START_HM = (12, 20)
    ENTRY_END_HM = (14, 55)
    FORCE_EXIT_HM = (15, 25)
    CSV_FILE = "afternoon_scan_log.csv"

SPOT_TOKEN_FALLBACK = "99926000"
MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"

CSV_HEADERS = [
    "Date", "Day", "Session", "Entry_Time", "Days_To_Expiry", "Expiry",
    "Side", "Symbol", "Strike", "Moneyness", "Premium_Bucket",
    "Entry_Spot", "Entry_LTP", "Capital_1Lot",
    "Opp_Symbol", "Opp_Entry_LTP", "Baseline_OI", "Baseline_Vol",
    "MFE_Pct", "MAE_Pct", "End_LTP", "End_Chg_Pct",
    "Spot_Diff_At_End", "Opp_Chg_Pct_At_End", "OI_Diff_Pct_At_End", "Vol_Added_At_End",
    "Hit_20_Flag", "Time_To_20_Min", "Spot_Diff_At_20", "Opp_Chg_Pct_At_20",
    "OI_Diff_Pct_At_20", "Vol_Added_At_20", "IV_Trap_At_20",
    "Rule_10_20_Result", "Rule_10_20_Exit_Min", "Rule_10_20_Gross_PnL", "Rule_10_20_Est_Net_PnL",
    "Rule_5_15_Result", "Rule_5_15_Exit_Min", "Rule_5_15_Gross_PnL", "Rule_5_15_Est_Net_PnL",
    "End_Reason"
]

def now_ist():
    return datetime.now(IST)

def hm_to_dt(today_date, hm):
    return datetime(today_date.year, today_date.month, today_date.day, hm[0], hm[1], tzinfo=IST)

def get_premium_bucket(ltp):
    if ltp < 50:
        return "20-50"
    if ltp < 100:
        return "50-100"
    if ltp < 150:
        return "100-150"
    return "150-200"

def get_moneyness(side, strike, spot_ltp):
    diff = (spot_ltp - strike) if side == "CE" else (strike - spot_ltp)
    if abs(diff) <= 25:
        return "ATM"
    return "ITM" if diff > 25 else "OTM"

def estimate_roundtrip_cost(entry_ltp, exit_ltp, qty=LOT_SIZE):
    sell_val = exit_ltp * qty
    turnover = (entry_ltp + exit_ltp) * qty
    est_statutory = sell_val * 0.001 + turnover * 0.0005  # rough estimate; verify via contract note
    est_slippage = SLIPPAGE_PER_QTY_RT * qty
    return round(BROK_PLUS_GST_RT + est_statutory + est_slippage, 2)

def login_angel():
    api = SmartConnect(api_key=API_KEY)
    totp = pyotp.TOTP(TOTP_KEY).now()
    res = api.generateSession(CLIENT_ID, PIN, totp)
    if not res or not res.get("status"):
        raise RuntimeError(f"SmartAPI login failed: {res}")
    print(f"[{SESSION}] SmartAPI login OK at {now_ist().strftime('%H:%M:%S')}")
    return api

def load_nifty_master(today_date):
    resp = requests.get(MASTER_URL, timeout=45)
    resp.raise_for_status()
    data = resp.json()

    spot_token = SPOT_TOKEN_FALLBACK
    options = []
    for item in data:
        if item.get("exch_seg") == "NSE" and item.get("symbol") == "Nifty 50":
            spot_token = str(item.get("token"))
        elif (
            item.get("exch_seg") == "NFO"
            and item.get("name") == "NIFTY"
            and item.get("instrumenttype") == "OPTIDX"
        ):
            exp_str = item.get("expiry", "").strip().upper()
            try:
                exp_date = datetime.strptime(exp_str, "%d%b%Y").date()
            except ValueError:
                continue
            if exp_date >= today_date:
                strike = float(item.get("strike", 0)) / 100.0
                sym = item.get("symbol", "")
                side = "CE" if sym.endswith("CE") else ("PE" if sym.endswith("PE") else "")
                if side:
                    options.append({
                        "token": str(item["token"]),
                        "symbol": sym,
                        "strike": strike,
                        "side": side,
                        "expiry": exp_date,
                        "expiry_str": exp_str,
                    })

    if not options:
        raise RuntimeError("No upcoming NIFTY options found in instrument master.")

    nearest_exp = min(x["expiry"] for x in options)
    chain = [x for x in options if x["expiry"] == nearest_exp]
    print(f"[{SESSION}] Loaded {len(chain)} strikes for expiry {nearest_exp}")
    return spot_token, nearest_exp, chain

def fetch_quotes(api, exchange_tokens):
    result = {}
    for exch, tokens in exchange_tokens.items():
        unique_tokens = list(dict.fromkeys([str(t) for t in tokens if t]))
        for i in range(0, len(unique_tokens), 45):
            chunk = unique_tokens[i:i + 45]
            try:
                res = api.getMarketData(mode="FULL", exchangeTokens={exch: chunk})
                if res and res.get("status") and res.get("data"):
                    for row in res["data"].get("fetched", []):
                        tok = str(row.get("symbolToken", ""))
                        if not tok:
                            continue
                        result[tok] = {
                            "ltp": float(row.get("ltp") or 0.0),
                            "oi": float(row.get("opnInterest", row.get("oi", 0)) or 0.0),
                            "vol": float(row.get("tradeVolume", row.get("volume", 0)) or 0.0),
                        }
            except Exception as e:
                print(f"[{SESSION}] Quote fetch error ({exch}): {e}")
            time.sleep(1.1)
    return result

def pick_all_in_range(api, spot_token, chain):
    spot_q = fetch_quotes(api, {"NSE": [spot_token]})
    if spot_token not in spot_q or spot_q[spot_token]["ltp"] <= 0:
        return None
    spot_ltp = spot_q[spot_token]["ltp"]
    atm = round(spot_ltp / 50.0) * 50.0

    # 21 CE + 21 PE = 42 strikes -> single FULL quote batch (<=45)
    ce_candidates = [
        x for x in chain
        if x["side"] == "CE" and atm - STRIKE_OFFSET_ITM <= x["strike"] <= atm + STRIKE_OFFSET_OTM
    ]
    pe_candidates = [
        x for x in chain
        if x["side"] == "PE" and atm - STRIKE_OFFSET_OTM <= x["strike"] <= atm + STRIKE_OFFSET_ITM
    ]
    basket = ce_candidates + pe_candidates
    quotes = fetch_quotes(api, {"NFO": [x["token"] for x in basket]})

    ce_list = [
        (quotes[x["token"]]["ltp"], x, quotes[x["token"]])
        for x in ce_candidates
        if x["token"] in quotes and MIN_PREMIUM <= quotes[x["token"]]["ltp"] <= MAX_PREMIUM
    ]
    pe_list = [
        (quotes[x["token"]]["ltp"], x, quotes[x["token"]])
        for x in pe_candidates
        if x["token"] in quotes and MIN_PREMIUM <= quotes[x["token"]]["ltp"] <= MAX_PREMIUM
    ]

    ce_list.sort(key=lambda t: t[0])
    pe_list.sort(key=lambda t: t[0])
    return spot_ltp, ce_list, pe_list

def find_closest_opp(ltp, opp_list):
    if not opp_list:
        return None
    return min(opp_list, key=lambda t: abs(t[0] - ltp))

def make_trade(entry_dt, expiry_date, spot_ltp, side_tuple, opp_tuple):
    ltp, meta, q = side_tuple
    if opp_tuple is not None:
        opp_ltp, opp_meta, _ = opp_tuple
        opp_symbol = opp_meta["symbol"]
        opp_token = opp_meta["token"]
    else:
        opp_ltp, opp_symbol, opp_token = 0.0, "", ""

    return {
        "date": entry_dt.strftime("%Y-%m-%d"),
        "day": entry_dt.strftime("%a"),
        "session": SESSION,
        "entry_dt": entry_dt,
        "entry_time": entry_dt.strftime("%H:%M:%S"),
        "dte": (expiry_date - entry_dt.date()).days,
        "expiry": meta["expiry_str"],
        "side": meta["side"],
        "symbol": meta["symbol"],
        "token": meta["token"],
        "strike": meta["strike"],
        "moneyness": get_moneyness(meta["side"], meta["strike"], spot_ltp),
        "bucket": get_premium_bucket(ltp),
        "entry_spot": spot_ltp,
        "entry_ltp": ltp,
        "opp_symbol": opp_symbol,
        "opp_token": opp_token,
        "opp_entry_ltp": opp_ltp,
        "base_oi": q["oi"],
        "base_vol": q["vol"],
        "last_ltp": ltp,
        "last_oi": q["oi"],
        "last_vol": q["vol"],
        "last_opp_ltp": opp_ltp,
        "last_spot": spot_ltp,
        "max_ltp": ltp,
        "min_ltp": ltp,
        "hit_20": False,
        "at_20": {},
        "r10_20": None,
        "r5_15": None,
        "deadline": entry_dt + timedelta(minutes=HOLD_MINUTES),
    }

def pct_change(cur, base):
    return ((cur - base) / base) * 100.0 if base > 0 else 0.0

def signed_spot_diff(side, cur_spot, entry_spot):
    return (cur_spot - entry_spot) if side == "CE" else (entry_spot - cur_spot)

def update_trade(tr, cur_dt, spot_ltp, leg_q, opp_q):
    cur_ltp = leg_q["ltp"]
    if cur_ltp <= 0:
        return
    tr["last_ltp"] = cur_ltp
    tr["last_oi"] = leg_q["oi"]
    tr["last_vol"] = leg_q["vol"]
    tr["last_spot"] = spot_ltp
    if opp_q and opp_q["ltp"] > 0:
        tr["last_opp_ltp"] = opp_q["ltp"]

    if cur_ltp > tr["max_ltp"]:
        tr["max_ltp"] = cur_ltp
    if cur_ltp < tr["min_ltp"]:
        tr["min_ltp"] = cur_ltp

    chg_pct = pct_change(cur_ltp, tr["entry_ltp"])
    opp_chg = pct_change(tr["last_opp_ltp"], tr["opp_entry_ltp"]) if tr["opp_entry_ltp"] > 0 else 0.0
    oi_chg = pct_change(leg_q["oi"], tr["base_oi"])
    vol_add = max(0.0, leg_q["vol"] - tr["base_vol"])
    spot_fav = signed_spot_diff(tr["side"], spot_ltp, tr["entry_spot"])
    mins_elapsed = (cur_dt - tr["entry_dt"]).total_seconds() / 60.0

    # Capture OI, Volume, Spot & Opposite-leg change on first +20% jump
    if (not tr["hit_20"]) and chg_pct >= 20.0:
        tr["hit_20"] = True
        tr["at_20"] = {
            "min": round(mins_elapsed, 2),
            "spot_diff": round(spot_fav, 2),
            "opp_chg": round(opp_chg, 2),
            "oi_chg": round(oi_chg, 2),
            "vol_add": int(vol_add),
            "iv_trap": ("YES" if opp_chg > 0 else "NO") if tr["opp_entry_ltp"] > 0 else "NA",
        }

    # Simulated Rule 1: -10% SL vs +20% Target
    if tr["r10_20"] is None:
        if chg_pct <= -10.0:
            tr["r10_20"] = ("SL_10", round(mins_elapsed, 2), cur_ltp)
        elif chg_pct >= 20.0:
            tr["r10_20"] = ("TARGET_20", round(mins_elapsed, 2), cur_ltp)

    # Simulated Rule 2: -5% SL vs +15% Target
    if tr["r5_15"] is None:
        if chg_pct <= -5.0:
            tr["r5_15"] = ("SL_5", round(mins_elapsed, 2), cur_ltp)
        elif chg_pct >= 15.0:
            tr["r5_15"] = ("TARGET_15", round(mins_elapsed, 2), cur_ltp)

def finalize_row(tr, end_reason):
    end_ltp = tr["last_ltp"]
    end_chg = pct_change(end_ltp, tr["entry_ltp"])
    mfe = pct_change(tr["max_ltp"], tr["entry_ltp"])
    mae = pct_change(tr["min_ltp"], tr["entry_ltp"])
    opp_chg_end = pct_change(tr["last_opp_ltp"], tr["opp_entry_ltp"]) if tr["opp_entry_ltp"] > 0 else 0.0
    oi_chg_end = pct_change(tr["last_oi"], tr["base_oi"])
    vol_add_end = int(max(0.0, tr["last_vol"] - tr["base_vol"]))
    spot_fav_end = signed_spot_diff(tr["side"], tr["last_spot"], tr["entry_spot"])

    r10 = tr["r10_20"] or ("HOLD_EXIT", HOLD_MINUTES, end_ltp)
    r5 = tr["r5_15"] or ("HOLD_EXIT", HOLD_MINUTES, end_ltp)

    gross_10 = round((r10[2] - tr["entry_ltp"]) * LOT_SIZE, 2)
    net_10 = round(gross_10 - estimate_roundtrip_cost(tr["entry_ltp"], r10[2]), 2)
    gross_5 = round((r5[2] - tr["entry_ltp"]) * LOT_SIZE, 2)
    net_5 = round(gross_5 - estimate_roundtrip_cost(tr["entry_ltp"], r5[2]), 2)
    at20 = tr["at_20"]

    return {
        "Date": tr["date"],
        "Day": tr["day"],
        "Session": tr["session"],
        "Entry_Time": tr["entry_time"],
        "Days_To_Expiry": tr["dte"],
        "Expiry": tr["expiry"],
        "Side": tr["side"],
        "Symbol": tr["symbol"],
        "Strike": tr["strike"],
        "Moneyness": tr["moneyness"],
        "Premium_Bucket": tr["bucket"],
        "Entry_Spot": round(tr["entry_spot"], 2),
        "Entry_LTP": round(tr["entry_ltp"], 2),
        "Capital_1Lot": round(tr["entry_ltp"] * LOT_SIZE, 2),
        "Opp_Symbol": tr["opp_symbol"],
        "Opp_Entry_LTP": round(tr["opp_entry_ltp"], 2),
        "Baseline_OI": int(tr["base_oi"]),
        "Baseline_Vol": int(tr["base_vol"]),
        "MFE_Pct": round(mfe, 2),
        "MAE_Pct": round(mae, 2),
        "End_LTP": round(end_ltp, 2),
        "End_Chg_Pct": round(end_chg, 2),
        "Spot_Diff_At_End": round(spot_fav_end, 2),
        "Opp_Chg_Pct_At_End": round(opp_chg_end, 2),
        "OI_Diff_Pct_At_End": round(oi_chg_end, 2),
        "Vol_Added_At_End": vol_add_end,
        "Hit_20_Flag": "YES" if tr["hit_20"] else "NO",
        "Time_To_20_Min": at20.get("min", ""),
        "Spot_Diff_At_20": at20.get("spot_diff", ""),
        "Opp_Chg_Pct_At_20": at20.get("opp_chg", ""),
        "OI_Diff_Pct_At_20": at20.get("oi_chg", ""),
        "Vol_Added_At_20": at20.get("vol_add", ""),
        "IV_Trap_At_20": at20.get("iv_trap", ""),
        "Rule_10_20_Result": r10[0],
        "Rule_10_20_Exit_Min": r10[1],
        "Rule_10_20_Gross_PnL": gross_10,
        "Rule_10_20_Est_Net_PnL": net_10,
        "Rule_5_15_Result": r5[0],
        "Rule_5_15_Exit_Min": r5[1],
        "Rule_5_15_Gross_PnL": gross_5,
        "Rule_5_15_Est_Net_PnL": net_5,
        "End_Reason": end_reason,
    }

def append_rows_csv(rows):
    if not rows:
        return
    file_exists = os.path.isfile(CSV_FILE) and os.path.getsize(CSV_FILE) > 0
    with open(CSV_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)

def build_entry_slots(today_date):
    slots = []
    cur = hm_to_dt(today_date, ENTRY_START_HM)
    end = hm_to_dt(today_date, ENTRY_END_HM)
    while cur <= end:
        slots.append(cur)
        cur += timedelta(minutes=ENTRY_INTERVAL_MIN)
    return slots

def main():
    start_now = now_ist()
    if start_now.weekday() >= 5:
        print(f"[{SESSION}] Weekend ({start_now.strftime('%a')}). Exiting.")
        return

    today_date = start_now.date()
    force_exit_dt = hm_to_dt(today_date, FORCE_EXIT_HM)
    entry_slots = build_entry_slots(today_date)
    slot_idx = 0

    api = login_angel()
    spot_token, nearest_exp, chain = load_nifty_master(today_date)

    active = []
    completed_count = 0
    last_spot = 0.0

    print(f"[{SESSION}] Started (Rs {int(MIN_PREMIUM)}-{int(MAX_PREMIUM)} all strikes). Slots: {len(entry_slots)} | Force exit: {force_exit_dt.strftime('%H:%M')}")

    while True:
        cur = now_ist()
        if cur >= force_exit_dt:
            break

        # Skip stale slots (>2 min late)
        while slot_idx < len(entry_slots) and cur > entry_slots[slot_idx] + timedelta(minutes=2):
            slot_idx += 1

        # Open ALL CE & PE premiums between Rs 20 and Rs 200 every 5 minutes
        if slot_idx < len(entry_slots) and cur >= entry_slots[slot_idx]:
            picked = pick_all_in_range(api, spot_token, chain)
            if picked:
                spot_ltp, ce_list, pe_list = picked
                last_spot = spot_ltp
                added = 0
                for ce_t in ce_list:
                    opp = find_closest_opp(ce_t[0], pe_list)
                    active.append(make_trade(cur, nearest_exp, spot_ltp, ce_t, opp))
                    added += 1
                for pe_t in pe_list:
                    opp = find_closest_opp(pe_t[0], ce_list)
                    active.append(make_trade(cur, nearest_exp, spot_ltp, pe_t, opp))
                    added += 1
                print(
                    f"[{SESSION}] {cur.strftime('%H:%M:%S')} SLOT | Spot {spot_ltp:.1f} | "
                    f"CE: {len(ce_list)} | PE: {len(pe_list)} | Added: {added} | Active: {len(active)}"
                )
            else:
                print(f"[{SESSION}] {cur.strftime('%H:%M:%S')} Skipped slot (spot quote unavailable)")
            slot_idx += 1

        # Poll all active unique tokens in batched FULL quote requests
        if active:
            nfo_tokens = []
            for tr in active:
                nfo_tokens.append(tr["token"])
                if tr["opp_token"]:
                    nfo_tokens.append(tr["opp_token"])

            quotes = fetch_quotes(api, {"NSE": [spot_token], "NFO": nfo_tokens})
            if spot_token in quotes and quotes[spot_token]["ltp"] > 0:
                last_spot = quotes[spot_token]["ltp"]

            still_active = []
            finished_rows = []
            for tr in active:
                leg_q = quotes.get(tr["token"])
                opp_q = quotes.get(tr["opp_token"]) if tr["opp_token"] else None
                if leg_q and last_spot > 0:
                    update_trade(tr, cur, last_spot, leg_q, opp_q)

                if cur >= tr["deadline"]:
                    finished_rows.append(finalize_row(tr, "HOLD_30M_END"))
                else:
                    still_active.append(tr)

            if finished_rows:
                append_rows_csv(finished_rows)
                completed_count += len(finished_rows)
                print(f"[{SESSION}] Logged {len(finished_rows)} rows (total: {completed_count})")
            active = still_active

        time.sleep(POLL_SECONDS)

    # Flush remaining open trades at force exit
    if active:
        nfo_tokens = []
        for tr in active:
            nfo_tokens.append(tr["token"])
            if tr["opp_token"]:
                nfo_tokens.append(tr["opp_token"])
        quotes = fetch_quotes(api, {"NSE": [spot_token], "NFO": nfo_tokens})
        if spot_token in quotes and quotes[spot_token]["ltp"] > 0:
            last_spot = quotes[spot_token]["ltp"]
        for tr in active:
            leg_q = quotes.get(tr["token"])
            opp_q = quotes.get(tr["opp_token"]) if tr["opp_token"] else None
            if leg_q and last_spot > 0:
                update_trade(tr, now_ist(), last_spot, leg_q, opp_q)
        final_rows = [finalize_row(tr, "SESSION_EXIT") for tr in active]
        append_rows_csv(final_rows)
        completed_count += len(final_rows)

    print(f"[{SESSION}] Completed! Total rows saved to {CSV_FILE}: {completed_count}")

if __name__ == "__main__":
    main()
    
