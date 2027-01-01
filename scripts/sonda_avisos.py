import sys; sys.path.insert(0,'.')
import time,json,gzip,collections
from nowcast.avisos import Avisos
a=Avisos(); t=time.time(); a.collect(); b=a.pack(); print(round(time.time()-t,1),'s',len(b),'bytes',len(a.items))
t=time.time(); a.collect(); print('2a',round(time.time()-t,1)); d=json.loads(gzip.decompress(b)); print(d['fontes']); n=time.time()
print(collections.Counter((x['org'],x['sev'],x['ini']<=n<x['fim']) for x in d['avisos'])); print('pontos',sum(len(g) for x in d['avisos'] for g in x['g'])//2)
import base64; print('B64'+base64.b64encode(b).decode())
