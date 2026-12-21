import re, json, sys, requests, html
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin
S = requests.Session(); S.headers['User-Agent'] = 'SideralMeteorologia/3.2 (+https://sideralmeteorologia.com.br)'
def g(u, **kw):
    try: return S.get(u, timeout=30, **kw)
    except Exception as e: print('  ERRO', u, type(e).__name__, str(e)[:100]); return None
def txt(h): return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<script.*?</script>|<style.*?</style>|<[^>]+>', ' ', h, flags=re.S)))
print('== DCRS queries')
r = g('https://redehidrometeorologica.defesacivil.rs.gov.br/')
for s in re.findall(r'<script[^>]+src=["\']([^"\']+)', r.text):
    t = g(urljoin(r.url, s)).text
    for m in re.finditer(r'`\s*(query\s+(?:Tags_data|Historic)[^`]*)`', t):
        print('-----QUERY-----'); print(m.group(1))
    i = t.find('graphql')
    if i > 0: print('GQLCTX', t[max(0,i-200):i+200])
print('== INUMET')
d = g('https://www.inumet.gub.uy/reportes/estadoActual/datos_inumet_ui_publica.mch').json()
print('keys', list(d.keys()))
for k, v in d.items():
    if isinstance(v, list): print(k, len(v), json.dumps(v[0], ensure_ascii=False)[:900])
    elif isinstance(v, dict): print(k, 'dict', list(v.keys())[:20], json.dumps(v, ensure_ascii=False)[:900])
    else: print(k, repr(v)[:200])
h = g('https://www.inumet.gub.uy/reportes/estadoActual/estadoActualDatosHorarios.mch').json()
print('horarios keys', list(h.keys()), json.dumps(h.get('variables'), ensure_ascii=False)[:900])
o = h.get('observaciones') or []
print('obs', len(o), json.dumps(o[:2], ensure_ascii=False)[:900]); print('fecha', {k: h[k] for k in h if k not in ('estaciones','variables','observaciones')})
print('== INA')
now = datetime.now(timezone.utc); a = (now - timedelta(hours=6)).strftime('%Y-%m-%dT%H:%M:%SZ'); b = now.strftime('%Y-%m-%dT%H:%M:%SZ')
for u in [f'https://alerta.ina.gob.ar/a5/obs/puntual/observaciones?var_id=27&timestart={a}&timeend={b}&format=json',
          f'https://alerta.ina.gob.ar/a5/obs/puntual/observaciones?var_id=1&timestart={a}&timeend={b}&format=json',
          f'https://alerta.ina.gob.ar/a5/obs/puntual/series?var_id=27&format=json&has_obs=true&timestart={a}',
          'https://alerta.ina.gob.ar/a5/obs/puntual/variables?format=json',
          f'https://alerta.ina.gob.ar/a5/obs/puntual/series/observaciones?var_id=27&timestart={a}&timeend={b}&format=json']:
    x = g(u)
    if x is not None: print(' ', x.status_code, len(x.content), u, '\n    ', x.text[:600].replace('\n',' '))
print('== CGE')
x = g('https://www.cgesp.org/v3/estacoes-meteorologicas.jsp'); print(txt(x.text)[:3000])
print('== CIIAGRO')
x = g('http://www.ciiagro.org.br/ema/'); t = x.text
print(txt(t)[:1500]); 
for m in re.finditer(r'(LatLng|lat\s*[:=]|marker|new google)', t): print('CTX', t[max(0,m.start()-200):m.start()+400].replace('\n',' ')); break
print('links', sorted(set(re.findall(r'href=["\']([^"\']+)', t)))[:60])
print('== EPAGRI dados-met')
x = g('https://ciram.epagri.sc.gov.br/dados-met/'); 
if x is not None:
    print(x.status_code, len(x.content)); print(sorted(set(re.findall(r'["\'](https?://[^"\']*(?:api|json|dados|estac|mapa)[^"\']*)', x.text)))[:40])
    for s in re.findall(r'<iframe[^>]+src=["\']([^"\']+)', x.text): print('IFRAME', s)
print('== DINAGUA'); x = g('https://www.ambiente.gub.uy/SIH-JSF/paginas/sdh/consultarDatosTiempoReal.xhtml'); print(txt(x.text)[:800])
