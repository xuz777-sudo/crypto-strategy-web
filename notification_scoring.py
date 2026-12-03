"""Headless scanner V0.6.3, same scoring as V0.6.2 web scan."""
import math
import time
from datetime import datetime, timezone
import pandas as pd
from bybit_client import BybitClient
from smc_engine import analyze_smc
from score_engine import score_symbol
from strategy_engine import build_trade_plan

LONG_SET = {"LONG", "LEAN_LONG"}
SHORT_SET = {"SHORT", "LEAN_SHORT"}

STATUS_ZH = {
    "LONG_READY": "多頭就緒",
    "SHORT_READY": "空頭就緒",
    "WATCH_LONG": "多頭觀察",
    "WATCH_SHORT": "空頭觀察",
    "NEUTRAL": "中性觀望",
}

BIAS_ZH = {
    "LONG": "多頭",
    "LEAN_LONG": "偏多",
    "SHORT": "空頭",
    "LEAN_SHORT": "偏空",
    "NEUTRAL": "中性",
    "bullish": "多頭",
    "bearish": "空頭",
    "neutral": "中性",
}

ZONE_ZH = {
    "PREMIUM": "溢價區",
    "DISCOUNT": "折價區",
    "EQUILIBRIUM": "均衡區",
    "premium": "溢價區",
    "discount": "折價區",
    "equilibrium": "均衡區",
}


def status_zh(value):
    return STATUS_ZH.get(str(value), str(value))


def bias_zh(value):
    return BIAS_ZH.get(str(value), str(value))


def zone_zh(value):
    return ZONE_ZH.get(str(value), str(value))


# =============================================================================
# Helpers
# =============================================================================

def fmt_price(value):
    try:
        value = float(value)
        if not math.isfinite(value):
            return "-"
        if abs(value) >= 1000:
            return f"{value:,.2f}"
        if abs(value) >= 1:
            return f"{value:,.4f}"
        return f"{value:.8f}".rstrip("0").rstrip(".")
    except Exception:
        return "-"


def fmt_duration(seconds):
    try:
        seconds = max(0, int(seconds))
    except Exception:
        return "-"

    hours, remain = divmod(seconds, 3600)
    minutes, secs = divmod(remain, 60)

    if hours:
        return f"{hours}時 {minutes}分 {secs}秒"
    if minutes:
        return f"{minutes}分 {secs}秒"
    return f"{secs}秒"


def mtf_score(s5, s15, s60):
    """
    與單幣分析相同的 MTF 權重：
      5分K = 55%
      15分K = 30%
      1H = 15%
    """
    long_score = round(
        float(s5["long_score"]) * 0.55
        + float(s15["long_score"]) * 0.30
        + float(s60["long_score"]) * 0.15
    )
    short_score = round(
        float(s5["short_score"]) * 0.55
        + float(s15["short_score"]) * 0.30
        + float(s60["short_score"]) * 0.15
    )

    diff = long_score - short_score

    if long_score >= 70 and diff >= 10:
        bias = "LONG"
    elif short_score >= 70 and diff <= -10:
        bias = "SHORT"
    elif long_score >= 55 and diff > 5:
        bias = "LEAN_LONG"
    elif short_score >= 55 and diff < -5:
        bias = "LEAN_SHORT"
    else:
        bias = "NEUTRAL"

    return int(long_score), int(short_score), bias


def readiness(mtf_bias, s5, s15, s60):
    """
    多頭就緒：
      MTF 已偏多
      5分K 同向
      15分K 不反向
      1H 不是強空

    空頭就緒：
      MTF 已偏空
      5分K 同向
      15分K 不反向
      1H 不是強多

    其餘方向性訊號進入「觀察」。
    """
    b5 = s5["bias"]
    b15 = s15["bias"]
    b60 = s60["bias"]

    if mtf_bias in LONG_SET:
        if b5 in LONG_SET and b15 not in SHORT_SET and b60 != "SHORT":
            return "LONG_READY"
        return "WATCH_LONG"

    if mtf_bias in SHORT_SET:
        if b5 in SHORT_SET and b15 not in LONG_SET and b60 != "LONG":
            return "SHORT_READY"
        return "WATCH_SHORT"

    return "NEUTRAL"


def structure_text_zh(smc):
    event = smc.get("latest_structure")
    if not event:
        return "-"

    side = bias_zh(event.get("side", "-"))
    event_type = str(event.get("type", "-"))
    level = fmt_price(event.get("level"))
    return f"{side} {event_type} @{level}"


def zone_text_zh(smc):
    dealing_range = smc.get("dealing_range", {}) or {}
    return zone_zh(dealing_range.get("zone", "-"))


def analyze_symbol(client: BybitClient, symbol: str, metadata: dict) -> dict:
    """
    第一階段全市場掃描只抓：
      1H / 15分K / 5分K

    先用 SMC 做全市場初篩。
    OI / Funding / Long-Short Ratio 留給高分候選精查，
    避免 700+ 檔第一輪產生過多 API 請求。
    """
    h1 = client.kline(symbol, "60", 240)
    m15 = client.kline(symbol, "15", 240)
    m5 = client.kline(symbol, "5", 240)

    if min(len(h1), len(m15), len(m5)) < 50:
        raise RuntimeError(
            f"K線不足：1H={len(h1)}、15分K={len(m15)}、5分K={len(m5)}"
        )

    s60 = analyze_smc(h1)
    s15 = analyze_smc(m15)
    s5 = analyze_smc(m5)

    mtf_long, mtf_short, mtf_bias = mtf_score(s5, s15, s60)
    internal_status = readiness(mtf_bias, s5, s15, s60)

    last_price = s5.get("last_price")
    if last_price is None:
        last_price = metadata.get("lastPrice")

    return {
        "Symbol": symbol,

        # 內部代碼：策略判斷用，不直接顯示給使用者
        "狀態代碼": internal_status,
        "方向代碼": mtf_bias,
        "1H代碼": s60.get("bias", "NEUTRAL"),
        "15m代碼": s15.get("bias", "NEUTRAL"),
        "5m代碼": s5.get("bias", "NEUTRAL"),

        # 中文顯示
        "狀態": status_zh(internal_status),
        "方向": bias_zh(mtf_bias),
        "MTF_LONG": mtf_long,
        "MTF_SHORT": mtf_short,
        "差值": mtf_long - mtf_short,
        "目前價": last_price,
        "1H": bias_zh(s60.get("bias", "NEUTRAL")),
        "15m": bias_zh(s15.get("bias", "NEUTRAL")),
        "5m": bias_zh(s5.get("bias", "NEUTRAL")),
        "1H結構": bias_zh(s60.get("structure_state", "-")),
        "15m結構": bias_zh(s15.get("structure_state", "-")),
        "5m結構": bias_zh(s5.get("structure_state", "-")),
        "5m最新結構": structure_text_zh(s5),
        "5m區域": zone_text_zh(s5),
        "5m信心": s5.get("confidence", 0),
        "Turnover24h": metadata.get("turnover24h"),
        "24h%": metadata.get("price24hPcnt"),
        "掃描時間UTC": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    }


def safe_float(value, default=float("nan")):
    try:
        value = float(value)
        return value if math.isfinite(value) else default
    except Exception:
        return default


def build_precision_queue(
    stage1: pd.DataFrame,
    include_mode: str,
    watch_threshold: int,
) -> pd.DataFrame:
    """
    第二階段候選規則：
    - 多頭就緒 / 空頭就緒：預設全部納入精查。
    - 多頭觀察 / 空頭觀察：方向分數達門檻才納入。
    - 不設硬性候選檔數上限，符合條件者全部精查。
    """
    if stage1.empty:
        return pd.DataFrame()

    x = stage1.copy()

    def directional_score(row):
        code = str(row.get("狀態代碼", "NEUTRAL"))
        if code in {"LONG_READY", "WATCH_LONG"}:
            return safe_float(row.get("MTF_LONG"), 0.0)
        if code in {"SHORT_READY", "WATCH_SHORT"}:
            return safe_float(row.get("MTF_SHORT"), 0.0)
        return max(
            safe_float(row.get("MTF_LONG"), 0.0),
            safe_float(row.get("MTF_SHORT"), 0.0),
        )

    x["精查方向分數"] = x.apply(directional_score, axis=1)

    ready_mask = x["狀態代碼"].isin(["LONG_READY", "SHORT_READY"])
    watch_mask = (
        x["狀態代碼"].isin(["WATCH_LONG", "WATCH_SHORT"])
        & (x["精查方向分數"] >= int(watch_threshold))
    )

    if include_mode == "僅多空就緒":
        selected = ready_mask
    elif include_mode == "僅高分觀察":
        selected = watch_mask
    else:
        selected = ready_mask | watch_mask

    q = x.loc[selected].copy()

    priority = {
        "LONG_READY": 0,
        "SHORT_READY": 0,
        "WATCH_LONG": 1,
        "WATCH_SHORT": 1,
    }
    q["_p"] = q["狀態代碼"].map(priority).fillna(9)
    q = q.sort_values(
        ["_p", "精查方向分數"],
        ascending=[True, False],
    ).drop(columns=["_p"])

    return q.reset_index(drop=True)


def precision_direction(stage1_row: dict) -> str:
    status_code = str(stage1_row.get("狀態代碼", ""))
    if status_code in {"LONG_READY", "WATCH_LONG"}:
        return "LONG"
    if status_code in {"SHORT_READY", "WATCH_SHORT"}:
        return "SHORT"

    bias = str(stage1_row.get("方向代碼", "NEUTRAL"))
    if bias in LONG_SET:
        return "LONG"
    if bias in SHORT_SET:
        return "SHORT"
    return "NEUTRAL"


def derivatives_points(side, oi_change, price_change, funding, buy_ratio, sell_ratio, rel_vol):
    """
    衍生資料滿分 25：
      OI + Price       10
      Account Ratio     5
      Funding           5
      Relative Volume   5
    """
    points = 0
    reasons = []

    # OI + Price
    if side == "LONG":
        if oi_change > 0.002 and price_change > 0:
            points += 10
            reasons.append("價格上漲＋OI增加")
        elif oi_change >= 0:
            points += 5
            reasons.append("OI未明顯流失")
        else:
            reasons.append("OI下降，動能較弱")
    elif side == "SHORT":
        if oi_change > 0.002 and price_change < 0:
            points += 10
            reasons.append("價格下跌＋OI增加")
        elif oi_change >= 0:
            points += 5
            reasons.append("OI未明顯流失")
        else:
            reasons.append("OI下降，動能較弱")

    # Long/Short account ratio
    if math.isfinite(buy_ratio) and math.isfinite(sell_ratio):
        if side == "LONG":
            if 0.50 <= buy_ratio <= 0.62:
                points += 5
                reasons.append("多空帳戶比支持多方")
            elif buy_ratio > 0.70:
                reasons.append("多方帳戶過度擁擠")
            else:
                points += 2
        elif side == "SHORT":
            if 0.38 <= buy_ratio < 0.50:
                points += 5
                reasons.append("多空帳戶比支持空方")
            elif sell_ratio > 0.70:
                reasons.append("空方帳戶過度擁擠")
            else:
                points += 2

    # Funding
    if math.isfinite(funding):
        if -0.001 <= funding <= 0.001:
            points += 5
            reasons.append("Funding 正常")
        elif side == "LONG" and funding < -0.001:
            points += 3
            reasons.append("Funding 偏負，具反向擠空條件")
        elif side == "SHORT" and funding > 0.001:
            points += 3
            reasons.append("Funding 偏正，具反向擠多條件")
        else:
            reasons.append("Funding 同向過度擁擠")

    # Relative volume
    if math.isfinite(rel_vol):
        if rel_vol >= 1.20:
            points += 5
            reasons.append("5分K 相對量放大")
        elif rel_vol >= 0.80:
            points += 2
        else:
            reasons.append("5分K 量能不足")

    return max(0, min(25, int(round(points)))), reasons


def analyze_precision_symbol(
    client: BybitClient,
    stage1_row: dict,
    trigger_score: int,
) -> dict:
    """
    V0.4 第二階段精查：
    1. 重抓最新 1H / 15m / 5m
    2. Open Interest
    3. Funding
    4. Long/Short Account Ratio
    5. score_engine 技術/籌碼分數
    6. 5分K build_trade_plan 進場 / 停損 / TP1 / TP2
    """
    symbol = str(stage1_row.get("Symbol", "")).upper()
    side = precision_direction(stage1_row)

    if side == "NEUTRAL":
        raise RuntimeError("第一階段方向為中性，無法進行方向性精查。")

    h1 = client.kline(symbol, "60", 300)
    m15 = client.kline(symbol, "15", 300)
    m5 = client.kline(symbol, "5", 300)

    oi = client.open_interest(symbol, "5min", 20)
    ratio = client.long_short_ratio(symbol, "5min", 20)
    funding = client.funding_history(symbol, 10)

    base = score_symbol(h1, m15, m5, oi, ratio, funding)
    plan = build_trade_plan(
        symbol,
        m5,
        base,
        min_score=int(trigger_score),
    )

    mtf_direction_score = (
        safe_float(stage1_row.get("MTF_LONG"), 0.0)
        if side == "LONG"
        else safe_float(stage1_row.get("MTF_SHORT"), 0.0)
    )
    base_direction_score = (
        safe_float(base.get("long_score"), 0.0)
        if side == "LONG"
        else safe_float(base.get("short_score"), 0.0)
    )

    oi_change = safe_float(base.get("oi_change"))
    funding_rate = safe_float(base.get("funding_rate"))
    buy_ratio = safe_float(base.get("buy_ratio"))
    sell_ratio = safe_float(base.get("sell_ratio"))
    rel_vol = safe_float(base.get("rel_vol"))
    rsi = safe_float(base.get("rsi14"))
    adx = safe_float(base.get("adx14"))

    price_change = float("nan")
    if len(m5) >= 3:
        old_price = safe_float(m5["close"].iloc[-3])
        new_price = safe_float(m5["close"].iloc[-1])
        if math.isfinite(old_price) and old_price != 0 and math.isfinite(new_price):
            price_change = new_price / old_price - 1.0

    derivative_score, derivative_reasons = derivatives_points(
        side,
        oi_change,
        price_change,
        funding_rate,
        buy_ratio,
        sell_ratio,
        rel_vol,
    )

    # 最終精查分數 0~100：
    # MTF SMC 45% + 原策略方向分數 30% + 衍生資料 25%
    final_score = round(
        0.45 * min(100.0, max(0.0, mtf_direction_score))
        + 0.30 * min(100.0, max(0.0, base_direction_score))
        + derivative_score
    )
    final_score = int(max(0, min(100, final_score)))

    base_bias = str(base.get("bias", "NEUTRAL"))
    plan_status = str(plan.get("status", ""))

    expected_trigger = "LONG_TRIGGER" if side == "LONG" else "SHORT_TRIGGER"
    base_opposite = (
        side == "LONG" and base_bias == "SHORT"
    ) or (
        side == "SHORT" and base_bias == "LONG"
    )

    stage1_status = str(stage1_row.get("狀態代碼", ""))

    if base_opposite:
        decision = "方向衝突"
    elif plan_status == expected_trigger and final_score >= 70 and stage1_status in {"LONG_READY", "SHORT_READY"}:
        decision = "多頭進場條件成立" if side == "LONG" else "空頭進場條件成立"
    elif final_score >= 70:
        decision = "等待多頭進場觸發" if side == "LONG" else "等待空頭進場觸發"
    elif final_score >= 60:
        decision = "保留觀察"
    else:
        decision = "第二階段淘汰"

    ls_ratio = float("nan")
    if math.isfinite(buy_ratio) and math.isfinite(sell_ratio) and sell_ratio != 0:
        ls_ratio = buy_ratio / sell_ratio

    return {
        "交易對": symbol,
        "第一階段狀態": status_zh(stage1_status),
        "精查方向": "多頭" if side == "LONG" else "空頭",
        "最終精查分數": final_score,
        "第一階段SMC分數": int(round(mtf_direction_score)),
        "原策略方向分數": int(round(base_direction_score)),
        "衍生資料分數": derivative_score,
        "最終判定": decision,
        "目前價": safe_float(base.get("last_price")),
        "OI變化%": oi_change * 100 if math.isfinite(oi_change) else float("nan"),
        "近10分價格變化%": price_change * 100 if math.isfinite(price_change) else float("nan"),
        "Funding%": funding_rate * 100 if math.isfinite(funding_rate) else float("nan"),
        "BuyRatio%": buy_ratio * 100 if math.isfinite(buy_ratio) else float("nan"),
        "SellRatio%": sell_ratio * 100 if math.isfinite(sell_ratio) else float("nan"),
        "LongShortRatio": ls_ratio,
        "相對量": rel_vol,
        "RSI14": rsi,
        "ADX14": adx,
        "進場價": safe_float(plan.get("entry")),
        "停損": safe_float(plan.get("stop")),
        "TP1": safe_float(plan.get("tp1")),
        "TP2": safe_float(plan.get("tp2")),
        "進場引擎狀態": plan_status,
        "精查依據": "、".join(derivative_reasons),
        "精查時間UTC": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    }


