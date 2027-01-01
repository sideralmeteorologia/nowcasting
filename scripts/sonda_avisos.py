import sys; sys.path.insert(0,'.')
import requests,time,re,xml.etree.ElementTree as ET
from nowcast import avisos as A
s=requests.Session(); s.headers.update(A.UA)
u,ok=A.FEEDS['inmet']; r=ET.fromstring(s.get(u,timeout=60).content); it=list(r.iter('item')); print(len(it))
for k,i in enumerate(it):
    l=i.findtext('link').strip(); d=i.findtext('description'); fim=re.search(r'Fim</th><td>([^<]+)',d); st=re.search(r'Status</th><td>([^<]+)',d)
    t=time.time(); q=s.get(l,timeout=60)
    try: a=ET.fromstring(q.content); x=(a.findtext(A.CAP+'msgType'),a.findtext(A.CAP+'status'),a.findtext(A.CAP+'references'))
    except Exception as e: x=('ERRO',str(e)[:80],q.text[:120])
    print(k,l[-5:],q.status_code,len(q.content),round(time.time()-t,1),fim and fim.group(1)[:16],st and st.group(1),x)
