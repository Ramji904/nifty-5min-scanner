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
LOT_SIZE = 65  # Confirmed NSE Nifty 50 lot size (Dec 2026 - Feb 2027)
MIN_PREMIUM = 20.0
MAX_PREMIUM = 200.0
ENTRY_INTERVAL_MIN = 5
HOLD_MINUTES = 30
POLL_SECONDS = 20
STRIKE_OFFSET_ITM = 250   # ATM - 250 (CE) / ATM + 250 (PE)
STRIKE_OFFSET_OTM = 750   # ATM + 750 (CE) / ATM - 750 (PE) -> max 42 strikes (1 API batch)

# Post-+20% breakout test thresholds (relative to Trig_20_LTP)
POST20_TARGET_PCT = 20.0
POST20_SL_PCT = -10.0

# NSE Trading Holidays to skip (YYYY-MM-DD)
# 2026-12-25 confirmed NSE holiday; 2027-01-26 expected (verify official 2027 NSE circular once released)
MARKET_HOLIDAYS = {
    "2026-12-25",  # Christmas
    "2027-01-26",  # Republic Day (verify official 2027 NSE circular)
}

# Cost assumptions (updated for Apr 1, 2026 STT & Mar 1, 2026 NSE txn charges; verify via contract note)
BROKERAGE_RT = 40.00           # Rs 20 buy + Rs 20 sell per executed order
STT_SELL_RATE = 0.0015         # 0.15% on sell-side options premium (effective Apr 1, 2026)
EXCH_TXN_RATE = 0.0003553      # ~Rs 3,553/Cr each side (eff. Mar 1, 2026)
SEBI_FEE_RATE = 0.000001       # Rs 10/Cr turnover
STAMP_BUY_RATE = 0.00003       # 0.003% buy side
GST_RATE = 0.18                # 18% on brokerage + exchange txn + SEBI fee
SLIPPAGE_PER_QTY_RT = 1.00     # Illustrative Rs 0.50/qty entry + Rs 0.50/qty exit (Rs 65/lot)

if SESSION == "MORNING":
    ENTRY_START_HM = (9, 20)
    ENTRY_END_HM = (12, 15)
    FORCE_EXIT_HM = (12, 46)
    CSV_FILE = "morning_scan_log_v3.csv"
else:
    ENTRY_START_HM = (12, 20)
    ENTRY_END_HM = (14, 55)
    FORCE_EXIT_HM = (15, 25)
    CSV_FILE = "afternoon_scan_log_v3.csv"

SPOT_TOKEN_FALLBACK = "99926000"
MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"

CSV_HEADERS = [
    # Core V2 columns (60)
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
    "End_Reason",
    "Trig_20_LTP", "Post20_MFE_Pct", "Post20_MAE_Pct", "Post20_Time_To_MFE_Min",
    "Post20_Time_To_MAE_Min", "Post20_End_Chg_Pct", "Post20_First_Move",
    "Time_To_MFE_Min", "Time_To_MAE_Min", "MFE_MAE_Order",
    "Chg_5m_Pct", "Chg_10m_Pct", "Chg_15m_Pct",
    "ATM_Straddle_Entry", "ATM_Straddle_End", "ATM_Straddle_Chg_Pct",
    "Poll_Count", "Max_Poll_Gap_Sec",
    # V3 Additions (23 columns -> Total 83)
    "Expiry_Type",
    "Spot_Day_Open", "Spot_Day_High", "Spot_Day_Low", "Spot_Prev_Close", "Spot_Chg_From_Open_Pct",
    "Opt_Day_Open", "Opt_Day_High", "Opt_Day_Low", "Opt_Avg_Price", "Opt_Vs_VWAP_Pct",
    "Entry_Best_Bid", "Entry_Best_Ask", "Entry_Spread_Pct",
    "Entry_Tot_Buy_Qty", "Entry_Tot_Sell_Qty", "Exit_Spread_Pct",
    "Spot_Move_Prev_5m_Pts", "Spot_Move_Prev_15m_Pts",
    "Basket_PCR_OI", "Basket_PCR_Vol",
    "Trig_20_Chg_Pct", "Rule_10_20_Est_Charges",
]

_printed_keys = set()

def now_ist():
    return datetime.now(IST)

def hm_to_dt(today_date, hm):
    return datetime(today_date.year, today_date.month, today_date.day, hm[0], hm[1], tzinfo=IST)

def safe_float(val, default=0.0):
    try:
        return float(val) if val is not None and val != "" else default
    except (TypeError, ValueError):
        return default

def fmt_pos(val, digits=2):
    return round(val, digits) if val and val > 0 else ""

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

def calc_trade_charges(entry_ltp, exit_ltp, qty=LOT_SIZE):
    buy_val = entry_ltp * qty
    sell_val = exit_ltp * qty
    turnover = buy_val + sell_val
    stt = sell_val * STT_SELL_RATE
    exch_txn = turnover * EXCH_TXN_RATE
    sebi_fee = turnover * SEBI_FEE_RATE
    stamp_duty = buy_val * STAMP_BUY_RATE
    gst = GST_RATE * (BROKERAGE_RT + exch_txn + sebi_fee)
    return round(BROKERAGE_RT + stt + exch_txn + sebi_fee + stamp_duty + gst, 2)

def estimate_roundtrip_cost(entry_ltp, exit_ltp, qty=LOT_SIZE):
    charges = calc_trade_charges(entry_ltp, exit_ltp, qty)
    est_slippage = SLIPPAGE_PER_QTY_RT * qty
    return round(charges + est_slippage, 2)

def extract_top_depth(row, side_key):
    depth = row.get("depth")
    if not isinstance(depth, dict):
        return 0.0
    levels = depth.get(side_key)
    if not isinstance(levels, list) or not levels:
        return 0.0
    top = levels[0]
    if not isinstance(top, dict):
        return 0.0
    return safe_float(top.get("price"), 0.0)

def calc_spread_pct(bid, ask, ltp):
    if bid > 0 and ask > 0 and ask >= bid and ltp > 0:
        return round(((ask - bid) / ltp) * 100.0, 2)
    return ""

def login_angel(retries=3):
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            api = SmartConnect(api_key=API_KEY)
            totp = pyotp.TOTP(TOTP_KEY).now()
            res = api.generateSession(CLIENT_ID, PIN, totp)
            if res and res.get("status"):
                print(f"[{SESSION}] SmartAPI login OK at {now_ist().strftime('%H:%M:%S')} (attempt {attempt})")
                return api
            last_err = RuntimeError(f"SmartAPI login failed: {res}")
        except Exception as e:
            last_err = e
        print(f"[{SESSION}] Login attempt {attempt}/{retries} failed: {last_err}")
        if attempt < retries:
            time.sleep(8)
    raise last_err

def load_nifty_master(today_date, retries=3):
    last_err = None
    data = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(MASTER_URL, timeout=45)
            resp.raise_for_status()
            data = resp.json()
            break
        except Exception as e:
            last_err = e
            print(f"[{SESSION}] Master download attempt {attempt}/{retries} failed: {e}")
            if attempt < retries:
                time.sleep(5)
    if data is None:
        raise last_err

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

    all_exp_dates = sorted({x["expiry"] for x in options})
    nearest_exp = all_exp_dates[0]
    same_month_exps = [d for d in all_exp_dates if d.year == nearest_exp.year and d.month == nearest_exp.month]
    expiry_type = "MONTHLY" if nearest_exp == max(same_month_exps) else "WEEKLY"
    chain = [x for x in options if x["expiry"] == nearest_exp]
    print(f"[{SESSION}] Loaded {len(chain)} strikes for expiry {nearest_exp} ({expiry_type})")
    return spot_token, nearest_exp, expiry_type, chain

def fetch_quotes(api, exchange_tokens, retries=2):
    result = {}
    for exch, tokens in exchange_tokens.items():
        unique_tokens = list(dict.fromkeys([str(t) for t in tokens if t]))
        for i in range(0, len(unique_tokens), 45):
            chunk = unique_tokens[i:i + 45]
            for attempt in range(1, retries + 1):
                try:
                    res = api.getMarketData(mode="FULL", exchangeTokens={exch: chunk})
                    if res and res.get("status") and res.get("data"):
                        fetched = res["data"].get("fetched") or []
                        for row in fetched:
                            if exch not in _printed_keys:
                                _printed_keys.add(exch)
                                print(f"[{SESSION}] SAMPLE_{exch}_KEYS: {list(row.keys())}")
                                depth = row.get("depth")
                                if isinstance(depth, dict) and depth.get("buy"):
                                    print(f"[{SESSION}] SAMPLE_{exch}_DEPTH_BUY0: {depth['buy'][0]}")
                            tok = str(row.get("symbolToken", ""))
                            if not tok:
                                continue
                            result[tok] = {
                                "ltp": safe_float(row.get("ltp"), 0.0),
                                "oi": safe_float(row.get("opnInterest", row.get("oi", 0)), 0.0),
                                "vol": safe_float(row.get("tradeVolume", row.get("volume", 0)), 0.0),
                                "open": safe_float(row.get("open"), 0.0),
                                "high": safe_float(row.get("high"), 0.0),
                                "low": safe_float(row.get("low"), 0.0),
                                "close": safe_float(row.get("close"), 0.0),
                                "avg_price": safe_float(row.get("avgPrice"), 0.0),
                                "tot_buy_qty": safe_float(row.get("totBuyQuan"), 0.0),
                                "tot_sell_qty": safe_float(row.get("totSellQuan"), 0.0),
                                "bid": extract_top_depth(row, "buy"),
                                "ask": extract_top_depth(row, "sell"),
                            }
                        break
                    else:
                        print(f"[{SESSION}] Quote fetch non-OK ({exch}, try {attempt}/{retries}): {str(res)[:200]}")
                except Exception as e:
                    print(f"[{SESSION}] Quote fetch error ({exch}, try {attempt}/{retries}): {e}")
                if attempt < retries:
                    time.sleep(1.5)
            time.sleep(1.1)
    return result

def pick_all_in_range(api, spot_token, chain):
    spot_res = fetch_quotes(api, {"NSE": [spot_token]})
    if spot_token not in spot_res or spot_res[spot_token]["ltp"] <= 0:
        return None
    spot_q = spot_res[spot_token]
    spot_ltp = spot_q["ltp"]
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

    # Basket PCR across the fetched CE/PE option chain (zero extra API calls)
    ce_oi = sum(quotes[x["token"]]["oi"] for x in ce_candidates if x["token"] in quotes)
    pe_oi = sum(quotes[x["token"]]["oi"] for x in pe_candidates if x["token"] in quotes)
    ce_vol = sum(quotes[x["token"]]["vol"] for x in ce_candidates if x["token"] in quotes)
    pe_vol = sum(quotes[x["token"]]["vol"] for x in pe_candidates if x["token"] in quotes)
    pcr_info = {
        "oi": round(pe_oi / ce_oi, 3) if ce_oi > 0 else "",
        "vol": round(pe_vol / ce_vol, 3) if ce_vol > 0 else "",
    }

    atm_ce = next((x for x in ce_candidates if x["strike"] == atm), None)
    atm_pe = next((x for x in pe_candidates if x["strike"] == atm), None)
    atm_ce_tok = atm_ce["token"] if atm_ce else ""
    atm_pe_tok = atm_pe["token"] if atm_pe else ""
    atm_ce_ltp = quotes[atm_ce_tok]["ltp"] if atm_ce_tok in quotes else 0.0
    atm_pe_ltp = quotes[atm_pe_tok]["ltp"] if atm_pe_tok in quotes else 0.0
    atm_sum = round(atm_ce_ltp + atm_pe_ltp, 2) if (atm_ce_ltp > 0 and atm_pe_ltp > 0) else 0.0
    atm_info = {"ce_tok": atm_ce_tok, "pe_tok": atm_pe_tok, "entry_sum": atm_sum}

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
    return spot_q, ce_list, pe_list, atm_info, pcr_info

def find_closest_opp(ltp, opp_list):
    if not opp_list:
        return None
    return min(opp_list, key=lambda t: abs(t[0] - ltp))

def make_trade(entry_dt, expiry_date, expiry_type, spot_q, side_tuple, opp_tuple, atm_info, pcr_info, prev_5m, prev_15m):
    spot_ltp = spot_q["ltp"]
    ltp, meta, q = side_tuple
    if opp_tuple is not None:
        opp_ltp, opp_meta, _ = opp_tuple
        opp_symbol = opp_meta["symbol"]
        opp_token = opp_meta["token"]
    else:
        opp_ltp, opp_symbol, opp_token = 0.0, "", ""

    atm_info = atm_info or {}
    atm_entry_sum = safe_float(atm_info.get("entry_sum"), 0.0)
    pcr_info = pcr_info or {}

    return {
        "date": entry_dt.strftime("%Y-%m-%d"),
        "day": entry_dt.strftime("%a"),
        "session": SESSION,
        "entry_dt": entry_dt,
        "entry_time": entry_dt.strftime("%H:%M:%S"),
        "dte": (expiry_date - entry_dt.date()).days,
        "expiry": meta["expiry_str"],
        "expiry_type": expiry_type,
        "side": meta["side"],
        "symbol": meta["symbol"],
        "token": meta["token"],
        "strike": meta["strike"],
        "moneyness": get_moneyness(meta["side"], meta["strike"], spot_ltp),
        "bucket": get_premium_bucket(ltp),
        "entry_spot": spot_ltp,
        "spot_open": spot_q["open"],
        "spot_high": spot_q["high"],
        "spot_low": spot_q["low"],
        "spot_close": spot_q["close"],
        "entry_ltp": ltp,
        "opt_open": q["open"],
        "opt_high": q["high"],
        "opt_low": q["low"],
        "opt_avg_price": q["avg_price"],
        "entry_bid": q["bid"],
        "entry_ask": q["ask"],
        "entry_tot_buy_qty": q["tot_buy_qty"],
        "entry_tot_sell_qty": q["tot_sell_qty"],
        "last_bid": q["bid"],
        "last_ask": q["ask"],
        "prev_5m_pts": prev_5m,
        "prev_15m_pts": prev_15m,
        "pcr_oi": pcr_info.get("oi", ""),
        "pcr_vol": pcr_info.get("vol", ""),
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
        "mfe_min": 0.0,
        "mae_min": 0.0,
        "chg_5m": None,
        "chg_10m": None,
        "chg_15m": None,
        "atm_ce_tok": atm_info.get("ce_tok", ""),
        "atm_pe_tok": atm_info.get("pe_tok", ""),
        "atm_entry_sum": atm_entry_sum,
        "atm_last_sum": atm_entry_sum,
        "poll_count": 0,
        "last_poll_dt": entry_dt,
        "max_poll_gap_sec": 0.0,
        "hit_20": False,
        "at_20": {},
        "trig_20_ltp": None,
        "trig_20_dt": None,
        "post20_max_ltp": None,
        "post20_min_ltp": None,
        "post20_mfe_min": 0.0,
        "post20_mae_min": 0.0,
        "post20_first_move": "",
        "r10_20": None,
        "r5_15": None,
        "deadline": entry_dt + timedelta(minutes=HOLD_MINUTES),
    }

def pct_change(cur, base):
    return ((cur - base) / base) * 100.0 if base > 0 else 0.0

def signed_spot_diff(side, cur_spot, entry_spot):
    return (cur_spot - entry_spot) if side == "CE" else (entry_spot - cur_spot)

def update_trade(tr, cur_dt, spot_ltp, leg_q, opp_q, atm_ce_q=None, atm_pe_q=None):
    cur_ltp = leg_q["ltp"]
    if cur_ltp <= 0:
        return

    gap_sec = (cur_dt - tr["last_poll_dt"]).total_seconds()
    if gap_sec > tr["max_poll_gap_sec"]:
        tr["max_poll_gap_sec"] = gap_sec
    tr["last_poll_dt"] = cur_dt
    tr["poll_count"] += 1

    tr["last_ltp"] = cur_ltp
    tr["last_oi"] = leg_q["oi"]
    tr["last_vol"] = leg_q["vol"]
    tr["last_bid"] = leg_q["bid"]
    tr["last_ask"] = leg_q["ask"]
    tr["last_spot"] = spot_ltp
    if opp_q and opp_q["ltp"] > 0:
        tr["last_opp_ltp"] = opp_q["ltp"]

    if atm_ce_q and atm_pe_q and atm_ce_q["ltp"] > 0 and atm_pe_q["ltp"] > 0:
        tr["atm_last_sum"] = atm_ce_q["ltp"] + atm_pe_q["ltp"]

    mins_elapsed = (cur_dt - tr["entry_dt"]).total_seconds() / 60.0
    if cur_ltp > tr["max_ltp"]:
        tr["max_ltp"] = cur_ltp
        tr["mfe_min"] = mins_elapsed
    if cur_ltp < tr["min_ltp"]:
        tr["min_ltp"] = cur_ltp
        tr["mae_min"] = mins_elapsed

    chg_pct = pct_change(cur_ltp, tr["entry_ltp"])
    if tr["chg_5m"] is None and mins_elapsed >= 5.0:
        tr["chg_5m"] = round(chg_pct, 2)
    if tr["chg_10m"] is None and mins_elapsed >= 10.0:
        tr["chg_10m"] = round(chg_pct, 2)
    if tr["chg_15m"] is None and mins_elapsed >= 15.0:
        tr["chg_15m"] = round(chg_pct, 2)

    opp_chg = pct_change(tr["last_opp_ltp"], tr["opp_entry_ltp"]) if tr["opp_entry_ltp"] > 0 else 0.0
    oi_chg = pct_change(leg_q["oi"], tr["base_oi"])
    vol_add = max(0.0, leg_q["vol"] - tr["base_vol"])
    spot_fav = signed_spot_diff(tr["side"], spot_ltp, tr["entry_spot"])

    # Capture snapshot & start post-breakout tracking on first +20% jump
    if (not tr["hit_20"]) and chg_pct >= 20.0:
        tr["hit_20"] = True
        tr["trig_20_ltp"] = cur_ltp
        tr["trig_20_dt"] = cur_dt
        tr["post20_max_ltp"] = cur_ltp
        tr["post20_min_ltp"] = cur_ltp
        tr["post20_mfe_min"] = 0.0
        tr["post20_mae_min"] = 0.0
        tr["at_20"] = {
            "min": round(mins_elapsed, 2),
            "spot_diff": round(spot_fav, 2),
            "opp_chg": round(opp_chg, 2),
            "oi_chg": round(oi_chg, 2),
            "vol_add": int(vol_add),
            "iv_trap": ("YES" if opp_chg > 0 else "NO") if tr["opp_entry_ltp"] > 0 else "NA",
        }
    elif tr["hit_20"] and tr["trig_20_ltp"]:
        p_chg = pct_change(cur_ltp, tr["trig_20_ltp"])
        p_mins = (cur_dt - tr["trig_20_dt"]).total_seconds() / 60.0
        if cur_ltp > tr["post20_max_ltp"]:
            tr["post20_max_ltp"] = cur_ltp
            tr["post20_mfe_min"] = p_mins
        if cur_ltp < tr["post20_min_ltp"]:
            tr["post20_min_ltp"] = cur_ltp
            tr["post20_mae_min"] = p_mins
        if not tr["post20_first_move"]:
            if p_chg >= POST20_TARGET_PCT:
                tr["post20_first_move"] = "UP_FIRST"
            elif p_chg <= POST20_SL_PCT:
                tr["post20_first_move"] = "DOWN_FIRST"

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

    charges_10 = calc_trade_charges(tr["entry_ltp"], r10[2])
    gross_10 = round((r10[2] - tr["entry_ltp"]) * LOT_SIZE, 2)
    net_10 = round(gross_10 - estimate_roundtrip_cost(tr["entry_ltp"], r10[2]), 2)
    gross_5 = round((r5[2] - tr["entry_ltp"]) * LOT_SIZE, 2)
    net_5 = round(gross_5 - estimate_roundtrip_cost(tr["entry_ltp"], r5[2]), 2)
    at20 = tr["at_20"]

    went_up = tr["max_ltp"] > tr["entry_ltp"]
    went_down = tr["min_ltp"] < tr["entry_ltp"]
    if went_up and not went_down:
        mfe_mae_order = "MFE_FIRST"
    elif went_down and not went_up:
        mfe_mae_order = "MAE_FIRST"
    elif (not went_up) and (not went_down):
        mfe_mae_order = "SAME"
    elif tr["mfe_min"] < tr["mae_min"]:
        mfe_mae_order = "MFE_FIRST"
    elif tr["mae_min"] < tr["mfe_min"]:
        mfe_mae_order = "MAE_FIRST"
    else:
        mfe_mae_order = "SAME"

    if tr["hit_20"] and tr["trig_20_ltp"]:
        trig_20_out = round(tr["trig_20_ltp"], 2)
        trig_20_chg = round(pct_change(tr["trig_20_ltp"], tr["entry_ltp"]), 2)
        p20_mfe = round(pct_change(tr["post20_max_ltp"], tr["trig_20_ltp"]), 2)
        p20_mae = round(pct_change(tr["post20_min_ltp"], tr["trig_20_ltp"]), 2)
        p20_mfe_min = round(tr["post20_mfe_min"], 2)
        p20_mae_min = round(tr["post20_mae_min"], 2)
        p20_end = round(pct_change(end_ltp, tr["trig_20_ltp"]), 2)
        p20_first = tr["post20_first_move"] or "NONE"
    else:
        trig_20_out, trig_20_chg, p20_mfe, p20_mae, p20_mfe_min, p20_mae_min, p20_end, p20_first = (
            "", "", "", "", "", "", "", ""
        )

    if tr["atm_entry_sum"] > 0 and tr["atm_last_sum"] > 0:
        atm_entry_out = round(tr["atm_entry_sum"], 2)
        atm_end_out = round(tr["atm_last_sum"], 2)
        atm_chg_out = round(pct_change(tr["atm_last_sum"], tr["atm_entry_sum"]), 2)
    else:
        atm_entry_out, atm_end_out, atm_chg_out = "", "", ""

    spot_open_chg = round(pct_change(tr["entry_spot"], tr["spot_open"]), 2) if tr["spot_open"] > 0 else ""
    opt_vwap_chg = round(pct_change(tr["entry_ltp"], tr["opt_avg_price"]), 2) if tr["opt_avg_price"] > 0 else ""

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
        "Trig_20_LTP": trig_20_out,
        "Post20_MFE_Pct": p20_mfe,
        "Post20_MAE_Pct": p20_mae,
        "Post20_Time_To_MFE_Min": p20_mfe_min,
        "Post20_Time_To_MAE_Min": p20_mae_min,
        "Post20_End_Chg_Pct": p20_end,
        "Post20_First_Move": p20_first,
        "Time_To_MFE_Min": round(tr["mfe_min"], 2),
        "Time_To_MAE_Min": round(tr["mae_min"], 2),
        "MFE_MAE_Order": mfe_mae_order,
        "Chg_5m_Pct": tr["chg_5m"] if tr["chg_5m"] is not None else "",
        "Chg_10m_Pct": tr["chg_10m"] if tr["chg_10m"] is not None else "",
        "Chg_15m_Pct": tr["chg_15m"] if tr["chg_15m"] is not None else "",
        "ATM_Straddle_Entry": atm_entry_out,
        "ATM_Straddle_End": atm_end_out,
        "ATM_Straddle_Chg_Pct": atm_chg_out,
        "Poll_Count": tr["poll_count"],
        "Max_Poll_Gap_Sec": round(tr["max_poll_gap_sec"], 1),
        "Expiry_Type": tr["expiry_type"],
        "Spot_Day_Open": fmt_pos(tr["spot_open"]),
        "Spot_Day_High": fmt_pos(tr["spot_high"]),
        "Spot_Day_Low": fmt_pos(tr["spot_low"]),
        "Spot_Prev_Close": fmt_pos(tr["spot_close"]),
        "Spot_Chg_From_Open_Pct": spot_open_chg,
        "Opt_Day_Open": fmt_pos(tr["opt_open"]),
        "Opt_Day_High": fmt_pos(tr["opt_high"]),
        "Opt_Day_Low": fmt_pos(tr["opt_low"]),
        "Opt_Avg_Price": fmt_pos(tr["opt_avg_price"]),
        "Opt_Vs_VWAP_Pct": opt_vwap_chg,
        "Entry_Best_Bid": fmt_pos(tr["entry_bid"]),
        "Entry_Best_Ask": fmt_pos(tr["entry_ask"]),
        "Entry_Spread_Pct": calc_spread_pct(tr["entry_bid"], tr["entry_ask"], tr["entry_ltp"]),
        "Entry_Tot_Buy_Qty": int(tr["entry_tot_buy_qty"]) if tr["entry_tot_buy_qty"] > 0 else "",
        "Entry_Tot_Sell_Qty": int(tr["entry_tot_sell_qty"]) if tr["entry_tot_sell_qty"] > 0 else "",
        "Exit_Spread_Pct": calc_spread_pct(tr["last_bid"], tr["last_ask"], end_ltp),
        "Spot_Move_Prev_5m_Pts": tr["prev_5m_pts"],
        "Spot_Move_Prev_15m_Pts": tr["prev_15m_pts"],
        "Basket_PCR_OI": tr["pcr_oi"],
        "Basket_PCR_Vol": tr["pcr_vol"],
        "Trig_20_Chg_Pct": trig_20_chg,
        "Rule_10_20_Est_Charges": charges_10,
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

    today_str = start_now.strftime("%Y-%m-%d")
    if today_str in MARKET_HOLIDAYS:
        print(f"[{SESSION}] Market holiday ({today_str}). Exiting.")
        return

    today_date = start_now.date()
    force_exit_dt = hm_to_dt(today_date, FORCE_EXIT_HM)
    entry_slots = build_entry_slots(today_date)
    slot_idx = 0

    api = login_angel()
    spot_token, nearest_exp, expiry_type, chain = load_nifty_master(today_date)

    active = []
    spot_history = []  # list of spot_ltp at each slot
    completed_count = 0
    last_spot = 0.0

    print(
        f"[{SESSION}] Started V3 ({len(CSV_HEADERS)} cols, Rs {int(MIN_PREMIUM)}-{int(MAX_PREMIUM)}, "
        f"{expiry_type}). Slots: {len(entry_slots)} | Force exit: {force_exit_dt.strftime('%H:%M')}"
    )

    while True:
        cur = now_ist()
        if cur >= force_exit_dt:
            break

        # Skip stale slots (>2 min late)
        while slot_idx < len(entry_slots) and cur > entry_slots[slot_idx] + timedelta(minutes=2):
            spot_history.append(None)
            slot_idx += 1

        # Open ALL CE & PE premiums between Rs 20 and Rs 200 every 5 minutes
        if slot_idx < len(entry_slots) and cur >= entry_slots[slot_idx]:
            picked = pick_all_in_range(api, spot_token, chain)
            if picked:
                spot_q, ce_list, pe_list, atm_info, pcr_info = picked
                spot_ltp = spot_q["ltp"]
                last_spot = spot_ltp

                prev_5m = round(spot_ltp - spot_history[-1], 2) if (len(spot_history) >= 1 and spot_history[-1] is not None) else ""
                prev_15m = round(spot_ltp - spot_history[-3], 2) if (len(spot_history) >= 3 and spot_history[-3] is not None) else ""
                spot_history.append(spot_ltp)

                added = 0
                for ce_t in ce_list:
                    opp = find_closest_opp(ce_t[0], pe_list)
                    active.append(make_trade(cur, nearest_exp, expiry_type, spot_q, ce_t, opp, atm_info, pcr_info, prev_5m, prev_15m))
                    added += 1
                for pe_t in pe_list:
                    opp = find_closest_opp(pe_t[0], ce_list)
                    active.append(make_trade(cur, nearest_exp, expiry_type, spot_q, pe_t, opp, atm_info, pcr_info, prev_5m, prev_15m))
                    added += 1
                print(
                    f"[{SESSION}] {cur.strftime('%H:%M:%S')} SLOT | Spot {spot_ltp:.1f} | "
                    f"PCR(OI): {pcr_info['oi']} | CE: {len(ce_list)} | PE: {len(pe_list)} | "
                    f"Added: {added} | Active: {len(active)}"
                )
            else:
                spot_history.append(None)
                print(f"[{SESSION}] {cur.strftime('%H:%M:%S')} Skipped slot (spot quote unavailable)")
            slot_idx += 1

        # Poll all active unique tokens in batched FULL quote requests
        if active:
            nfo_tokens = []
            for tr in active:
                nfo_tokens.append(tr["token"])
                if tr["opp_token"]:
                    nfo_tokens.append(tr["opp_token"])
                if tr["atm_ce_tok"]:
                    nfo_tokens.append(tr["atm_ce_tok"])
                if tr["atm_pe_tok"]:
                    nfo_tokens.append(tr["atm_pe_tok"])

            quotes = fetch_quotes(api, {"NSE": [spot_token], "NFO": nfo_tokens})
            poll_dt = now_ist()
            if spot_token in quotes and quotes[spot_token]["ltp"] > 0:
                last_spot = quotes[spot_token]["ltp"]

            still_active = []
            finished_rows = []
            for tr in active:
                leg_q = quotes.get(tr["token"])
                opp_q = quotes.get(tr["opp_token"]) if tr["opp_token"] else None
                atm_ce_q = quotes.get(tr["atm_ce_tok"]) if tr["atm_ce_tok"] else None
                atm_pe_q = quotes.get(tr["atm_pe_tok"]) if tr["atm_pe_tok"] else None
                if leg_q and last_spot > 0:
                    update_trade(tr, poll_dt, last_spot, leg_q, opp_q, atm_ce_q, atm_pe_q)

                if poll_dt >= tr["deadline"]:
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
            if tr["atm_ce_tok"]:
                nfo_tokens.append(tr["atm_ce_tok"])
            if tr["atm_pe_tok"]:
                nfo_tokens.append(tr["atm_pe_tok"])
        quotes = fetch_quotes(api, {"NSE": [spot_token], "NFO": nfo_tokens})
        poll_dt = now_ist()
        if spot_token in quotes and quotes[spot_token]["ltp"] > 0:
            last_spot = quotes[spot_token]["ltp"]
        for tr in active:
            leg_q = quotes.get(tr["token"])
            opp_q = quotes.get(tr["opp_token"]) if tr["opp_token"] else None
            atm_ce_q = quotes.get(tr["atm_ce_tok"]) if tr["atm_ce_tok"] else None
            atm_pe_q = quotes.get(tr["atm_pe_tok"]) if tr["atm_pe_tok"] else None
            if leg_q and last_spot > 0:
                update_trade(tr, poll_dt, last_spot, leg_q, opp_q, atm_ce_q, atm_pe_q)
        final_rows = [finalize_row(tr, "SESSION_EXIT") for tr in active]
        append_rows_csv(final_rows)
        completed_count += len(final_rows)

    print(f"[{SESSION}] Completed! Total rows saved to {CSV_FILE}: {completed_count}")

if __name__ == "__main__":
    main()
