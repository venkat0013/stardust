import os, re, time, threading, logging, httpx
from urllib.parse import urlparse
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException
from common import *
app=FastAPI(); init()
api=httpx.Client(base_url=os.getenv("PREDICT_API_URL","https://api.predict.fun"),headers={"x-api-key":os.getenv("PREDICT_API_KEY","")},timeout=15)
SYNC=int(os.getenv("SYNC_SECONDS","900")); SHORT=3*3600; cache={}; LIVE={}; TTL=int(os.getenv("SEARCH_TTL_SECONDS","1800"))
def get(path,**q):
    r=api.get(path,params=q); r.raise_for_status(); return r.json()
def short(m): return bool(m["starts"] and m["ends"]) and (m["ends"]-m["starts"]).total_seconds()<SHORT
def ts(s): return datetime.fromisoformat(s.replace("Z","+00:00")) if s else None
def quotes(ids):
    out={}
    for i in range(0,len(ids),100):
        for b in get("/v1/markets/orderbooks",ids=",".join(map(str,ids[i:i+100])))["data"]:
            out[b["marketId"]]=(max((p for p,_ in b["bids"]),default=None),min((p for p,_ in b["asks"]),default=None))
    return out
TAGS={}; HIST={}
def rows_of(g):
    for t in g.get("tags") or []: TAGS.setdefault(t["name"],set()).update(m["id"] for m in g.get("markets",[]))
    return [dict(id=m["id"],title=m.get("question") or m["title"],category=g["title"],slug=g.get("slug"),image=m.get("imageUrl") or g.get("imageUrl"),starts=ts(g.get("startsAt")),ends=ts(g.get("endsAt")),status=m.get("tradingStatus","OPEN")) for m in g.get("markets",[])]
def keep(rows):
    LIVE.update({x["id"]:x for x in rows if short(x)})
    rows=[x for x in rows if not short(x)]; q=quotes([x["id"] for x in rows])
    if rows:
        with db() as c:
            for x in rows:
                x["bid"],x["ask"]=q.get(x["id"],(None,None))
                c.execute("""INSERT INTO markets VALUES(%(id)s,%(title)s,%(category)s,%(image)s,%(starts)s,%(ends)s,%(bid)s,%(ask)s,%(status)s,now())
                ON CONFLICT(id) DO UPDATE SET bid=EXCLUDED.bid,ask=EXCLUDED.ask,status=EXCLUDED.status,updated=now()""",x)
    return rows
def sync(full):
    rows=[]; after=None
    for _ in range(30):
        r=get("/v1/categories",first=100,status="OPEN",**({"after":after} if after else {}))
        for g in r["data"]: rows+=rows_of(g)
        after=r.get("cursor")
        if not after: break
    for i,x in list(LIVE.items()):
        if x["ends"]<datetime.now(timezone.utc): LIVE.pop(i,None)
    if full:
        keep(rows)
        with db() as c: c.execute("DELETE FROM markets WHERE updated<now()-make_interval(secs=>%s)",(TTL,))
    else: LIVE.update({x["id"]:x for x in rows if short(x)})
def loop():
    last=0
    while True:
        full=time.time()-last>=SYNC
        try:
            sync(full)
            if full: last=time.time()
        except Exception: logging.exception("sync failed")
        time.sleep(60)
threading.Thread(target=loop,daemon=True).start()
def live(rows):
    ids=[m["id"] for m in rows if short(m)]
    need=[i for i in ids if time.time()-cache.get(i,(0,))[0]>2]
    if need:
        try:
            q=quotes(need)
            for i in need: cache[i]=(time.time(),q.get(i,(None,None)))
        except httpx.HTTPError: logging.warning("live quote failed")
    for m in rows:
        m["live"]=short(m)
        if m["live"]:
            t,q=cache.get(m["id"],(0,(None,None)))
            m["bid"],m["ask"]=q if time.time()-t<10 else (None,None)
    return rows
def find(q):
    link="predict.fun/" in q
    key=urlparse(q if "://" in q else "https://"+q).path.rstrip("/").split("/")[-1] if link else q.lower()
    k=("link:" if link else "q:")+key
    hit=[dict(m) for m in list(LIVE.values()) if (m["slug"]==key if link else key in (m["title"]+m["category"]).lower())]
    with db() as c:
        old=c.execute("SELECT ids FROM search_cache WHERE key=%s AND at>now()-make_interval(secs=>%s)",(k,TTL)).fetchone()
        rows=[]
        if old: rows=c.execute("SELECT * FROM markets WHERE id=ANY(%s)",(old["ids"],)).fetchall()
        elif not link: rows=c.execute("SELECT * FROM markets WHERE title ILIKE %s OR category ILIKE %s LIMIT 100",(f"%{q}%",)*2).fetchall()
    if hit or rows: return hit+rows
    try:
        if link:
            if not re.fullmatch(r"[\w-]+",key): return []
            groups=[get(f"/v1/categories/{key}")["data"]]
        else:
            groups=[g if g.get("markets") else get(f"/v1/categories/{g['slug']}")["data"] for g in get("/v1/search",query=q)["data"]["categories"][:10]]
        found=[x for g in groups for x in rows_of(g)]
        long=keep(found)
    except httpx.HTTPError:
        logging.exception("search failed"); return []
    if long and len(long)==len(found):
        with db() as c: c.execute("INSERT INTO search_cache VALUES(%s,%s,now()) ON CONFLICT(key) DO UPDATE SET ids=EXCLUDED.ids,at=now()",(k,[x["id"] for x in long]))
    return [dict(x) for x in found]
KEYS={"ending":lambda m:m["ends"].timestamp() if m["ends"] else 9e12,"newest":lambda m:-m["starts"].timestamp() if m["starts"] else 0,
"high":lambda m:-(m.get("ask") or -1),"low":lambda m:m.get("ask") or 2,"title":lambda m:m["title"]}
SQL={"ending":"ends NULLS LAST","newest":"starts DESC NULLS LAST","high":"ask DESC NULLS LAST","low":"ask NULLS LAST","title":"title"}
@app.get("/list")
def markets(q:str="",sort:str="ending",kind:str="all",page:int=0,tag:str=""):
    sort=sort if sort in KEYS else "ending"; off=max(page,0)*24
    if q.strip(): rows=[m for m in find(q.strip()[:200]) if kind=="all" or short(m)==(kind=="live")]
    else:
        ids=list(TAGS.get(tag,()))
        rows=[] if kind=="long" else [dict(m) for m in list(LIVE.values()) if not tag or m["id"] in ids]
        if kind!="live":
            with db() as c: rows+=c.execute(f"SELECT * FROM markets WHERE (ends IS NULL OR ends>now()) AND (%s OR id=ANY(%s)) ORDER BY {SQL[sort]},id LIMIT %s",(not tag,ids,off+24)).fetchall()
    if sort in ("high","low"): live(rows)
    return live(sorted(rows,key=KEYS[sort])[off:off+24])
@app.get("/one/{mid}")
def one(mid:int):
    m=dict(LIVE[mid]) if mid in LIVE else None
    if not m:
        with db() as c: m=c.execute("SELECT * FROM markets WHERE id=%s",(mid,)).fetchone()
    if not m:
        slug=get(f"/v1/markets/{mid}")["data"].get("categorySlug")
        found=rows_of(get(f"/v1/categories/{slug}")["data"]); keep(found)
        m=next((x for x in found if x["id"]==mid),None)
    if not m: raise HTTPException(404,"Unknown market")
    m=live([m])[0]
    m["open"]=m["status"]=="OPEN" and (not m["ends"] or m["ends"]>datetime.now(timezone.utc))
    return m
@app.get("/result/{mid}")
def result(mid:int):
    m=get(f"/v1/markets/{mid}")["data"]
    won=next((o for o in m.get("outcomes",[]) if o.get("status")=="WON"),None)
    return {"winner":None if not won else "YES" if won["indexSet"]==1 else "NO"}
@app.get("/tags")
def tags(): return sorted(list(TAGS),key=lambda t:-len(TAGS[t]))[:8]
RANGES={"1D":(86400,"1h"),"1W":(7*86400,"1h"),"1M":(30*86400,"1d"),"ALL":(364*86400,"1w")}
@app.get("/history")
def history(id:int,range:str="1M"):
    span,res=RANGES.get(range,RANGES["1M"]); old=HIST.get((id,span))
    if old and time.time()-old[0]<300: return old[1]
    try: s=get(f"/v1/markets/{id}/timeseries",metric="chance",resolution=res,limit=250,**{"from":int(time.time()-span)})["data"]["series"]
    except (httpx.HTTPError,KeyError): return []
    pts=[[p["x"],p["y"]/100 if p["y"]>1 else p["y"]] for p in sorted(s,key=lambda p:p["x"])]
    if len(HIST)>2000: HIST.clear()
    HIST[(id,span)]=(time.time(),pts)
    return pts
@app.get("/live")
def live_all(): return live([dict(m) for m in list(LIVE.values())])
