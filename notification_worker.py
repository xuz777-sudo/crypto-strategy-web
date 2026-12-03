"""Scheduled alerts only. Never writes orders or existing scan/trade data."""
import os
import sys
import time
import uuid
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import pandas as pd
import requests
from bybit_client import BybitClient
from cloud_state import CloudStateStore
from notification_scoring import analyze_symbol, build_precision_queue, analyze_precision_symbol

STATE = "notifications/latest"
HEALTH = "notifications/health"
QUOTA = "notifications/line_budget"
TW = ZoneInfo("Asia/Taipei")

def now():
    return datetime.now(timezone.utc)

def stamp():
    return now().isoformat()

def load(store,key):
    return (store.load(key) or {}).get("payload",{})

class ClosedClient(BybitClient):
    def _get(self,path,params=None):
        time.sleep(.12)
        return super()._get(path,params)
    def kline(self,symbol,interval="5",limit=300,start_ms=None,end_ms=None):
        df=super().kline(symbol,interval,limit,start_ms,end_ms)
        return df[df["startTime"]+pd.Timedelta(minutes=int(interval))<=pd.Timestamp.now(tz="UTC")].copy()

def universe(client,store,cfg):
    inst=client.instruments_linear_usdt()
    ticker=client.tickers_linear()
    if inst.empty or ticker.empty:
        raise RuntimeError("empty market")
    allowed=set(inst["symbol"])
    if cfg.get("exchange_filter")=="僅幣安可交易 USDT 永續":
        p=load(store,"market_data/binance_symbols")
        age=time.time()-float(p.get("fetched_at",0))
        if not 0<=age<=86400 or not p.get("symbols"):
            raise RuntimeError("Binance snapshot missing or expired")
        base=p["symbols"]
        allowed={r["symbol"] for r in inst.to_dict("records") if r["symbol"] in base and r.get("baseCoin")==base[r["symbol"]]}
    x=ticker[ticker["symbol"].isin(allowed)].copy().drop_duplicates("symbol")
    if cfg.get("mode")=="快速測試｜流動性前 N":
        x=x.sort_values("turnover24h",ascending=False).head(max(10,min(200,int(cfg.get("quick_n",30)))))
    else:
        x=x.sort_values("symbol")
    if x.empty: raise RuntimeError("empty universe")
    return x.to_dict("records")

def side(row):
    d=row.get("方向代碼")
    return "LONG" if d in ("LONG","LEAN_LONG") else "SHORT" if d in ("SHORT","LEAN_SHORT") else "NEUTRAL"

def market(client,store,cfg,deadline,dry=False):
    metas=universe(client,store,cfg)
    if dry: metas=metas[:10]
    rows=[]; errors=0
    for m in metas:
        if time.monotonic()>deadline: raise RuntimeError("scan timeout")
        try: rows.append(analyze_symbol(client,m["symbol"],m))
        except requests.HTTPError: raise
        except Exception: errors+=1
    if not rows or errors>len(metas)*.1: raise RuntimeError("scan errors")
    q=build_precision_queue(pd.DataFrame(rows),cfg.get("precision_include_mode","多空就緒＋高分觀察"),int(cfg.get("precision_watch_threshold",70)))
    prec=[]
    for r in q.to_dict("records"):
        if time.monotonic()>deadline: raise RuntimeError("precision timeout")
        try: prec.append(analyze_precision_symbol(client,r,int(cfg.get("precision_trigger_score",70))))
        except requests.HTTPError: raise
        except Exception: errors+=1
    if errors>len(metas)*.1: raise RuntimeError("precision errors")
    return rows,prec,len(metas),errors

def top_rows(prec):
    out=[]
    for d in ("多頭","空頭"):
        pool=[r for r in prec if r.get("精查方向")==d and r.get("最終判定") in (d+"進場條件成立","等待"+d+"進場觸發","保留觀察")]
        pool.sort(key=lambda r:float(r.get("最終精查分數",0)),reverse=True)
        out+=pool[:3]
    return out

def report(top,total,errors,cfg):
    lines=["每小時多空排行榜｜Bybit 策略（已收盤K）",now().astimezone(TW).strftime("%Y-%m-%d %H:%M 台灣"),f'範圍：{cfg.get("exchange_filter","Bybit")}｜{total}檔，錯誤{errors}檔']
    for d in ("多頭","空頭"):
        lines.append(d+" TOP 3")
        subset=[r for r in top if r["精查方向"]==d]
        for i,r in enumerate(subset,1):
            lines.append(f'{i}. {r["交易對"]}｜{r["最終精查分數"]}分｜{r["最終判定"]}')
        if not subset: lines.append("無合格候選")
    lines.append("策略資訊，非真實下單。")
    return "\n".join(lines)

def telegram(message):
    token=os.environ.get("TELEGRAM_BOT_TOKEN","")
    chat=os.environ.get("TELEGRAM_CHAT_ID","")
    if not token or not re.fullmatch(r"[0-9]+",chat):
        return "未設定私人 Telegram 收件人"
    try:
        r=requests.post("https://api.telegram.org/bot"+token+"/sendMessage",json={"chat_id":chat,"text":message[:3900]},timeout=20)
        return "PASS" if r.ok and r.json().get("ok") else f"FAIL HTTP {r.status_code}"
    except Exception: return "FAIL Telegram 網路錯誤"

def line(store,message,event_id):
    token=os.environ.get("LINE_CHANNEL_ACCESS_TOKEN","")
    user=os.environ.get("LINE_USER_ID","")
    if not token or not re.fullmatch(r"U[0-9a-fA-F]{32}",user):
        return "未設定單一 LINE 收件人"
    h={"Authorization":"Bearer "+token}
    try:
        q=requests.get("https://api.line.me/v2/bot/message/quota",headers=h,timeout=15)
        u=requests.get("https://api.line.me/v2/bot/message/quota/consumption",headers=h,timeout=15)
        if not q.ok or not u.ok: return "FAIL 無法確認 LINE 額度"
        quota=q.json()
        # Fail closed if the account is not the expected 200-message free plan.
        if quota.get("type")!="limited" or int(quota.get("value",0))!=200:
            return "停止 LINE：無法確認200則免費方案"
        used=int(u.json()["totalUsage"])
        month=now().astimezone(TW).strftime("%Y-%m")
        ledger=load(store,QUOTA)
        reserved=int(ledger.get("attempts",0)) if ledger.get("month")==month else 0
        if max(used,reserved)>=180: return "停止 LINE：達180則保護上限"
        # Reserve one push before sending; failures also count locally for safety.
        store.save(QUOTA,{"month":month,"attempts":max(used,reserved)+1,"official_usage":used,"limit":180,"updated":stamp()})
        h["X-Line-Retry-Key"]=str(uuid.uuid5(uuid.NAMESPACE_URL,event_id))
        r=requests.post("https://api.line.me/v2/bot/message/push",headers=h,json={"to":user,"messages":[{"type":"text","text":message[:4900]}]},timeout=20)
        return "PASS" if r.ok or (r.status_code==409 and r.headers.get("x-line-accepted-request-id")) else f"FAIL HTTP {r.status_code}"
    except Exception: return "FAIL LINE 連線或額度異常"

def transition(row,p,old):
    d=side(row); prior=old.get("direction"); decision=(p or {}).get("最終判定","")
    ev=[]; s=row["Symbol"]
    if prior in ("LONG","SHORT") and d in ("LONG","SHORT") and prior!=d:
        ev.append(f'{s} 方向反轉：{prior} → {d}｜多{row["MTF_LONG"]} 空{row["MTF_SHORT"]}')
    if decision in ("多頭進場條件成立","空頭進場條件成立") and old.get("decision")!=decision:
        ev.append(f'{s} {decision}｜精查{p["最終精查分數"]}分')
    return ev,{"direction":d if d!="NEUTRAL" else prior or "NEUTRAL","decision":decision}

def main():
    mode=os.environ.get("NOTIFY_MODE","probe")
    client=ClosedClient()
    if mode=="probe":
        client.server_time()
        df=client.kline("BTCUSDT","5",60)
        if len(df)<50: raise RuntimeError("not enough candles")
        print("Bybit public API probe PASS; closed candles:",len(df))
        return
    store=CloudStateStore()
    if not store.configured: raise RuntimeError("missing cloud secret")
    if mode=="test":
        msg="Crypto Strategy V0.6.3 通知測試（非交易訊號）"
        tg=telegram(msg); ln=line(store,msg,"manual-test-"+os.environ.get("GITHUB_RUN_ID",stamp()))
        store.save(HEALTH,{"updated":stamp(),"mode":mode,"telegram":tg,"line":ln})
        print("Notification test finished; view private health page.")
        return
    cfg=load(store,"settings/market_scan").get("settings")
    if not cfg: raise RuntimeError("save scan settings first")
    client.server_time()
    if mode=="dry_run":
        rows,prec,total,errors=market(client,store,cfg,time.monotonic()+120,dry=True)
        store.save(HEALTH,{"updated":stamp(),"mode":mode,"market":"PASS","scanned":total,"ranked":len(top_rows(prec)),"errors":errors})
        print("Dry run PASS",total,"symbols; no push.")
        return
    if mode!="live": raise RuntimeError("invalid mode")
    state=load(store,STATE)
    previous=state.get("directions",{})
    hour=now().strftime("%Y-%m-%d-%H")
    hourly=state.get("last_hour")!=hour
    # If scope changes, invalidate older candidates rather than sending stale alerts.
    scope="|".join(str(cfg.get(k)) for k in ("mode","quick_n","exchange_filter","precision_include_mode","precision_watch_threshold","precision_trigger_score"))
    changed=state.get("scope")!=scope
    if changed: hourly=True; previous={}
    if hourly:
        rows,prec,total,errors=market(client,store,cfg,time.monotonic()+1100)
        top=top_rows(prec)
        candidates=[r["交易對"] for r in top]
        lookup={r["交易對"]:r for r in prec}
        bysym={r["Symbol"]:r for r in rows}
    else:
        candidates=state.get("candidates",[])
        top=state.get("top",[])
        total=state.get("total",0); errors=0
        bysym={}; lookup={}
        if cfg.get("exchange_filter")=="僅幣安可交易 USDT 永續":
            allowed={r["symbol"] for r in universe(client,store,cfg)}
            candidates=[s for s in candidates if s in allowed]
        for symbol in candidates:
            row=analyze_symbol(client,symbol,{"symbol":symbol})
            bysym[symbol]=row
            if side(row)!="NEUTRAL":
                lookup[symbol]=analyze_precision_symbol(client,row,int(cfg.get("precision_trigger_score",70)))
    directions={}; events=[]
    observed=set(candidates)|(set(state.get("candidates",[])) if not changed else set())
    for s in sorted(observed):
        if s not in bysym:
            if s in previous and s in candidates: directions[s]=previous[s]
            continue
        ev,new=transition(bysym[s],lookup.get(s),previous.get(s,{}))
        if s in candidates or s in previous: events.extend(ev)
        if s in candidates: directions[s]=new
    # Commit checkpoint before push: avoids repeating an uncertain send.
    # An interrupted push can be lost, but never fabricated as successful.
    history=state.get("history",[])[-49:]
    event_id="alerts-"+stamp()
    record={"time":stamp(),"hourly":hourly,"event_count":len(events),"telegram":"pending" if hourly or events else "none","line":"pending" if events else "none"}
    history.append(record)
    new={"scope":scope,"last_hour":hour if hourly else state.get("last_hour"),"candidates":candidates,"top":top,"directions":directions,"total":total,"history":history}
    store.save(STATE,new)
    if hourly or events:
        msg=report(top,total,errors,cfg) if hourly else ""
        if events: msg+=("\n\n" if msg else "")+"候選變動通知\n"+"\n".join(events)
        record["telegram"]=telegram(msg)
    if events:
        record["line"]=line(store,"候選變動通知\n"+"\n".join(events),event_id)
    store.save(STATE,new)
    store.save(HEALTH,{"updated":stamp(),"mode":mode,"market":"PASS","scanned":total if hourly else len(candidates),"ranked":len(top),"errors":errors,"telegram":record["telegram"],"line":record["line"]})
    print("Live cycle completed; private results stored.")

if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        # Public Actions logs must not expose tokens, recipient IDs, or private candidate lists.
        reason=("HTTP "+str(exc.response.status_code)) if isinstance(exc,requests.HTTPError) and exc.response is not None else type(exc).__name__
        safe_reasons={"Binance snapshot missing or expired","save scan settings first","scan timeout","precision timeout","scan errors","precision errors","empty market","empty universe","missing cloud secret","not enough candles"}
        if str(exc) in safe_reasons: reason=str(exc)
        if os.environ.get("NOTIFY_MODE","probe")!="probe":
            try:
                CloudStateStore().save(HEALTH,{"updated":stamp(),"mode":os.environ.get("NOTIFY_MODE"),"market":"FAIL","reason":reason})
            except Exception: pass
        print("Notification job FAIL:",reason)
        sys.exit(1)
