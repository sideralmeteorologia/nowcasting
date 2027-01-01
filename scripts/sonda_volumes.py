import requests, collections, time, io, zlib, json, datetime as dt, numpy as np, netCDF4
S=requests.Session(); S.headers["User-Agent"]="SideralMeteorologia/1.0 (+https://sideralmeteorologia.com.br)"
B="https://data.inpe.br/bdc/stac/v1/"
t=time.time(); r=S.get(B+"collections/br-weather-radar-cappi-1/items",params={"limit":300},timeout=60); print(r.status_code,len(r.content),round(time.time()-t,1))
F=r.json()["features"]; print(len(F),F[0]["id"]); print(json.dumps(F[0])[:2500])
by=collections.defaultdict(list)
for f in F: by["_".join(f["id"].split("_")[:-1])].append(f)
now=dt.datetime.now(dt.timezone.utc)
for k,v in sorted(by.items()):
    a=[f for f in v if "cappi15l" in f["assets"]]; d=[(dt.datetime.fromisoformat(f["properties"]["created"].replace("Z","+00:00")).replace(tzinfo=dt.timezone.utc)-dt.datetime.fromisoformat(f["properties"]["datetime"].replace("Z","+00:00")).replace(tzinfo=dt.timezone.utc)).total_seconds()/60 for f in a]
    print(k,len(v),"15l:",len(a),"atraso min",[round(x) for x in d[:6]],v[0]["id"][-12:],v[-1]["id"][-12:])
# parâmetro bbox/datetime/filtro POST search
try:
    q=S.post(B+"search",json={"collections":["br-weather-radar-cappi-1"],"datetime":(now-dt.timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M:%SZ")+"/..","limit":200},timeout=60); print("search",q.status_code,len(q.json().get("features",[])))
except Exception as e: print("search",e)
for k,v in sorted(by.items()):
    a=[f for f in v if "cappi15l" in f["assets"]]
    if not a: continue
    h=a[0]["assets"]["cappi15l"]["href"]; t=time.time(); x=S.get(h,timeout=60); el=time.time()-t
    ds=netCDF4.Dataset("x",memory=x.content)
    if k=="cemaden_petrolina": print(ds); print({n:(v.dimensions,v.shape,v.dtype,{a:str(v.getncattr(a))[:80] for a in v.ncattrs()}) for n,v in ds.variables.items()})
    nm=[n for n,v in ds.variables.items() if v.ndim>=3][0]; d=np.ma.filled(ds[nm][:].astype("f4"),np.nan).squeeze(); la=[n for n in ds.variables if n.startswith("lat")][0]; lo=[n for n in ds.variables if n.startswith("lon")][0]
    L=ds[la][:]; O=ds[lo][:]; c=np.where(np.isfinite(d),np.clip(np.rint((d+10)*2),1,255),0).astype("u1")
    z=[len(zlib.compress(np.diff(c[i],axis=1,prepend=0).astype("u1").tobytes(),6)) for i in range(c.shape[0])]
    print(k,x.status_code,len(x.content)//1000,"KB",round(el,1),"s",nm,d.shape,"lat",float(L[0]),float(L[-1]),"lon",float(O[0]),float(O[-1]),"min/max",np.nanmin(d),np.nanmax(d),"fin%",[int(100*np.isfinite(d[i]).mean()) for i in range(0,15,3)],">15 %",[round(100*float((d[i]>15).mean()),1) for i in range(0,15,2)],"zip",sum(z)//1000,z[:4], "uniq",np.unique(d[np.isfinite(d)])[:5])
