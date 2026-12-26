"""Private, same-origin authentication gateway for the Streamlit web service."""
from __future__ import annotations
import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from collections import deque
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, WSMsgType, WSServerHandshakeError, web
from multidict import CIMultiDict
from yarl import URL

COOKIE = "__Host-crypto_session"
CSRF = "__Host-crypto_csrf"
DEADLINES = {3600: "1 小時", 14400: "4 小時", 43200: "12 小時", 86400: "1 天"}
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"}
MAX = 200 * 1024 * 1024
PROXY_ASSERTION = "X-Crypto-Proxy-Key"
PROXY_EXPIRY = "X-Crypto-Session-Expiry"

def config_status(value, minimum):
    return "missing" if not value else "too_short" if len(value) < minimum else "ok"

def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

def unb64(s):
    return base64.urlsafe_b64decode(s+"="*((-len(s))%4))

class Auth:
    def __init__(self, password, session_secret, clock=time.time):
        self.password = password
        self.password_status = config_status(password, 20)
        self.secret_status = config_status(session_secret, 32)
        self.ready = self.password_status == self.secret_status == "ok"
        self.key = hmac.new(session_secret.encode(), b"crypto-login-v1\0"+password.encode(), hashlib.sha256).digest()
        self.clock = clock
        self.attempts = deque()
        self.revoked = {}
        self.proxy_key = secrets.token_urlsafe(32)

    def password_ok(self, value):
        return self.ready and hmac.compare_digest(hashlib.sha256(value.encode()).digest(), hashlib.sha256(self.password.encode()).digest())

    def allowed(self):
        now = self.clock()
        while self.attempts and now-self.attempts[0]>=60:
            self.attempts.popleft()
        if len(self.attempts)>=5:
            return False
        self.attempts.append(now)
        return True

    def issue(self, seconds):
        if not self.ready or seconds not in DEADLINES:
            raise ValueError("invalid duration or config")
        now=int(self.clock())
        payload=b64(json.dumps({"iat":now,"exp":now+seconds,"jti":secrets.token_hex(16)},separators=(",",":")).encode())
        sig=b64(hmac.new(self.key,payload.encode(),hashlib.sha256).digest())
        return payload+"."+sig

    def verify(self, token):
        if not self.ready or not isinstance(token,str) or len(token)>1024:
            return None
        try:
            payload,sig=token.split(".")
            expected=b64(hmac.new(self.key,payload.encode(),hashlib.sha256).digest())
            if not hmac.compare_digest(sig,expected):
                return None
            obj=json.loads(unb64(payload))
            now=int(self.clock())
            self.revoked={k:v for k,v in self.revoked.items() if v>now}
            if (type(obj["iat"]) is not int or type(obj["exp"]) is not int or not isinstance(obj["jti"],str)
                or obj["iat"]>now or obj["exp"]<=now or obj["exp"]-obj["iat"] not in DEADLINES
                or obj["jti"] in self.revoked):
                return None
            return obj
        except (ValueError,KeyError,TypeError,UnicodeError):
            return None

    def revoke(self, token):
        obj=self.verify(token)
        if obj:
            self.revoked[obj["jti"]]=obj["exp"]

def page(title, body, code=200):
    content=f"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#101923;color:#eef2f5;font:16px system-ui,sans-serif;min-height:100vh;display:grid;place-items:center;padding:24px}}main{{width:min(100%,420px);border:1px solid #344553;background:#182531;padding:28px;border-radius:16px}}h1{{font-size:24px;margin:0 0 14px}}p{{line-height:1.6;color:#c3cdd6}}label{{display:block;margin:16px 0 8px}}input,select,button{{width:100%;padding:12px;border-radius:8px;border:1px solid #4b6073;background:#101923;color:#eef2f5;font:inherit}}button{{margin-top:22px;background:#f3bb43;color:#12202b;border:0;font-weight:bold;cursor:pointer}}a{{color:#f3bb43}}.error{{color:#ffb4b4}}small{{display:block;margin-top:16px;color:#aebcc9;line-height:1.5}}
</style></head><body><main><h1>{html.escape(title)}</h1>{body}</main></body></html>"""
    return web.Response(text=content,status=code,content_type="text/html",headers={
        "Cache-Control":"no-store","Content-Security-Policy":"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
        "X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer"})

def safe_cookie(response,name,value,age):
    response.set_cookie(name,value,max_age=age,path="/",secure=True,httponly=True,samesite="Strict" if name==CSRF else "Lax")

def clear_cookie(response,name):
    safe_cookie(response,name,"",0)

def login_form(auth,error="",status=200):
    if not auth.ready:
        return page("安全登入尚未設定","<p>請管理員確認 Render 環境變數及最新部署。網站目前不開放未驗證存取。</p><small>請至 Render Logs 檢查 AUTH_CONFIG 診斷結果，不會顯示密碼內容。</small>",503)
    csrf=secrets.token_urlsafe(32)
    opts="".join(f'<option value="{s}">{label}</option>' for s,label in DEADLINES.items())
    msg=f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
    r=page("Crypto Strategy Web｜安全登入",msg+f'<form method="post" action="/_auth/login"><input type="hidden" name="csrf" value="{csrf}"><label for="password">網站密碼</label><input id="password" name="password" type="password" autocomplete="current-password" required maxlength="1024"><label for="duration">本裝置記住登入時間</label><select id="duration" name="duration">{opts}</select><button type="submit">登入</button></form><small>期限從登入時開始計算；使用私人瀏覽器或清除 Cookie 後需重新登入。共用裝置請選短期限，離開時登出。</small>',status)
    safe_cookie(r,CSRF,csrf,600)
    return r

def csrf_valid(request,data):
    a=request.cookies.get(CSRF,"")
    b=data.get("csrf","")
    return bool(a) and isinstance(b,str) and hmac.compare_digest(a,b)

def clean_headers(headers):
    nominated={x.strip().lower() for v in headers.getall("Connection",[]) for x in v.split(",")}
    return CIMultiDict((k,v) for k,v in headers.items() if k.lower() not in HOP|nominated)

def upstream_headers(req,auth,obj):
    h=clean_headers(req.headers)
    for k in list(h):
        if k.lower() in {PROXY_ASSERTION.lower(),PROXY_EXPIRY.lower(),"forwarded","x-forwarded-host","x-forwarded-proto"} or k.lower().startswith("sec-websocket-"):
            h.popall(k,None)
    h[PROXY_ASSERTION]=auth.proxy_key
    h[PROXY_EXPIRY]=str(obj["exp"])
    h["X-Forwarded-Proto"]="https"
    h["X-Forwarded-Host"]=req.host
    # Do not forward gateway credentials to the Streamlit application.
    h.popall("Cookie",None)
    from http.cookies import SimpleCookie
    cookies=SimpleCookie()
    for k,v in req.cookies.items():
        if k not in (COOKIE,CSRF):
            cookies[k]=v
    if cookies:
        h["Cookie"]="; ".join(m.OutputString() for m in cookies.values())
    return h

def target(req,base):
    # Fixed loopback origin, never a client-supplied destination.
    return URL(base+req.raw_path,encoded=True)

async def pipe_ws(src,dst):
    async for m in src:
        if m.type==WSMsgType.TEXT:
            await dst.send_str(m.data)
        elif m.type==WSMsgType.BINARY:
            await dst.send_bytes(m.data)
        elif m.type in (WSMsgType.CLOSE,WSMsgType.CLOSED,WSMsgType.ERROR):
            break

def create_app(auth,upstream="http://127.0.0.1:8501"):
    app=web.Application(client_max_size=MAX)
    async def resources(app):
        async with ClientSession(cookie_jar=DummyCookieJar(),auto_decompress=False,timeout=ClientTimeout(total=120),trust_env=False) as session:
            app["client"]=session
            yield
    app.cleanup_ctx.append(resources)
    async def login(req):
        if req.method=="GET":
            if auth.verify(req.cookies.get(COOKIE)):
                raise web.HTTPFound("/")
            return login_form(auth)
        if not auth.ready:
            return login_form(auth)
        if req.content_length is None or req.content_length>8192:
            return login_form(auth,"登入資料格式不正確。",400)
        data=await req.post()
        if not csrf_valid(req,data):
            return login_form(auth,"登入頁已過期，請重新輸入。",403)
        if not auth.allowed():
            return login_form(auth,"登入嘗試過多，請稍候一分鐘。",429)
        value=data.get("password","")
        if not isinstance(value,str) or not auth.password_ok(value):
            return login_form(auth,"密碼錯誤。",401)
        try: seconds=int(data.get("duration",0))
        except (TypeError,ValueError): seconds=0
        if seconds not in DEADLINES:
            return login_form(auth,"請選擇有效期限。",400)
        r=web.HTTPSeeOther("/",headers={"Cache-Control":"no-store"})
        safe_cookie(r,COOKIE,auth.issue(seconds),seconds);clear_cookie(r,CSRF)
        return r
    async def logout(req):
        if req.method=="GET":
            csrf=secrets.token_urlsafe(32)
            r=page("登出",f'<p>登出後本瀏覽器需重新輸入密碼。</p><form method="post" action="/_auth/logout"><input type="hidden" name="csrf" value="{csrf}"><button>確認登出</button></form><p><a href="/">返回策略網站</a></p>')
            safe_cookie(r,CSRF,csrf,600);return r
        if req.content_length is None or req.content_length>8192:
            return web.Response(status=400)
        if not csrf_valid(req,await req.post()):
            return web.Response(status=403)
        auth.revoke(req.cookies.get(COOKIE))
        r=web.HTTPSeeOther("/_auth/login",headers={"Cache-Control":"no-store"})
        clear_cookie(r,COOKIE);clear_cookie(r,CSRF)
        return r
    async def health(req):
        return web.json_response({"status":"ok" if auth.ready else "auth_configuration_required"},status=200 if auth.ready else 503,headers={"Cache-Control":"no-store"})
    async def proxy(req):
        token=req.cookies.get(COOKIE);obj=auth.verify(token)
        ws=req.headers.get("Upgrade","").lower()=="websocket"
        if not obj:
            if ws or req.method not in ("GET","HEAD"):
                return web.Response(status=401)
            return web.HTTPFound("/_auth/login",headers={"Cache-Control":"no-store"})
        session=req.app["client"];h=upstream_headers(req,auth,obj)
        if ws:
            origin=req.headers.get("Origin","")
            # Streamlit also validates Origin and XSRF; do not disable either.
            allowed_origins={"https://"+req.host}
            if req.host.split(":")[0] in ("localhost","127.0.0.1"):
                allowed_origins.add("http://"+req.host)
            if not origin or origin not in allowed_origins:
                return web.Response(status=403)
            protocols=[x.strip() for x in req.headers.get("Sec-WebSocket-Protocol","").split(",") if x.strip()]
            try:
                async with session.ws_connect(target(req,upstream),headers=h,protocols=protocols,max_msg_size=MAX,compress=0) as backend:
                    downstream=web.WebSocketResponse(protocols=[backend.protocol] if backend.protocol else [],max_msg_size=MAX,compress=False)
                    await downstream.prepare(req)
                    async def expiry():
                        while auth.verify(token):
                            await asyncio.sleep(min(2,max(.1,obj["exp"]-auth.clock())))
                    tasks=[asyncio.create_task(pipe_ws(downstream,backend)),asyncio.create_task(pipe_ws(backend,downstream)),asyncio.create_task(expiry())]
                    try: await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for task in tasks: task.cancel()
                        await asyncio.gather(*tasks,return_exceptions=True)
                        await downstream.close(code=1008 if not auth.verify(token) else 1000)
                    return downstream
            except (OSError,ClientError,asyncio.TimeoutError):
                return web.Response(status=502)
        try:
            async with session.request(req.method,target(req,upstream),headers=h,data=req.content if req.can_read_body else None,allow_redirects=False) as src:
                headers=clean_headers(src.headers)
                headers["Cache-Control"]="no-store"
                headers["Referrer-Policy"]="no-referrer"
                headers["X-Content-Type-Options"]="nosniff"
                headers["X-Frame-Options"]="SAMEORIGIN"
                r=web.StreamResponse(status=src.status,headers=headers)
                await r.prepare(req)
                async for chunk in src.content.iter_chunked(65536):
                    await r.write(chunk)
                await r.write_eof()
                return r
        except (OSError,ClientError,asyncio.TimeoutError):
            return web.Response(status=503,text="服務啟動中，請稍候重新整理。")
    app.router.add_get("/_auth/login",login)
    app.router.add_post("/_auth/login",login)
    app.router.add_get("/_auth/logout",logout)
    app.router.add_post("/_auth/logout",logout)
    app.router.add_get("/_auth/health",health)
    app.router.add_route("*","/{rest:.*}",proxy)
    return app

def main():
    auth=Auth(os.environ.get("APP_PASSWORD",""),os.environ.get("APP_SESSION_SECRET",""))
    print(f"AUTH_CONFIG app_password={auth.password_status} session_secret={auth.secret_status}",flush=True)
    env=dict(os.environ,CRYPTO_AUTH_PROXY_KEY=auth.proxy_key)
    cmd=[sys.executable,"-m","streamlit","run","app.py","--server.address=127.0.0.1","--server.port=8501","--server.headless=true","--browser.gatherUsageStats=false"]
    if os.environ.get("RENDER_EXTERNAL_HOSTNAME"):
        cmd.append("--browser.serverAddress="+os.environ["RENDER_EXTERNAL_HOSTNAME"])
    child=subprocess.Popen(cmd,env=env)
    app=create_app(auth)
    async def watch(app):
        async def monitor():
            while child.poll() is None:
                await asyncio.sleep(2)
            print("AUTH_PROXY backend stopped",flush=True)
            os.kill(os.getpid(),signal.SIGTERM)
        task=asyncio.create_task(monitor())
        yield
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
    app.cleanup_ctx.append(watch)
    try: web.run_app(app,host="0.0.0.0",port=int(os.environ.get("PORT","8080")),access_log=None)
    finally:
        if child.poll() is None:
            child.terminate()
            try: child.wait(timeout=8)
            except subprocess.TimeoutExpired: child.kill();child.wait()

if __name__=="__main__":
    main()
