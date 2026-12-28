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
                if o["action"]=="SELL":
                    free=c.execute("""SELECT coalesce((SELECT shares FROM positions WHERE user_id=%(user_id)s AND market_id=%(market_id)s AND side=%(side)s),0)
                    -coalesce((SELECT sum(b.shares) FROM runs r JOIN strategies b ON b.id=r.strategy_id WHERE b.user_id=%(user_id)s AND r.market_id=%(market_id)s AND b.side=%(side)s AND NOT r.closed),0) AS n""",o).fetchone()["n"]
                    if o["shares"]>float(free)+1e-9: raise ValueError("Not enough free shares. Stop any bot holding them first")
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
            c.execute("UPDATE runs r SET closed=true,exit_price=CASE WHEN b.side=%s THEN 1 ELSE 0 END FROM strategies b WHERE b.id=r.strategy_id AND r.market_id=%s AND NOT r.closed",(w,r["i"]))
wake=threading.Event(); dirty=threading.Event(); dirty.set()
S={"list":[],"runs":{},"at":0}
def reload(c):
    S["list"]=c.execute("SELECT * FROM strategies WHERE active").fetchall()
    S["runs"]={(r["strategy_id"],r["market_id"]):r for r in c.execute("SELECT * FROM runs WHERE strategy_id=ANY(%s)",([s["id"] for s in S["list"]],)).fetchall()}
    S["at"]=time.time()
def act(s,m):
    key=(s["id"],m["id"]); run_=S["runs"].get(key)
    if run_ and run_["closed"]: return
    age=time.time()-datetime.fromisoformat(m["starts"]).timestamp()
    p=price(m,s["side"],"SELL" if run_ else "BUY")
    if p is None or not 0<p<1 or age<0: return
    if run_:
        gain=(p-run_["price"])*100
        if not ((s["take"] and gain>=s["take"]-1e-6) or (s["stop"] and gain<=-s["stop"]+1e-6)): return
    elif age<s["delay"] or abs(p*100-s["entry"])>0.5: return
    try:
        with db() as c, c.transaction():
            if not c.execute("SELECT 1 FROM strategies WHERE id=%s AND active FOR SHARE",(s["id"],)).fetchone(): return
            c.execute("SELECT 1 FROM users WHERE id=%s FOR UPDATE",(s["user_id"],))
            if run_: ok=c.execute("UPDATE runs SET closed=true,exit_price=%s WHERE strategy_id=%s AND market_id=%s AND NOT closed RETURNING 1",(p,*key)).fetchone()
            else: ok=c.execute("INSERT INTO runs VALUES(%s,%s,%s) ON CONFLICT DO NOTHING RETURNING 1",(*key,p)).fetchone()
            if ok: fill(c,s["user_id"],m["id"],m["title"],s["side"],"SELL" if run_ else "BUY",s["shares"],p)
        S["runs"][key]={"price":p,"closed":bool(run_)}
    except ValueError as e:
        logging.warning("strategy %s: %s",s["id"],e); S["runs"][key]={"price":p,"closed":True}
def automate():
    while True:
        try:
            if dirty.is_set() or time.time()-S["at"]>900:
                dirty.clear()
                with db() as c: reload(c)
            if S["list"]:
                for m in httpx.get(f"{M}/live",timeout=10).raise_for_status().json():
                    if not (m["starts"] and m["ends"]) or m["status"]!="OPEN": continue
                    length=(datetime.fromisoformat(m["ends"])-datetime.fromisoformat(m["starts"])).total_seconds()
                    if datetime.fromisoformat(m["ends"]).timestamp()<=time.time(): continue
                    for s in S["list"]:
                        if s["keyword"].lower() in (m["title"]+" "+m["category"]).lower() and (not s["minutes"] or abs(length-s["minutes"]*60)<60): act(s,m)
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
