import re, json, requests, html
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin
S = requests.Session(); S.headers['User-Agent'] = 'SideralMeteorologia/3.2 (+https://sideralmeteorologia.com.br)'
def g(u, **kw):
    try: return S.get(u, timeout=30, **kw)
    except Exception as e: print('  ERRO', u, type(e).__name__, str(e)[:100]); return None
print('== DCRS')
base = 'https://redehidrometeorologica.defesacivil.rs.gov.br/'
r = g(base); q = None
for s in re.findall(r'<script[^>]+src=["\']([^"\']+)', r.text):
    t = g(urljoin(r.url, s)).text
    m = re.search(r'`\s*(query\s+Tags_data[^`]*)`', t)
    if m: q = m.group(1); break
print('len query', len(q) if q else None)
for body in ({'query': q}, {'query': q, 'operationName': 'Tags_data'}, {'query': q, 'variables': {}}):
    try:
        x = S.post(base + 'graphql', json=body, timeout=40); print(' ', x.status_code, len(x.content), x.text[:300])
        if x.ok and 'errors' not in x.text[:50]:
            d = x.json()['data']['tags_data']; d = d[0] if isinstance(d, list) else d
            st = d['qualle_meteorologia']; print('estacoes', len(st)); print(json.dumps(st[0], ensure_ascii=False)[:2500]); break
    except Exception as e: print('  ERRO', e)
print('== INA')
now = datetime.now(timezone.utc); a = (now - timedelta(hours=6)).strftime('%Y-%m-%dT%H:%M:%SZ'); b = now.strftime('%Y-%m-%dT%H:%M:%SZ')
x = g('https://alerta.ina.gob.ar/a5/obs/puntual/series?var_id=2&format=json&has_obs=true')
rows = x.json()['rows'] if x is not None and x.ok else []
print('series var2', len(rows)); 
if rows: print(json.dumps(rows[0], ensure_ascii=False)[:1200]); sid = rows[0]['id']
for u in [f'https://alerta.ina.gob.ar/a5/obs/puntual/observaciones?tipo=puntual&series_id={sid}&timestart={a}&timeend={b}&format=json',
          f'https://alerta.ina.gob.ar/a5/obs/puntual/observaciones/last?var_id=2&format=json',
          f'https://alerta.ina.gob.ar/a5/obs/puntual/series/observaciones/last?var_id=2&format=json',
          f'https://alerta.ina.gob.ar/a5/obs/puntual/observaciones?tipo=puntual&var_id=2&timestart={a}&timeend={b}&format=json',
          f'https://alerta.ina.gob.ar/a5/obs/puntual/observaciones?tipo=puntual&var_id=27&timestart={a}&timeend={b}&format=json']:
    y = g(u)
    if y is not None: print(' ', y.status_code, len(y.content), u, '\n    ', y.text[:500])
print('== CGE')
t = g('https://www.cgesp.org/v3/estacoes-meteorologicas.jsp').text
i = t.find('Penha'); print(t[max(0, i-1500):i+2500])
print('== CIIAGRO')
t = g('http://www.ciiagro.org.br/ema/').text
opts = re.findall(r'<option[^>]*value=["\']?([^"\'> ]+)["\']?[^>]*>([^<]+)', t); print('options', len(opts), opts[:5])
i = t.find('<select'); print(t[max(0,i-800):i+300])
for p in ('minutos.php?id=5', 'mapa.php', 'index.php'):
    y = g('http://www.ciiagro.org.br/ema/' + p)
    if y is not None: print('---', p, y.status_code, len(y.content)); print(re.sub(r'\s+', ' ', y.text)[:2500])
