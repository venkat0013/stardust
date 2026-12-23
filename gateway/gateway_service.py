import httpx
from fastapi import FastAPI, Request, Response, HTTPException
from fastapi.staticfiles import StaticFiles
app=FastAPI()
@app.api_route("/api/{svc}/{path:path}",methods=["GET","POST"])
async def proxy(svc:str,path:str,req:Request):
    if svc not in ("auth","markets","trading") or (svc=="markets" and path not in ("list","tags","history")): raise HTTPException(404)
    h={k:v for k,v in req.headers.items() if k in ("authorization","content-type")}
    async with httpx.AsyncClient(timeout=30) as c:
        r=await c.request(req.method,f"http://{svc}:8000/{path}",params=req.query_params,content=await req.body(),headers=h)
    return Response(r.content,r.status_code,media_type=r.headers.get("content-type"))
app.mount("/",StaticFiles(directory="gateway/static",html=True))
