import os, time, jwt, psycopg
from psycopg.rows import dict_row
from fastapi import Header, HTTPException
SECRET=os.environ["JWT_SECRET"]
def db(): return psycopg.connect(os.environ["DATABASE_URL"],row_factory=dict_row)
def init():
    with db() as c:
        c.execute("SELECT pg_advisory_xact_lock(1)")
        for s in """users(id serial PRIMARY KEY,username text UNIQUE,pw text,role text DEFAULT 'user',balance numeric DEFAULT 10000)
markets(id bigint PRIMARY KEY,title text,category text,image text,starts timestamptz,ends timestamptz,bid float,ask float,status text,updated timestamptz)
positions(user_id int,market_id bigint,side text,title text,shares numeric,cost numeric,PRIMARY KEY(user_id,market_id,side))
trades(id serial,user_id int,market_id bigint,title text,side text,action text,shares numeric,price numeric,pnl numeric,at timestamptz DEFAULT now())
orders(id serial PRIMARY KEY,user_id int,market_id bigint,side text,action text,shares float,status text DEFAULT 'PENDING',price float,error text,at timestamptz DEFAULT now())
search_cache(key text PRIMARY KEY,ids bigint[],at timestamptz)""".split("\n"):
            c.execute("CREATE TABLE IF NOT EXISTS "+s)
def token(u): return jwt.encode({"sub":str(u["id"]),"role":u["role"],"exp":time.time()+86400},SECRET,"HS256")
def user(authorization:str=Header("")):
    try: p=jwt.decode(authorization.removeprefix("Bearer "),SECRET,["HS256"])
    except jwt.PyJWTError: raise HTTPException(401,"Please log in")
    return {"id":int(p["sub"]),"role":p["role"]}
def price(m,side,action):
    buy=action=="BUY"
    v=m["ask" if buy==(side=="YES") else "bid"]
    return None if v is None else round(v if side=="YES" else 1-v,4)
