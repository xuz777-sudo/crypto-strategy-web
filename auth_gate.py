"""Single-user access gate for every Streamlit page."""
from __future__ import annotations

import hashlib
import hmac
import os
import threading
import time
from collections import deque

import streamlit as st

_AUTH = "_crypto_auth_digest"
_INPUT = "_crypto_login_input"


@st.cache_resource(show_spinner=False)
def _attempt_state():
    return threading.Lock(), deque()


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def require_login():
    # Production requests are authenticated by the loopback-only gateway.
    proxy_key = os.environ.get("CRYPTO_AUTH_PROXY_KEY")
    if proxy_key:
        headers = st.context.headers
        supplied = headers.get("X-Crypto-Proxy-Key", "")
        try:
            expiry = int(headers.get("X-Crypto-Session-Expiry", "0"))
        except (TypeError, ValueError):
            expiry = 0
        if not isinstance(supplied, str) or not hmac.compare_digest(supplied, proxy_key) or expiry <= time.time():
            st.error("登入已失效，請重新整理頁面並登入。")
            st.stop()
        st.sidebar.markdown('[登出此瀏覽器](/_auth/logout)')
        return

    password = os.environ.get("APP_PASSWORD", "")
    if len(password) < 20:
        st.error("網站尚未設定安全登入。請在部署平台設定至少 20 字元的 APP_PASSWORD。")
        st.stop()

    expected = _digest(password)
    authenticated = st.session_state.get(_AUTH, "")
    if isinstance(authenticated, str) and hmac.compare_digest(authenticated, expected):
        if st.sidebar.button("登出（清除本次工作階段）", key="_crypto_logout"):
            st.session_state.clear()
            st.rerun()
        return

    st.session_state.pop(_AUTH, None)
    st.title("Crypto Strategy Web｜安全登入")
    st.caption("請輸入管理員設定的網站密碼。")
    with st.form("_crypto_login_form", clear_on_submit=True):
        entered = st.text_input("網站密碼", type="password", key=_INPUT)
        submitted = st.form_submit_button("登入", type="primary")
    if submitted:
        lock, attempts = _attempt_state()
        now = time.monotonic()
        with lock:
            while attempts and now - attempts[0] >= 60:
                attempts.popleft()
            if len(attempts) >= 5:
                allowed = False
            else:
                allowed = True
                attempts.append(now)
        if not allowed:
            st.warning("登入嘗試過多，請稍後再試。")
        elif hmac.compare_digest(_digest(entered), expected):
            st.session_state[_AUTH] = expected
            st.rerun()
        else:
            st.error("密碼錯誤。")
    st.stop()
