import os, hashlib, hmac, psycopg
from fastapi import FastAPI, Depends, HTTPException
from pydantic import BaseModel, Field
from common import *
app=FastAPI(); init()
class Creds(BaseModel):
    username:str=Field(min_length=3,max_length=30)
    password:str=Field(min_length=8,max_length=100)
def hashpw(p,salt): return salt.hex()+":"+hashlib.scrypt(p.encode(),salt=salt,n=16384,r=8,p=1).hex()
@app.post("/register")
def register(x:Creds):
    name=x.username.lower()
    role="admin" if name==os.getenv("ADMIN_USERNAME","").lower() else "user"
    try:
        with db() as c: u=c.execute("INSERT INTO users(username,pw,role) VALUES(%s,%s,%s) RETURNING *",(name,hashpw(x.password,os.urandom(16)),role)).fetchone()
    except psycopg.errors.UniqueViolation: raise HTTPException(409,"Username taken")
    return {"token":token(u)}
@app.post("/login")
def login(x:Creds):
    with db() as c: u=c.execute("SELECT * FROM users WHERE username=%s",(x.username.lower(),)).fetchone()
    if not u or not hmac.compare_digest(u["pw"],hashpw(x.password,bytes.fromhex(u["pw"].split(":")[0]))): raise HTTPException(401,"Wrong username or password")
    return {"token":token(u)}
def current(u=Depends(user)):
    with db() as c: me=c.execute("SELECT id,username,role FROM users WHERE id=%s",(u["id"],)).fetchone()
    if not me: raise HTTPException(401,"Please log in")
    return me
def admin(me=Depends(current)):
    if me["role"]!="admin": raise HTTPException(403,"Admins only")
    return me
@app.get("/me")
def whoami(me=Depends(current)): return me
@app.get("/users")
def users(me=Depends(admin)):
    with db() as c: return c.execute("SELECT id,username,role,balance FROM users ORDER BY id").fetchall()
class Role(BaseModel):
    role:str=Field(pattern="^(user|admin)$")
@app.post("/users/{uid}/role")
def set_role(uid:int,x:Role,me=Depends(admin)):
    if uid==me["id"]: raise HTTPException(400,"You can't change your own role")
    with db() as c: c.execute("UPDATE users SET role=%s WHERE id=%s",(x.role,uid))
    return x
