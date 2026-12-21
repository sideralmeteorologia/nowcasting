import json, re, requests, html, sys
sys.path.insert(0, '.')
from nowcast import radar
from urllib.parse import urljoin
ing = radar.RadarIngest.__new__(radar.RadarIngest); ing._dcrs_q = None
for name in ('dcrs_rows', 'cge_rows', 'inumet_rows'):
    try:
        rows = getattr(ing, name)(); print('==', name, len(rows))
        for r in rows[:3]: print('  ', json.dumps(r, ensure_ascii=False))
    except Exception as e: print('==', name, 'FALHOU', type(e).__name__, str(e)[:300])
d = requests.get(radar.RadarIngest.INUMET_URL, timeout=60).json()
print('INUMET vars', [(v.get('idStr'), v.get('unidad')) for v in d['variables']], 'fechas', d['fechas'][-1])
S = requests.Session()
r = S.get('https://redehidrometeorologica.defesacivil.rs.gov.br/')
for s in re.findall(r'<script[^>]+src=["\']([^"\']+)', r.text):
    t = S.get(urljoin(r.url, s)).text
    for m in re.finditer(r'velocidade_m', t):
        c = t[m.start():m.start()+600]
        if 'km' in c or 'm/s' in c: print('VENTO CTX', c.replace('\n', ' ')[:600]); break
    for u in ('km/h', 'm/s'): print(u, t.count(u))
print('== CGE estacao')
t = S.get('https://www.cgesp.org/v3/estacao.jsp?POSTO=503', timeout=30).text
print(re.sub(r'\s+', ' ', html.unescape(re.sub(r'<script.*?</script>|<style.*?</style>|<[^>]+>', ' ', t, flags=re.S)))[:2500])
for m in re.finditer(r'(lat|lng|lon)[^a-z]', t, re.I): print('CTX', t[max(0, m.start()-100):m.start()+200].replace('\n', ' ')); break
