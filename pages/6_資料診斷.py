import streamlit as st
import pandas as pd

from bybit_client import BybitClient

st.set_page_config(page_title="資料診斷", layout="wide")

from auth_gate import require_login
require_login()

st.title("Bybit 資料診斷 V0.6.2")
st.caption("Bybit 9 項公開行情診斷與系統健檢。")

symbol = st.sidebar.text_input("測試交易對", "BTCUSDT").upper().strip()
client = BybitClient()

tests = []

def run_test(name, fn, detail_fn=None):
    try:
        value = fn()
        ok = value is not None
        if isinstance(value, pd.DataFrame):
            ok = not value.empty
        detail = detail_fn(value) if detail_fn else ""
        tests.append({
            "項目": name,
            "狀態": "PASS" if ok else "FAIL",
            "詳細": detail if ok else "無資料",
        })
        return value
    except Exception as e:
        tests.append({
            "項目": name,
            "狀態": "FAIL",
            "詳細": str(e),
        })
        return None

if st.button("執行完整診斷", type="primary"):
    server_time = run_test(
        "Bybit Server Time",
        client.server_time,
        lambda x: str(x),
    )

    inst = run_test(
        "USDT 永續商品清單",
        client.instruments_linear_usdt,
        lambda x: f"{len(x)} 檔",
    )

    tickers = run_test(
        f"{symbol} Ticker",
        client.tickers_linear,
        lambda x: (
            f"總Ticker {len(x)} 檔；"
            f"{symbol}={'有' if symbol in set(x['symbol']) else '無'}"
        ),
    )

    k5 = run_test(
        f"{symbol} 5分K",
        lambda: client.kline(symbol, "5", 120),
        lambda x: f"{len(x)} 根｜最新 {x['startTime'].iloc[-1]}",
    )

    k15 = run_test(
        f"{symbol} 15分K",
        lambda: client.kline(symbol, "15", 120),
        lambda x: f"{len(x)} 根｜最新 {x['startTime'].iloc[-1]}",
    )

    k60 = run_test(
        f"{symbol} 1H",
        lambda: client.kline(symbol, "60", 120),
        lambda x: f"{len(x)} 根｜最新 {x['startTime'].iloc[-1]}",
    )

    oi = run_test(
        f"{symbol} Open Interest",
        lambda: client.open_interest(symbol, "5min", 20),
        lambda x: f"{len(x)} 筆｜最新 OI={x['openInterest'].iloc[-1]}",
    )

    funding = run_test(
        f"{symbol} Funding",
        lambda: client.funding_history(symbol, 10),
        lambda x: f"{len(x)} 筆｜最新={x['fundingRate'].iloc[-1]:.8f}",
    )

    ratio = run_test(
        f"{symbol} Long/Short Ratio",
        lambda: client.long_short_ratio(symbol, "5min", 20),
        lambda x: (
            f"{len(x)} 筆｜Buy={x['buyRatio'].iloc[-1]:.4f} "
            f"Sell={x['sellRatio'].iloc[-1]:.4f}"
        ),
    )

    df = pd.DataFrame(tests)
    st.dataframe(df, use_container_width=True, hide_index=True)

    passes = int((df["狀態"] == "PASS").sum())
    total = len(df)

    if passes == total:
        st.success(f"資料診斷全部 PASS：{passes}/{total}")
    else:
        st.error(f"資料診斷未完成：PASS {passes}/{total}")

    st.info(
        "如果這裡仍出現 403，先不要修改策略程式；"
        "可能是部署端 IP 地區限制或限頻；請先確認連線。"
    )


# System health checks are independent from the nine market-data tests.
import os
from datetime import datetime, date
from zoneinfo import ZoneInfo
from cloud_state import CloudStateStore
from binance_market import symbol_snapshot, snapshot_label, flow_5m, bybit_recent_flow

st.markdown("---")
st.header("系統健檢｜Token 與雲端儲存")
store = CloudStateStore()
expiry = os.getenv("GITHUB_STATE_TOKEN_EXPIRES", "").strip()
today = datetime.now(ZoneInfo("Asia/Taipei")).date()
if not expiry:
    st.warning("尚未登記 GitHub Token 到期日；請設定 GITHUB_STATE_TOKEN_EXPIRES（YYYY-MM-DD）。")
else:
    try:
        days = (date.fromisoformat(expiry) - today).days
        st.metric("GitHub Token 剩餘日曆天數", days)
        st.caption("登記到期日：" + expiry + "（手動設定，非 GitHub 即時驗證）")
        if days <= 0:
            st.error("Token 已到登記到期日，請更新。")
        elif days <= 14:
            st.warning("Token 將於14天內到期，請更新。")
        else:
            st.info("登記的 Token 有效期尚充足；仍須執行連線檢查。")
    except ValueError:
        st.error("到期日格式錯誤，請使用 YYYY-MM-DD。")

if st.button("執行系統健檢", key="system_health_check"):
    checks = []
    result = store.status()
    checks.append({"項目":"GitHub 儲存庫","狀態":"PASS" if result.get("ok") else "FAIL","說明":result.get("message")})
    try:
        body=store.load("settings/market_scan")
        checks.append({"項目":"雲端條件讀取","狀態":"PASS" if body else "尚無檔案","說明":str(body.get("saved_at_utc","-")) if body else "首次請在多空掃描保存條件"})
    except Exception as exc:
        checks.append({"項目":"雲端條件讀取","狀態":"FAIL","說明":str(exc)})
    try:
        snapshot=symbol_snapshot()
        checks.append({"項目":"幣安 USDT 永續清單","狀態":"PASS" if snapshot["source"]=="幣安官方 API" else "CACHE","說明":snapshot_label(snapshot)+" "+snapshot.get("warning","")})
    except Exception as exc:
        checks.append({"項目":"幣安 USDT 永續清單","狀態":"FAIL","說明":str(exc)})
    try:
        flow=flow_5m("BTCUSDT")
        checks.append({"項目":"幣安5分K主動成交額","狀態":"PASS","說明":f"{len(flow)} 根已收盤K"})
    except Exception as exc:
        checks.append({"項目":"幣安5分K主動成交額","狀態":"FAIL／冷卻","說明":str(exc)})
    try:
        candles,trades=bybit_recent_flow("BTCUSDT")
        checks.append({"項目":"Bybit 備援5分K與主動成交","狀態":"PASS","說明":f"{len(candles)} 根已收盤K；{len(trades)} 筆最近成交樣本"})
    except Exception as exc:
        checks.append({"項目":"Bybit 備援5分K與主動成交","狀態":"FAIL","說明":str(exc)})
    st.dataframe(pd.DataFrame(checks),use_container_width=True,hide_index=True)
if st.button("測試 GitHub 讀寫（獨立測試檔）", key="system_write_check"):
    try:
        stamp=datetime.now(ZoneInfo("UTC")).isoformat()
        store.save("diagnostics/write_probe", {"probe":stamp})
        readback=store.load("diagnostics/write_probe")
        if not readback or readback.get("payload",{}).get("probe")!=stamp:
            raise RuntimeError("讀回內容不一致")
        st.success("GitHub 讀寫 PASS；未修改任何策略或交易紀錄。")
    except Exception as exc:
        st.error(f"GitHub 讀寫 FAIL：{exc}")

with st.expander("GitHub Token 更新教學", expanded=True):
    st.markdown("""
1. 開啟 [GitHub Fine-grained Token](https://github.com/settings/personal-access-tokens/new)。
2. Token name 自訂；Expiration 選 90 days 或所需有效期限。
3. Resource owner 選你的帳號；Only select repositories 選 crypto-strategy-state。
4. Add permissions → Contents → Read and write；Metadata 保持 Read-only。
5. Generate token，複製後直接到 Render 管理頁 Environment。
6. 更新 GITHUB_STATE_TOKEN，並把 GitHub 顯示的新到期日填入 GITHUB_STATE_TOKEN_EXPIRES（YYYY-MM-DD）。
7. 保留 APP_PASSWORD 與其他設定，Save, rebuild, and deploy。
8. 回到本頁測試 GitHub 讀寫，確認成功後再撤銷舊 Token。
    
請勿將 Token 放進公開 GitHub、截圖或聊天。Bybit / 幣安公開行情不需要 Token。
""")
