import os, time, threading, logging, httpx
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
wake=threading.Event()
class Wake(BaseHTTPRequestHandler):
    def do_POST(self): wake.set(); self.send_response(204); self.end_headers()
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
    ThreadingHTTPServer(("0.0.0.0",8000),Wake).serve_forever()
