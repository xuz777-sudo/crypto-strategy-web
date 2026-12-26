import asyncio
import unittest
from aiohttp import web, WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from auth_proxy import Auth,COOKIE,CSRF,PROXY_ASSERTION,PROXY_EXPIRY,create_app

class TokenTests(unittest.TestCase):
    def test_expiry_tamper_password_rotation_and_restart(self):
        now=[1700000000]
        a=Auth("a"*30,"b"*64,lambda:now[0])
        t=a.issue(3600)
        self.assertIsNotNone(a.verify(t))
        self.assertIsNone(a.verify(t+"x"))
        self.assertIsNone(Auth("c"*30,"b"*64,lambda:now[0]).verify(t))
        self.assertIsNotNone(Auth("a"*30,"b"*64,lambda:now[0]).verify(t))
        now[0]+=3600
        self.assertIsNone(a.verify(t))
    def test_missing_configuration_and_rate_limit(self):
        a=Auth("short","b"*64)
        self.assertFalse(a.ready)
        self.assertIsNone(a.verify("abc"))
        self.assertFalse(a.password_ok("short"))
        with self.assertRaises(ValueError): a.issue(3600)
        self.assertEqual([a.allowed() for _ in range(6)],[True]*5+[False])
    def test_login_durations_and_revocation(self):
        a=Auth("a"*30,"b"*64)
        for seconds in (3600,14400,43200,86400):
            t=a.issue(seconds)
            self.assertEqual(a.verify(t)["exp"]-a.verify(t)["iat"],seconds)
            a.revoke(t)
            self.assertIsNone(a.verify(t))
        with self.assertRaises(ValueError): a.issue(999999)

class HttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now=[1700000000]
        self.auth=Auth("password-example-long-only-for-test","s"*64,lambda:self.now[0])
        app=web.Application()
        async def backend(req):
            if req.headers.get("Upgrade","").lower()=="websocket":
                ws=web.WebSocketResponse(protocols=["streamlit"]);await ws.prepare(req)
                async for msg in ws:
                    if msg.type==WSMsgType.TEXT:await ws.send_str(msg.data)
                return ws
            return web.json_response({"path":req.path,"assertion":req.headers.get(PROXY_ASSERTION),"expiry":req.headers.get(PROXY_EXPIRY),"cookie":req.headers.get("Cookie","")})
        app.router.add_route("*","/{rest:.*}",backend)
        self.backend=TestServer(app);await self.backend.start_server()
        self.client=TestClient(TestServer(create_app(self.auth,str(self.backend.make_url("/")).rstrip("/"))));await self.client.start_server()
    async def asyncTearDown(self):
        await self.client.close();await self.backend.close()
    async def sign_in(self,duration=3600,password=None):
        r=await self.client.get("/_auth/login",allow_redirects=False)
        csrf=r.cookies[CSRF].value
        await r.read()
        return await self.client.post("/_auth/login",data={"csrf":csrf,"password":password or self.auth.password,"duration":str(duration)},headers={"Cookie":f"{CSRF}={csrf}"},allow_redirects=False)
    async def test_unauthenticated_all_paths_and_header_spoof(self):
        for path in ("/","/Market_Overview","/_stcore/health"):
            r=await self.client.get(path,headers={PROXY_ASSERTION:self.auth.proxy_key},allow_redirects=False)
            self.assertEqual(r.status,302);self.assertEqual(r.headers["Location"],"/_auth/login")
    async def test_login_persistent_cookie_and_proxy_header(self):
        r=await self.sign_in(86400)
        self.assertEqual(r.status,303)
        cookie=r.cookies[COOKIE];self.assertTrue(cookie["httponly"]);self.assertTrue(cookie["secure"])
        self.assertEqual(cookie["max-age"],"86400");self.assertEqual(cookie["samesite"],"Lax")
        token=cookie.value
        reply=await self.client.get("/Scan",headers={"Cookie":f"{COOKIE}={token}; _streamlit_xsrf=abc",PROXY_ASSERTION:"spoof"})
        data=await reply.json()
        self.assertEqual(data["path"],"/Scan");self.assertEqual(data["assertion"],self.auth.proxy_key)
        self.assertNotIn(COOKIE,data["cookie"]);self.assertIn("_streamlit_xsrf=abc",data["cookie"])
        self.now[0]+=86400
        r=await self.client.get("/Scan",headers={"Cookie":f"{COOKIE}={token}"},allow_redirects=False);self.assertEqual(r.status,302)
    async def test_wrong_password_and_csrf(self):
        r=await self.sign_in(password="wrong");self.assertEqual(r.status,401);self.assertNotIn(COOKIE,r.cookies)
        r=await self.client.post("/_auth/login",data={"password":self.auth.password,"duration":"3600"},allow_redirects=False);self.assertEqual(r.status,403)
    async def test_logout_revokes_cookie(self):
        r=await self.sign_in();t=r.cookies[COOKIE].value
        r=await self.client.get("/_auth/logout",headers={"Cookie":f"{COOKIE}={t}"});csrf=r.cookies[CSRF].value
        r=await self.client.post("/_auth/logout",data={"csrf":csrf},headers={"Cookie":f"{COOKIE}={t}; {CSRF}={csrf}"},allow_redirects=False)
        self.assertEqual(r.status,303);self.assertEqual(r.cookies[COOKIE]["max-age"],"0");self.assertIsNone(self.auth.verify(t))
    async def test_websocket_auth_protocol_and_expiry(self):
        t=self.auth.issue(3600)
        origin=str(self.client.make_url("/")).rstrip("/")
        async with self.client.ws_connect("/_stcore/stream",protocols=["streamlit"],headers={"Cookie":f"{COOKIE}={t}","Origin":origin}) as ws:
            self.assertEqual(ws.protocol,"streamlit")
            await ws.send_str("hello")
            self.assertEqual((await ws.receive(timeout=3)).data,"hello")
            self.now[0]+=3600
            msg=await ws.receive(timeout=5)
            self.assertIn(msg.type,(WSMsgType.CLOSE,WSMsgType.CLOSED))
    async def test_no_config_fails_closed(self):
        self.auth.ready=False
        r=await self.client.get("/_auth/login",allow_redirects=False)
        self.assertEqual(r.status,503)

if __name__=="__main__": unittest.main()
