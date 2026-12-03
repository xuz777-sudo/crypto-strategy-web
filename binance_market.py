"""Public USD-M perpetual instruments and actual taker-side quote turnover."""
import requests
import pandas as pd
import streamlit as st
import plotly.graph_objects as go
from plotly.subplots import make_subplots

BASE = "https://fapi.binance.com"

import math
import re
import time
import threading
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
from cloud_state import CloudStateStore
from bybit_client import BybitClient

LIST_KEY = "market_data/binance_symbols"
LIMIT_KEY = "market_data/binance_cooldown"
MAX_LIST_AGE = 24 * 3600

@st.cache_resource(show_spinner=False)
def _rate_state():
    return {"lock": threading.Lock(), "until": 0.0, "reason": "", "loaded": False, "save_error": ""}

def _load_limit(state):
    if state["loaded"]:
        return
    store = CloudStateStore()
    if store.configured:
        body = store.load(LIMIT_KEY)
        if body:
            p = body.get("payload", {})
            state["until"] = max(state["until"], float(p.get("until", 0)))
            state["reason"] = str(p.get("reason", "幣安冷卻中"))
    state["loaded"] = True

def _save_limit(state):
    try:
        store = CloudStateStore()
        if not store.configured:
            raise RuntimeError("未設定 GitHub 雲端保存")
        store.save(LIMIT_KEY, {"until": state["until"], "reason": state["reason"]})
    except Exception:
        state["save_error"] = "；冷卻未能保存至 GitHub，請勿重新部署以重置限制"

def _cooldown_message(state):
    until = datetime.fromtimestamp(state["until"], timezone.utc).astimezone(ZoneInfo("Asia/Taipei"))
    seconds = max(0, math.ceil(state["until"] - time.time()))
    return f'{state["reason"]}；暫停幣安請求至 {until:%Y-%m-%d %H:%M:%S} 台灣時間（剩餘 {seconds} 秒）{state["save_error"]}'

def get(path, params=None):
    state = _rate_state()
    with state["lock"]:
        _load_limit(state)
        if time.time() < state["until"]:
            raise RuntimeError(_cooldown_message(state))
        r = requests.get(BASE+path, params=params, timeout=15)
        if r.status_code in (418, 429):
            now = time.time()
            try:
                body = r.json()
                msg = str(body.get("msg", ""))[:250] if isinstance(body, dict) else ""
            except ValueError:
                msg = ""
            deadlines = []
            retry = r.headers.get("Retry-After", "")
            if retry:
                try:
                    delay = float(retry)
                    if math.isfinite(delay) and delay >= 0:
                        deadlines.append(now + delay)
                except ValueError:
                    try:
                        deadlines.append(parsedate_to_datetime(retry).timestamp())
                    except (ValueError, TypeError, OverflowError):
                        pass
            match = re.search(r"banned until\s+(\d{13})", msg, re.IGNORECASE)
            if match:
                deadlines.append(int(match.group(1))/1000)
            # No retry header/deadline: conservatively stop for 24h (418) or 5 min (429).
            state["until"] = max([now + 1, *deadlines]) if deadlines else now + (86400 if r.status_code == 418 else 300)
            state["reason"] = f"HTTP {r.status_code} 幣安限制請求" + (f"：{msg}" if msg else "") + ("（未提供解除時間，採保守冷卻）" if not deadlines else "")
            _save_limit(state)
            raise RuntimeError(_cooldown_message(state))
        r.raise_for_status()
        return r.json()

@st.cache_data(ttl=60, show_spinner=False)
def symbol_snapshot():
    store = CloudStateStore()
    cached = None
    cache_error = ""
    try:
        if store.configured:
            body = store.load(LIST_KEY)
            if body:
                p = body.get("payload", {})
                symbols = p.get("symbols")
                stamp = float(p.get("fetched_at", 0))
                age = time.time() - stamp
                if isinstance(symbols, dict) and symbols and 0 <= age <= MAX_LIST_AGE:
                    cached = {"symbols": symbols, "fetched_at": stamp, "source": "GitHub 最後成功清單（非即時）", "warning": ""}
                    if age < 600:
                        return cached
    except Exception as exc:
        cache_error = f"雲端商品清單讀取失敗：{exc}"
    try:
        data = get("/fapi/v1/exchangeInfo")
        result = {str(s["symbol"]): str(s.get("baseAsset","")) for s in data["symbols"]
                  if s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL"
                  and s.get("quoteAsset") == "USDT" and s.get("marginAsset") == "USDT"}
        if not result:
            raise RuntimeError("幣安 USDT 永續交易清單為空")
        stamp = time.time()
        warning = ""
        try:
            if not store.configured:
                raise RuntimeError("未設定 GitHub")
            store.save(LIST_KEY, {"symbols": result, "fetched_at": stamp})
        except Exception as exc:
            warning = f"商品清單已取得，但雲端保存失敗：{exc}"
        return {"symbols": result, "fetched_at": stamp, "source": "幣安官方 API", "warning": warning}
    except Exception as exc:
        if cached:
            cached["warning"] = f"幣安即時清單取得失敗：{exc}；使用24小時內最後成功清單，交易前仍須核對幣安。"
            return cached
        raise RuntimeError(f"幣安即時清單不可用，且沒有24小時內有效備份；不改用全 Bybit 清單。{exc} {cache_error}") from exc

def snapshot_label(snapshot):
    stamp = datetime.fromtimestamp(snapshot["fetched_at"], timezone.utc).astimezone(ZoneInfo("Asia/Taipei"))
    return f'{snapshot["source"]}｜取得時間 {stamp:%Y-%m-%d %H:%M:%S} 台灣｜{len(snapshot["symbols"])} 檔'

def tradable_symbols():
    return symbol_snapshot()["symbols"]

@st.cache_data(ttl=30, show_spinner=False)
def flow_5m(symbol, limit=61):
    data = get("/fapi/v1/klines", {"symbol":symbol,"interval":"5m","limit":limit})
    cols = ["open_ms","open","high","low","close","volume","close_ms","quote","trades","buy_base","buy_quote","ignore"]
    df = pd.DataFrame(data, columns=cols)
    for c in cols[:-1]:
        df[c] = pd.to_numeric(df[c], errors="raise")
    df = df[df["close_ms"] < pd.Timestamp.now(tz="UTC").timestamp()*1000].copy()
    df = df.sort_values("open_ms").drop_duplicates("open_ms")
    if df.empty:
        raise RuntimeError("沒有已收盤5分K")
    if ((df["buy_quote"] < 0) | (df["buy_quote"] > df["quote"] + 1e-8)).any():
        raise RuntimeError("成交量資料不一致")
    df["sell_quote"] = (df["quote"] - df["buy_quote"]).clip(lower=0)
    df["delta"] = df["buy_quote"] - df["sell_quote"]
    df["cvd"] = df["delta"].cumsum()
    df["time"] = pd.to_datetime(df["open_ms"],unit="ms",utc=True).dt.tz_convert("Asia/Taipei")
    return df

@st.cache_data(ttl=30, show_spinner=False)
def bybit_recent_flow(symbol):
    # Recent trades are a bounded sample, not full 15-minute/5-minute taker volume.
    c = BybitClient()
    obj = c._get("/v5/market/recent-trade", {"category":"linear","symbol":symbol,"limit":1000})
    trades = pd.DataFrame(obj.get("result", {}).get("list", []))
    if trades.empty:
        raise RuntimeError("Bybit 無最近成交")
    trades = trades.drop_duplicates("execId").copy()
    if not trades["side"].isin(["Buy","Sell"]).all():
        raise RuntimeError("Bybit 主動成交方向格式異常")
    if not trades["symbol"].eq(symbol).all():
        raise RuntimeError("Bybit 交易對不一致")
    trades["time"] = pd.to_datetime(pd.to_numeric(trades["time"], errors="raise"),unit="ms",utc=True).dt.tz_convert("Asia/Taipei")
    trades["quote"] = pd.to_numeric(trades["price"],errors="raise") * pd.to_numeric(trades["size"],errors="raise")
    if not trades["quote"].map(lambda v: math.isfinite(v) and v > 0).all():
        raise RuntimeError("Bybit 成交額資料異常")
    trades = trades.sort_values("time")
    trades["buy_quote"] = trades["quote"].where(trades["side"].eq("Buy"),0.0)
    trades["sell_quote"] = trades["quote"].where(trades["side"].eq("Sell"),0.0)
    trades["delta"] = trades["buy_quote"] - trades["sell_quote"]
    trades["cvd"] = trades["delta"].cumsum()
    candles = c.kline(symbol,"5",61)
    candles = candles[candles["startTime"]+pd.Timedelta(minutes=5)<=pd.Timestamp.now(tz="UTC")].copy()
    if candles.empty:
        raise RuntimeError("Bybit 無已收盤5分K")
    candles["time"] = candles["startTime"].dt.tz_convert("Asia/Taipei")
    return candles, trades

def _metrics(buy,sell,label):
    ratio=buy/(buy+sell)*100 if buy+sell>0 else None
    a,b,c,d=st.columns(4)
    a.metric(label+"主動買額",f"{buy:,.0f} USDT")
    b.metric(label+"主動賣額",f"{sell:,.0f} USDT")
    c.metric("主動買入占比",f"{ratio:.1f}%" if ratio is not None else "-")
    d.metric("買賣淨額",f"{buy-sell:+,.0f} USDT")

def render_market_chart(candles,flow,bybit=False):
    fig=make_subplots(rows=3,cols=1,shared_xaxes=not bybit,row_heights=[.55,.25,.20],vertical_spacing=.07)
    fig.add_trace(go.Candlestick(x=candles["time"],open=candles["open"],high=candles["high"],low=candles["low"],close=candles["close"],name="5分K"),row=1,col=1)
    if bybit:
        bars=flow.groupby(flow["time"].dt.floor("5s"))[["buy_quote","sell_quote"]].sum()
        # Avoid plotting long missing periods as zero turnover.
        bars=bars[(bars["buy_quote"]+bars["sell_quote"])>0]
        x=bars.index
        buy=bars["buy_quote"]
        sell=bars["sell_quote"]
    else:
        x=flow["time"]
        buy=flow["buy_quote"]
        sell=flow["sell_quote"]
    fig.add_trace(go.Bar(x=x,y=buy,name="主動買入",marker_color="#16a34a"),row=2,col=1)
    fig.add_trace(go.Bar(x=x,y=-sell,name="主動賣出",marker_color="#dc2626"),row=2,col=1)
    fig.add_trace(go.Scatter(x=flow["time"],y=flow["cvd"],name="區間累計淨額",mode="lines"),row=3,col=1)
    fig.update_layout(height=680,xaxis_rangeslider_visible=False,barmode="relative")
    st.plotly_chart(fig,use_container_width=True)

def render_flow(symbols):
    st.markdown("### 5分K 主動買賣力道｜幣安優先／Bybit 備援")
    st.caption("僅顯示進場條件成立的精查交易對。主動成交額不是掛單量，也不是帳戶多空比。")
    if not symbols:
        st.info("目前沒有進場條件成立的交易對。")
        return
    symbol=st.selectbox("交易對（多空力道）",symbols,key="flow_symbol")
    source=st.radio("力道資料來源",["自動（幣安優先）","僅 Bybit"],horizontal=True,key="flow_source")
    st.button("更新力道及5分K（30秒快取）",key="flow_refresh")
    if source=="自動（幣安優先）":
        try:
            snapshot=symbol_snapshot()
            if symbol not in snapshot["symbols"]:
                raise RuntimeError("交易對不在幣安最後成功清單")
            df=flow_5m(symbol)
            recent=df.tail(3)
            st.success("資料來源：幣安 USDT 永續")
            st.caption("最新已收盤K開盤時間（台灣）："+str(df["time"].iloc[-1]))
            if len(recent)<3 or not recent["time"].diff().dropna().eq(pd.Timedelta(minutes=5)).all():
                raise RuntimeError("幣安最近三根K不足或不連續")
            _metrics(float(recent["buy_quote"].sum()),float(recent["sell_quote"].sum()),"近15分")
            render_market_chart(df,df)
            st.caption("CVD 自圖表第一根已收盤K開始累計。")
            return
        except Exception as exc:
            st.warning(f"幣安資料未取得：{exc}。以下切換 Bybit，不代表幣安成交。")
    try:
        candles,trades=bybit_recent_flow(symbol)
        st.info("資料來源：Bybit USDT 永續（備援）。價格及買賣力道均為 Bybit。")
        st.caption(f'實際成交樣本：{len(trades)} 筆｜{trades["time"].iloc[0]} ～ {trades["time"].iloc[-1]}（台灣時間）')
        st.warning("最多1000筆最近成交，非完整15分鐘成交量；力道圖以5秒區間呈現樣本，5分K價格圖獨立顯示。")
        _metrics(float(trades["buy_quote"].sum()),float(trades["sell_quote"].sum()),"樣本")
        render_market_chart(candles,trades,bybit=True)
    except Exception as exc:
        st.error(f"Bybit 備援資料也無法取得：{exc}")
