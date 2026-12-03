import streamlit as st
from datetime import datetime, timezone
from auth_gate import require_login
from cloud_state import CloudStateStore
st.set_page_config(page_title="自動通知 V0.6.3",layout="wide")
require_login()
st.title("LINE＋Telegram 自動通知 V0.6.3")
st.caption("排程獨立於 Render；本頁只讀 GitHub 通知紀錄，不啟動背景任務或真實下單。")
st.markdown("[GitHub Actions 排程管理](https://github.com/xuz777-sudo/crypto-strategy-web/actions)｜[Actions Secrets](https://github.com/xuz777-sudo/crypto-strategy-web/settings/secrets/actions)")
store=CloudStateStore()
def payload(key):
    return (store.load(key) or {}).get("payload",{})
try:
    status=payload("notifications/health")
    state=payload("notifications/latest")
    budget=payload("notifications/line_budget")
except Exception as exc:
    st.error(f"通知紀錄讀取失敗：{exc}")
    st.stop()
if not status:
    st.info("尚無背景任務紀錄。請先在 Actions 執行 probe，再設定 Secrets 與 dry_run。")
else:
    st.subheader("背景任務健檢")
    st.write(status)
    try:
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(status["updated"])).total_seconds()/60
        if age>20: st.warning(f"距離最後一次紀錄 {age:.0f} 分鐘；排程可能未開啟、延遲或失敗。")
    except (KeyError,ValueError,TypeError): pass
st.subheader("LINE 免費額度保護")
st.metric("本月保守累計推播預留量",f'{budget.get("attempts",0)} / 180')
st.caption(f'紀錄月份：{budget.get("month","尚未測試")}。官方用量可能延遲；每次推播前確認免費200則上限，超過180停止。')
st.subheader("最近一次 TOP 3 多／空")
if state.get("top"): st.dataframe(state["top"],use_container_width=True)
else: st.info("尚無正式排行榜。")
st.subheader("最近50輪通知紀錄")
if state.get("history"): st.dataframe(list(reversed(state["history"])),use_container_width=True)
st.caption("僅監控最近排行榜候選；每小時依雲端設定重掃。排程不保證準時；停利停損通知尚未整合。")
st.markdown("### 設定順序")
st.markdown("1. Actions 執行 probe（不需秘密資料）。\n2. 通過後設定五項 Actions Secrets：GITHUB_STATE_TOKEN、TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID、LINE_CHANNEL_ACCESS_TOKEN、LINE_USER_ID。\n3. 執行 dry_run（10檔、不推播），再執行 test（各發一則測試）。\n4. 全部正常才在 Actions Variables 設 NOTIFY_ENABLED=true。停用改為 false。")
