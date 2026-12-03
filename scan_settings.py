"""Independent cloud persistence for scan configuration."""
import streamlit as st
from cloud_state import CloudStateStore

DEFAULTS = {
    "mode": "全市場｜全部 USDT 永續",
    "quick_n": 30,
    "batch_size": 30,
    "batch_time_limit": 210,
    "per_symbol_cooldown": 0.08,
    "between_batch_delay": 1.5,
    "max_retries": 2,
    "retry_delay": 0.8,
    "min_show_score": 55,
    "precision_include_mode": "多空就緒＋高分觀察",
    "precision_watch_threshold": 70,
    "precision_trigger_score": 70,
    "precision_batch_size": 15,
    "precision_batch_time_limit": 210,
    "precision_cooldown": 0.12,
    "precision_between_batch_delay": 1.5,
    "exchange_filter": "Bybit 全部 USDT 永續"
}
KEY = "settings/market_scan"
PREFIX = "scan_setting_"

def load_settings():
    if st.session_state.get("_settings_initialized") and all(PREFIX + k in st.session_state for k in DEFAULTS):
        return
    store = CloudStateStore()
    values = DEFAULTS.copy()
    # Older versions only recorded these fields in the scan signature.
    signature = str(st.session_state.get("scan_signature", "")).split("|")
    if len(signature) >= 2 and signature[0] in ("全市場｜全部 USDT 永續", "快速測試｜流動性前 N"):
        values["mode"] = signature[0]
        try:
            values["quick_n"] = min(200, max(10, int(signature[1])))
        except ValueError:
            pass
    p = str(st.session_state.get("precision_signature", "")).split("|")
    if len(p) == 3 and p[0] in ("多空就緒＋高分觀察", "僅多空就緒", "僅高分觀察"):
        try:
            values.update(precision_include_mode=p[0], precision_watch_threshold=min(90,max(55,int(p[1]))), precision_trigger_score=min(100,max(55,int(p[2]))))
        except ValueError:
            pass
    try:
        if not store.configured:
            raise RuntimeError("尚未設定 GitHub Token")
        body = store.load(KEY)
        if body:
            saved = body.get("payload", {}).get("settings", {})
            for name, default in DEFAULTS.items():
                val = saved.get(name, default)
                if type(val) is type(default) or isinstance(default, float) and isinstance(val, (int,float)):
                    values[name] = val
            st.session_state["_settings_saved_at"] = body.get("saved_at_utc")
        st.session_state["_settings_error"] = ""
        st.session_state["_settings_read_ok"] = True
    except Exception as exc:
        st.session_state["_settings_error"] = str(exc)
        st.session_state["_settings_read_ok"] = False
    if not st.session_state.get("_settings_read_ok") and st.session_state.get("_settings_snapshot"):
        values = st.session_state["_settings_snapshot"].copy()
    for name, value in values.items():
        st.session_state[PREFIX + name] = value
    st.session_state["_settings_snapshot"] = values.copy()
    st.session_state["_settings_initialized"] = True

def save_settings(force=False):
    if not force and not st.session_state.get("_settings_read_ok"):
        return
    values = {k: st.session_state.get(PREFIX+k,v) for k,v in DEFAULTS.items()}
    st.session_state["_settings_snapshot"] = values.copy()
    try:
        result = CloudStateStore().save(KEY, {"settings": values})
        st.session_state["_settings_saved_at"] = result.get("saved_at_utc")
        st.session_state["_settings_error"] = ""
        st.session_state["_settings_read_ok"] = True
    except Exception as exc:
        st.session_state["_settings_error"] = str(exc)

def restore_settings():
    # Callback executes before the next widget render.
    st.session_state.pop("_settings_initialized", None)
    load_settings()

def widget(name):
    return {"key": PREFIX + name, "on_change": save_settings}
