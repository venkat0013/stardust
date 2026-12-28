import os, time, threading, logging, httpx
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from common import *
M=os.getenv("MARKETS_URL","http://markets:8000")
def fill(c,uid,mid,title,side,action,n,p):
    pos=c.execute("SELECT * FROM positions WHERE user_id=%s AND market_id=%s AND side=%s",(uid,mid,side)).fetchone()
    p=float(p); amt=n*p; pnl=0
    if action=="BUY":
        if not c.execute("UPDATE users SET balance=balance-%s WHERE id=%s AND balance>=%s RETURNING id",(amt,uid,amt)).fetchone(): raise ValueError("Not enough balance")
        c.execute("INSERT INTO positions VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(user_id,market_id,side) DO UPDATE SET shares=positions.shares+EXCLUDED.shares,cost=positions.cost+EXCLUDED.cost",(uid,mid,side,title,n,amt))
    else:
        if not pos or float(pos["shares"])<n-1e-9: raise ValueError("Not enough shares")
        cost=float(pos["cost"])*n/float(pos["shares"]); pnl=amt-cost
        c.execute("UPDATE users SET balance=balance+%s WHERE id=%s",(amt,uid))
        c.execute("UPDATE positions SET shares=shares-%s,cost=cost-%s WHERE user_id=%s AND market_id=%s AND side=%s",(n,cost,uid,mid,side))
        c.execute("DELETE FROM positions WHERE shares<=0.000001")
    c.execute("INSERT INTO trades(user_id,market_id,title,side,action,shares,price,pnl) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",(uid,mid,title,side,action,n,p,pnl))
def done(c,o,status,p=None,error=None):
    c.execute("UPDATE orders SET status=%s,price=%s,error=%s WHERE id=%s",(status,p,error,o["id"]))
def check_free(c,o):
    if o["action"]!="SELL": return
    free=c.execute("""SELECT coalesce((SELECT shares FROM positions WHERE user_id=%(user_id)s AND market_id=%(market_id)s AND side=%(side)s),0)
    -coalesce((SELECT sum(r.shares) FROM runs r JOIN strategies b ON b.id=r.strategy_id WHERE b.user_id=%(user_id)s AND r.market_id=%(market_id)s AND b.side=%(side)s AND NOT r.closed),0) AS n""",o).fetchone()["n"]
    if o["shares"]>float(free)+1e-9: raise ValueError("Not enough free shares. Stop any bot holding them first")
def execute(c):
    with c.transaction():
        o=c.execute("SELECT *,at<now()-interval '30 seconds' AS old FROM orders WHERE status='PENDING' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED").fetchone()
        if not o: return False
        if o["old"]:
            done(c,o,"REJECTED",error="Order expired"); return True
        try:
            r=httpx.get(f"{M}/one/{o['market_id']}",timeout=10); r.raise_for_status()
            m=r.json(); p=price(m,o["side"],o["action"])
            if not m["open"] or p is None or not 0<p<1: raise ValueError("No tradable price right now")
            with c.transaction():
                c.execute("SELECT 1 FROM users WHERE id=%s FOR UPDATE",(o["user_id"],))
                check_free(c,o)
                fill(c,o["user_id"],o["market_id"],m["title"],o["side"],o["action"],o["shares"],p)
                done(c,o,"FILLED",p)
        except ValueError as e: done(c,o,"REJECTED",error=str(e))
        except httpx.HTTPError: done(c,o,"REJECTED",error="Market unavailable")
    return True
def settle(c):
    for r in c.execute("SELECT DISTINCT market_id i FROM positions").fetchall():
        w=httpx.get(f"{M}/result/{r['i']}",timeout=20).json().get("winner")
        if not w: continue
        with c.transaction():
            for h in c.execute("SELECT DISTINCT user_id FROM positions WHERE market_id=%s",(r["i"],)).fetchall():
                c.execute("SELECT 1 FROM users WHERE id=%s FOR UPDATE",(h["user_id"],))
                for p in c.execute("SELECT * FROM positions WHERE user_id=%s AND market_id=%s",(h["user_id"],r["i"])).fetchall():
                    fill(c,p["user_id"],r["i"],p["title"],p["side"],"SELL",float(p["shares"]),1 if p["side"]==w else 0)
            c.execute("UPDATE runs r SET closed=true,exit_price=CASE WHEN b.side=%s THEN 1 ELSE 0 END,status=CASE WHEN b.side=%s THEN 'WON' ELSE 'LOST' END FROM strategies b WHERE b.id=r.strategy_id AND r.market_id=%s AND NOT r.closed AND r.status='OPEN'",(w,w,r["i"]))
wake=threading.Event(); dirty=threading.Event(); dirty.set()
S={"list":[],"runs":{},"limits":[],"at":0}; MK={}
def reload(c):
    S["list"]=c.execute("SELECT * FROM strategies WHERE active").fetchall()
    S["runs"]={(r["strategy_id"],r["market_id"]):r for r in c.execute("SELECT * FROM runs WHERE strategy_id=ANY(%s)",([s["id"] for s in S["list"]],)).fetchall()}
    S["limits"]=c.execute("SELECT * FROM orders WHERE status='OPEN'").fetchall()
    S["at"]=time.time()
def act(s,m):
    """Same fill model as the predict bot: spend a $ amount walking the book up to the max price; fees come out of shares."""
    if m.get("asks") is None: return
    key=(s["id"],m["id"]); run_=S["runs"].get(key)
    if not run_:
        with db() as c: c.execute("INSERT INTO runs(strategy_id,market_id,price,shares,status,title) VALUES(%s,%s,0,0,'PENDING',%s) ON CONFLICT DO NOTHING",(*key,m["title"]))
        run_=S["runs"][key]={"price":0,"shares":0,"status":"PENDING","closed":False}
    if run_["closed"]: return
    flip=lambda l:[[1-p,q] for p,q in l]
    bids,asks=(m["bids"],m["asks"]) if s["side"]=="YES" else (flip(m["asks"]),flip(m["bids"]))
    rate=(m.get("fee") or 0)/10000; buy=run_["status"]!="OPEN"
    if buy:
        if m["starts"] and time.time()-datetime.fromisoformat(m["starts"]).timestamp()<s["delay"]: return
        budget=s["amount"] or s["shares"]*s["entry"]/100
        spent=gross=fee=0
        for p,q in asks:
            if p>s["entry"]/100+1e-9 or budget-spent<=1e-9: break
            take=min(q,(budget-spent)/p); spent+=take*p; gross+=take; fee+=rate*min(p,1-p)*take/p
        n=gross-fee
        if n<=1e-6: return
        at=spent/n
    else:
        n=run_["shares"]
        if not bids: return
        gain=(bids[0][0]-run_["price"])*100
        if not ((s["take"] and gain>=s["take"]-1e-6) or (s["stop"] and gain<=-s["stop"]+1e-6)): return
        left=n; got=0
        for p,q in bids:
            take=min(q,left); got+=take*p-rate*min(p,1-p)*take; left-=take
        if left>1e-6: return
        at=got/n
    try:
        with db() as c, c.transaction():
            if not c.execute("SELECT 1 FROM strategies WHERE id=%s AND active FOR SHARE",(s["id"],)).fetchone(): return
            c.execute("SELECT 1 FROM users WHERE id=%s FOR UPDATE",(s["user_id"],))
            if buy: ok=c.execute("UPDATE runs SET price=%s,shares=%s,status='OPEN' WHERE strategy_id=%s AND market_id=%s AND status='PENDING' RETURNING 1",(at,n,*key)).fetchone()
            else: ok=c.execute("UPDATE runs SET closed=true,exit_price=%s,status='SOLD' WHERE strategy_id=%s AND market_id=%s AND status='OPEN' AND NOT closed RETURNING 1",(at,*key)).fetchone()
            if ok: fill(c,s["user_id"],m["id"],m["title"],s["side"],"BUY" if buy else "SELL",n,at)
        S["runs"][key]={"price":at,"shares":n,"status":"OPEN","closed":not buy}
    except ValueError as e:
        logging.warning("bot %s: %s",s["id"],e); run_["closed"]=True
        with db() as c: c.execute("UPDATE runs SET closed=true,status='REJECTED' WHERE strategy_id=%s AND market_id=%s",key)
def ended(m): return bool(m["ends"]) and datetime.fromisoformat(m["ends"]).timestamp()<=time.time()
def market(mid,live):
    if mid in live: return live[mid]
    old=MK.get(mid)
    if not old or time.time()-old[0]>300:
        r=httpx.get(f"{M}/one/{mid}",timeout=10)
        old=MK[mid]=(time.time(),r.json() if r.status_code==200 else None)
    return old[1]
def limit_fill(o,m):
    p=price(m,o["side"],o["action"])
    over=ended(m)
    if not over and (m["status"]!="OPEN" or p is None or not 0<p<1): return
    if not over and (p>o["limit_price"]+1e-9 if o["action"]=="BUY" else p<o["limit_price"]-1e-9): return
    with db() as c, c.transaction():
        if not c.execute("SELECT 1 FROM orders WHERE id=%s AND status='OPEN' FOR UPDATE SKIP LOCKED",(o["id"],)).fetchone(): return
        if over: done(c,o,"CANCELLED",error="Market ended")
        else:
            try:
                with c.transaction():
                    c.execute("SELECT 1 FROM users WHERE id=%s FOR UPDATE",(o["user_id"],))
                    check_free(c,o)
                    fill(c,o["user_id"],m["id"],m["title"],o["side"],o["action"],o["shares"],p)
                    done(c,o,"FILLED",p)
            except ValueError as e: done(c,o,"REJECTED",error=str(e))
    S["limits"]=[x for x in S["limits"] if x["id"]!=o["id"]]
ROUND={}; TRIED={}
def current(s):
    """The bot's market for this moment: rolls to the series' live round, with prices from the order book."""
    m=ROUND.get(s["id"])
    if not m or ended(m) or m["status"]!="OPEN":
        if time.time()-TRIED.get(s["id"],0)<5: return None
        TRIED[s["id"]]=time.time()
        r=httpx.get(f"{M}/round/{s['market_id']}",timeout=20)
        if r.status_code!=200:
            logging.warning("bot %s: no current round (%s) %s",s["id"],r.status_code,r.text[:200]); return None
        m=r.json()
        if ended(m):  # not a recurring series and it is over
            with db() as c: c.execute("UPDATE strategies SET active=false WHERE id=%s",(s["id"],))
            dirty.set(); return None
        with db() as c: c.execute("UPDATE runs SET closed=true,status='MISSED' WHERE strategy_id=%s AND market_id<>%s AND status='PENDING'",(s["id"],m["id"]))
        if m["id"]!=s["market_id"]:
            with db() as c: c.execute("UPDATE strategies SET market_id=%s,keyword=%s WHERE id=%s",(m["id"],m["title"][:200],s["id"]))
            logging.warning("bot %s moved to market %s",s["id"],m["id"]); s["market_id"]=m["id"]
        ROUND[s["id"]]=m
    r=httpx.get(f"{M}/book",params={"id":m["id"]},timeout=10)
    if r.status_code!=200: return None
    b=r.json()
    return {**m,"bids":b["bids"],"asks":b["asks"],"bid":b["bids"][0][0] if b["bids"] else None,"ask":b["asks"][0][0] if b["asks"] else None}
def automate():
    while True:
        try:
            if dirty.is_set() or time.time()-S["at"]>900:
                dirty.clear()
                with db() as c: reload(c)
            if S["list"] or S["limits"]:
                live={m["id"]:m for m in httpx.get(f"{M}/live",timeout=10).raise_for_status().json()} if S["limits"] or any(not x["market_id"] for x in S["list"]) else {}
                for o in list(S["limits"]):
                    m=market(o["market_id"],live)
                    if m: limit_fill(o,m)
                for s in S["list"]:
                    if s["market_id"]:
                        m=current(s)
                        found=[m] if m else []
                    else:
                        found=[m for m in live.values() if m["starts"] and m["ends"] and s["keyword"].lower() in (m["title"]+" "+m["category"]).lower()
                        and (not s["minutes"] or abs((datetime.fromisoformat(m["ends"])-datetime.fromisoformat(m["starts"])).total_seconds()-s["minutes"]*60)<60)]
                    for m in found:
                        if m["status"]=="OPEN" and not ended(m): act(s,m)
        except Exception:
            logging.exception("strategy error"); dirty.set(); time.sleep(5)
        time.sleep(2)
class Wake(BaseHTTPRequestHandler):
    def do_POST(self): dirty.set(); wake.set(); self.send_response(204); self.end_headers()
def orders(c):
    while execute(c): pass
def run(job,event,every):
    while True:
        try:
            with db() as c:
                c.autocommit=True; job(c)
        except Exception: logging.exception("worker error")
        event.wait(every); event.clear()
if __name__=="__main__":
    init()
    threading.Thread(target=run,args=(settle,threading.Event(),int(os.getenv("SETTLE_SECONDS","900"))),daemon=True).start()
    threading.Thread(target=run,args=(orders,wake,int(os.getenv("ORDER_SWEEP_SECONDS","900"))),daemon=True).start()
    threading.Thread(target=automate,daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0",8000),Wake).serve_forever()
