import os, httpx
from typing import Literal
from fastapi import FastAPI, Depends, HTTPException
from pydantic import BaseModel, Field
from common import *
app=FastAPI(); init()
M=os.getenv("MARKETS_URL","http://markets:8000")
class Order(BaseModel):
    title:str=Field("",max_length=200)
    market_id:int
    side:Literal["YES","NO"]
    action:Literal["BUY","SELL"]
    shares:float=Field(gt=0,le=100000,allow_inf_nan=False)
    limit:float|None=Field(None,gt=0,lt=100)
def ping():
    try: httpx.post(os.getenv("WORKER_URL","http://worker:8000"),timeout=2)
    except httpx.HTTPError: pass
class Strategy(BaseModel):
    name:str=Field("",max_length=40)
    keyword:str=Field(min_length=2,max_length=200)
    market_id:int|None=None
    minutes:int=Field(ge=0,le=180)
    side:Literal["YES","NO"]
    amount:float=Field(gt=0,le=100000)
    entry:float=Field(gt=0,lt=100)
    delay:int=Field(ge=0,le=10800)
    take:float=Field(ge=0,lt=100)
    stop:float=Field(ge=0,lt=100)
@app.get("/strategies")
def strategies(u=Depends(user)):
    with db() as c: return c.execute("SELECT s.*,coalesce(s.market_id,(SELECT x.market_id FROM runs x WHERE x.strategy_id=s.id ORDER BY x.market_id DESC LIMIT 1)) go_to,count(*) FILTER(WHERE r.shares>0) trades,count(*) FILTER(WHERE r.exit_price>r.price) wins,count(*) FILTER(WHERE r.exit_price<r.price) losses,coalesce(sum((r.exit_price-r.price)*r.shares),0) pnl FROM strategies s LEFT JOIN runs r ON r.strategy_id=s.id WHERE s.user_id=%s GROUP BY s.id ORDER BY s.active DESC,s.id DESC",(u["id"],)).fetchall()
@app.post("/strategies")
def add(s:Strategy,u=Depends(user)):
    with db() as c:
        if c.execute("SELECT count(*) n FROM strategies WHERE user_id=%s AND active",(u["id"],)).fetchone()["n"]>=10: raise HTTPException(400,"Limit of 10 running strategies")
        d={**s.model_dump(),"user_id":u["id"]}
        c.execute(f"INSERT INTO strategies({','.join(d)}) VALUES({','.join(['%s']*len(d))})",list(d.values()))
    ping(); return {}
@app.post("/strategies/{sid}/{action}")
def control(sid:int,action:Literal["start","stop","delete"],u=Depends(user)):
    with db() as c:
        c.execute("SELECT 1 FROM users WHERE id=%s FOR UPDATE",(u["id"],))
        bot=c.execute("SELECT active FROM strategies WHERE id=%s AND user_id=%s FOR UPDATE",(sid,u["id"])).fetchone()
        if not bot: raise HTTPException(404,"Unknown bot")
        if action=="start":
            if not bot["active"] and c.execute("SELECT count(*) n FROM strategies WHERE user_id=%s AND active",(u["id"],)).fetchone()["n"]>=10: raise HTTPException(400,"Limit of 10 running bots")
            c.execute("UPDATE strategies SET active=true WHERE id=%s",(sid,))
        elif action=="stop":
            c.execute("UPDATE strategies SET active=false WHERE id=%s",(sid,))
            c.execute("UPDATE runs SET closed=true,status=CASE WHEN status='PENDING' THEN 'CANCELLED' ELSE 'RELEASED' END WHERE strategy_id=%s AND NOT closed",(sid,))
        else:
            if bot["active"]: raise HTTPException(400,"Stop the bot first")
            c.execute("DELETE FROM runs WHERE strategy_id=%s",(sid,))
            c.execute("DELETE FROM strategies WHERE id=%s",(sid,))
    ping(); return {}
@app.post("/order")
def order(o:Order,u=Depends(user)):
    with db() as c:
        row=c.execute("INSERT INTO orders(user_id,market_id,side,action,shares,limit_price,status,title) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",(u["id"],o.market_id,o.side,o.action,o.shares,o.limit/100 if o.limit else None,"OPEN" if o.limit else "PENDING",o.title)).fetchone()
    ping()
    return row
@app.get("/order/{oid}")
def status(oid:int,u=Depends(user)):
    with db() as c: o=c.execute("SELECT status,price,error FROM orders WHERE id=%s AND user_id=%s",(oid,u["id"])).fetchone()
    if not o: raise HTTPException(404,"Unknown order")
    return o
@app.get("/orders")
def open_orders(u=Depends(user)):
    with db() as c: return c.execute("SELECT id,market_id,side,action,shares,limit_price FROM orders WHERE user_id=%s AND status='OPEN' ORDER BY id DESC",(u["id"],)).fetchall()
@app.post("/order/{oid}/cancel")
def cancel(oid:int,u=Depends(user)):
    with db() as c: c.execute("UPDATE orders SET status='CANCELLED' WHERE id=%s AND user_id=%s AND status='OPEN'",(oid,u["id"]))
    ping(); return {}
@app.get("/account")
def account(u=Depends(user)):
    with db() as c:
        me=c.execute("SELECT username,role,balance FROM users WHERE id=%s",(u["id"],)).fetchone()
        pos=c.execute("SELECT p.*,CASE p.side WHEN 'YES' THEN m.bid ELSE 1-m.ask END AS mark FROM positions p LEFT JOIN markets m ON m.id=p.market_id WHERE user_id=%s",(u["id"],)).fetchall()
        st=c.execute("""SELECT coalesce(sum(pnl),0) realized,coalesce(-sum(pnl) FILTER(WHERE pnl<0),0) losses,coalesce(sum(pnl) FILTER(WHERE pnl>0),0) profits,
        count(*) FILTER(WHERE pnl>0) wins,count(*) FILTER(WHERE pnl<0) lost,coalesce(sum(shares*price),0) volume FROM trades WHERE user_id=%s""",(u["id"],)).fetchone()
        tr=c.execute("SELECT * FROM trades WHERE user_id=%s ORDER BY id DESC LIMIT 50",(u["id"],)).fetchall()
        orders=c.execute("SELECT * FROM orders WHERE user_id=%s ORDER BY id DESC LIMIT 50",(u["id"],)).fetchall()
        runs=c.execute("SELECT r.*,b.name,b.side,(r.exit_price-r.price)*r.shares pnl FROM runs r JOIN strategies b ON b.id=r.strategy_id WHERE b.user_id=%s ORDER BY r.at DESC LIMIT 50",(u["id"],)).fetchall()
    for p in pos:
        if p["mark"] is None:
            try: p["mark"]=price(httpx.get(f"{M}/one/{p['market_id']}",timeout=10).json(),p["side"],"SELL")
            except (httpx.HTTPError,KeyError,ValueError): pass
    st["unrealized"]=sum(float(p["shares"])*p["mark"]-float(p["cost"]) for p in pos if p["mark"] is not None)
    return {**me,"stats":st,"positions":pos,"trades":tr,"orders":orders,"bot_trades":runs}
