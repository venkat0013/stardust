import os, time, jwt, psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from fastapi import Header, HTTPException
SECRET=os.environ["JWT_SECRET"]
POOL=ConnectionPool(os.environ["DATABASE_URL"],min_size=0,max_size=10,max_idle=240,kwargs={"row_factory":dict_row},check=ConnectionPool.check_connection)
def db(): return POOL.connection()
def init():
    with db() as c:
        c.execute("SELECT pg_advisory_xact_lock(1)")
        for s in """users(id serial PRIMARY KEY,username text UNIQUE,pw text,role text DEFAULT 'user',balance numeric DEFAULT 10000)
markets(id bigint PRIMARY KEY,title text,category text,image text,starts timestamptz,ends timestamptz,bid float,ask float,status text,updated timestamptz)
positions(user_id int,market_id bigint,side text,title text,shares numeric,cost numeric,PRIMARY KEY(user_id,market_id,side))
trades(id serial,user_id int,market_id bigint,title text,side text,action text,shares numeric,price numeric,pnl numeric,at timestamptz DEFAULT now())
orders(id serial PRIMARY KEY,user_id int,market_id bigint,side text,action text,shares float,status text DEFAULT 'PENDING',price float,error text,at timestamptz DEFAULT now())
search_cache(key text PRIMARY KEY,ids bigint[],at timestamptz)
strategies(id serial PRIMARY KEY,user_id int,keyword text,minutes int,side text,shares float,entry float,delay int,take float,stop float,active bool DEFAULT true)
runs(strategy_id int,market_id bigint,price float,closed bool DEFAULT false,PRIMARY KEY(strategy_id,market_id))""".split("\n"):
            c.execute("CREATE TABLE IF NOT EXISTS "+s)
        c.execute("ALTER TABLE strategies ADD COLUMN IF NOT EXISTS name text")
        c.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS exit_price float")
        c.execute("ALTER TABLE strategies ADD COLUMN IF NOT EXISTS market_id bigint")
        c.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS limit_price float")
        for q in ("orders ADD COLUMN IF NOT EXISTS title text","strategies ADD COLUMN IF NOT EXISTS amount float","runs ADD COLUMN IF NOT EXISTS shares float",
                  "runs ADD COLUMN IF NOT EXISTS status text","runs ADD COLUMN IF NOT EXISTS title text","runs ADD COLUMN IF NOT EXISTS at timestamptz DEFAULT now()"):
            c.execute("ALTER TABLE "+q)
        c.execute("UPDATE runs r SET shares=b.shares,status=CASE WHEN r.closed THEN 'CLOSED' ELSE 'OPEN' END FROM strategies b WHERE b.id=r.strategy_id AND r.status IS NULL")
        c.execute("UPDATE strategies SET active=false WHERE market_id IS NULL")
def token(u): return jwt.encode({"sub":str(u["id"]),"role":u["role"],"exp":time.time()+86400},SECRET,"HS256")
def user(authorization:str=Header("")):
    try: p=jwt.decode(authorization.removeprefix("Bearer "),SECRET,["HS256"])
    except jwt.PyJWTError: raise HTTPException(401,"Please log in")
    return {"id":int(p["sub"]),"role":p["role"]}
def price(m,side,action):
    buy=action=="BUY"
    v=m["ask" if buy==(side=="YES") else "bid"]
    return None if v is None else round(v if side=="YES" else 1-v,4)
