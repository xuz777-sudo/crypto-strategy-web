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

@st.cache_resource(show_spinner=False)
def _rate_state():
    return {"lock": threading.Lock(), "until": 0.0, "reason": ""}

def _cooldown_message(state):
    until = datetime.fromtimestamp(state["until"], timezone.utc).astimezone(ZoneInfo("Asia/Taipei"))
    seconds = max(0, math.ceil(state["until"] - time.time()))
    return f'{state["reason"]}；暫停幣安請求至 {until:%Y-%m-%d %H:%M:%S} 台灣時間（剩餘 {seconds} 秒）'

def get(path, params=None):
    state = _rate_state()
    with state["lock"]:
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
            raise RuntimeError(_cooldown_message(state))
        r.raise_for_status()
        return r.json()

@st.cache_data(ttl=600, show_spinner=False)
def tradable_symbols():
    data = get("/fapi/v1/exchangeInfo")
    result = {str(s["symbol"]): str(s.get("baseAsset","")) for s in data["symbols"]
              if s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL"
              and s.get("quoteAsset") == "USDT" and s.get("marginAsset") == "USDT"}
    if not result:
        raise RuntimeError("幣安 USDT 永續交易清單為空")
    return result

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

def render_flow(symbols):
    st.markdown("### 幣安 5分K 主動買賣力道")
    st.caption("僅顯示進場條件成立的精查交易對。資料來自幣安 USDT 永續；原策略分數仍以 Bybit 為主。主動買賣成交額不是掛單量，也不是帳戶多空比。")
    if not symbols:
        st.info("目前沒有進場條件成立的交易對。")
        return
    symbol = st.selectbox("交易對（多空力道）", symbols, key="flow_symbol")
    st.button("更新力道及5分K（30秒快取）", key="flow_refresh")
    try:
        if symbol not in tradable_symbols():
            st.warning("此交易對不在幣安可交易 USDT 永續清單。")
            return
        df = flow_5m(symbol)
        recent = df.tail(3)
        buy = float(recent["buy_quote"].sum())
        sell = float(recent["sell_quote"].sum())
        ratio = buy/(buy+sell)*100 if buy+sell>0 else None
        a,b,c,d=st.columns(4)
        a.metric("近15分主動買額",f"{buy:,.0f} USDT")
        b.metric("近15分主動賣額",f"{sell:,.0f} USDT")
        c.metric("主動買入占比",f"{ratio:.1f}%" if ratio is not None else "-")
        d.metric("買賣淨額",f"{buy-sell:+,.0f} USDT")
        st.caption(f"最新已收盤K：{df['time'].iloc[-1]}（K線開盤時間，台灣）")
        fig=make_subplots(rows=3,cols=1,shared_xaxes=True,row_heights=[.55,.25,.20],vertical_spacing=.04)
        fig.add_trace(go.Candlestick(x=df["time"],open=df["open"],high=df["high"],low=df["low"],close=df["close"],name="5分K"),row=1,col=1)
        fig.add_trace(go.Bar(x=df["time"],y=df["buy_quote"],name="主動買入",marker_color="#16a34a"),row=2,col=1)
        fig.add_trace(go.Bar(x=df["time"],y=-df["sell_quote"],name="主動賣出",marker_color="#dc2626"),row=2,col=1)
        fig.add_trace(go.Scatter(x=df["time"],y=df["cvd"],name="區間累計淨額",mode="lines"),row=3,col=1)
        fig.update_layout(height=640,xaxis_rangeslider_visible=False,barmode="relative")
        st.plotly_chart(fig,use_container_width=True)
        st.caption("累計淨額僅自圖表第一根K開始累計；不構成策略進場保證。")
    except Exception as exc:
        st.error(f"幣安資料取得失敗：{exc}。不以 Bybit 資料冒充幣安。")
