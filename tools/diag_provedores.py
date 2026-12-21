"""Diagnóstico temporário: testa endpoints públicos dos provedores de estações."""
import re, json, sys, requests
from urllib.parse import urljoin
S = requests.Session(); S.headers['User-Agent'] = 'SideralMeteorologia/3.2 (+https://sideralmeteorologia.com.br)'
def get(u, **kw):
    try:
        r = S.get(u, timeout=25, **kw); return r
    except Exception as e:
        print(f'  ERRO {u}: {type(e).__name__} {str(e)[:120]}'); return None
def probe(u, n=400, **kw):
    r = get(u, **kw)
    if r is None: return None
    print(f'  {r.status_code} {r.headers.get("content-type","")[:40]} {len(r.content)}B {u}')
    print('    ', r.text[:n].replace('\n', ' '))
    return r
URL_RE = re.compile(r'''["'`]((?:https?:)?//[^"'`\s<>]{6,200}|/[a-zA-Z0-9_\-]*api[^"'`\s<>]{0,160})["'`]''')
def discover(u, grep=('api', 'json', 'graphql', 'estac', 'station', 'dados', 'Tags_data', 'Historic', 'query')):
    r = get(u)
    if r is None: return
    print(f'  landing {r.status_code} {len(r.content)}B {u}')
    srcs = re.findall(r'<script[^>]+src=["\']([^"\']+)', r.text)
    links = set(re.findall(r'href=["\']([^"\']*(?:api|guia|doc|swagger|dados)[^"\']*)', r.text, re.I))
    if links: print('   links:', sorted(links)[:15])
    found = set()
    texts = [r.text]
    for s in srcs[:12]:
        jr = get(urljoin(r.url, s))
        if jr is not None and jr.status_code == 200 and len(jr.content) < 8e6: texts.append(jr.text)
    for t in texts:
        for m in URL_RE.findall(t):
            if any(g.lower() in m.lower() for g in grep) and not m.endswith(('.png', '.svg', '.css', '.woff2')): found.add(m)
        for m in re.finditer(r'(Tags_data|Historic)', t):
            print('   CTX:', t[max(0, m.start()-300):m.start()+500].replace('\n', ' '))
            break
    for f in sorted(found)[:60]: print('   ', f)

which = sys.argv[1:] or ['all']
def want(k): return 'all' in which or k in which
if want('dcrs'):
    print('== DEFESA CIVIL RS'); discover('https://redehidrometeorologica.defesacivil.rs.gov.br/')
    for p in ('guia', 'api', 'docs', 'guia-api', 'sobre'): probe('https://redehidrometeorologica.defesacivil.rs.gov.br/' + p, 300)
if want('ana'):
    print('== ANA')
    probe('https://telemetriaws1.ana.gov.br/ServiceANA.asmx/ListaEstacoesTelemetricas?statusEstacoes=0&origem=0', 600)
    probe('https://telemetriaws1.ana.gov.br/ServiceANA.asmx/DadosHidrometeorologicosGerais?codEstacao=&dataInicio=20/12/2026&dataFim=21/12/2026', 600)
    discover('https://www.snirh.gov.br/hidrotelemetria/')
if want('inumet'):
    print('== INUMET')
    r = probe('https://www.inumet.gub.uy/android/info_recursosV5.json', 300)
    try:
        for x in r.json()['info_recursos']: print('   ', x['nombre'], x['url'])
    except Exception as e: print('   sem json', e)
    probe('https://www.inumet.gub.uy/reportes/estadoActual/datos_inumet_ui_publica.mch', 1500)
    probe('https://www.inumet.gub.uy/reportes/estadoActual/estadoActualDatosHorarios.mch', 800)
if want('daee'):
    print('== DAEE/SP SIBH'); discover('https://cth.daee.sp.gov.br/sibh/')
    for p in ('api/v1/stations', 'api/v2/stations', 'api/v2/measurements/last_hours_events?hours=24', 'api/v1/measurements/now'):
        probe('https://cth.daee.sp.gov.br/sibh/' + p, 300)
if want('cge'):
    print('== CGE/SP'); probe('https://www.cgesp.org/v3/estacoes-meteorologicas.jsp', 200); discover('https://www.cgesp.org/v3/')
if want('ciiagro'):
    print('== CIIAGRO'); discover('http://www.ciiagro.org.br/'); discover('http://www.ciiagro.org.br/ema/')
if want('epagri'):
    print('== EPAGRI'); discover('https://agroconnect.epagri.sc.gov.br/'); discover('https://ciram.epagri.sc.gov.br/mapadedados/')
if want('ina'):
    print('== INA/AR')
    probe('https://alerta.ina.gob.ar/a5/obs/puntual/estaciones?format=json&tabla=alturas_prefe', 400)
    probe('https://alerta.ina.gob.ar/a5/obs/puntual/series?var_id=1&proc_id=1&format=json', 400)
    probe('https://alerta.ina.gob.ar/a5/secciones', 200)
if want('py'):
    print('== DMH/PY'); discover('https://www.meteorologia.gov.py/')
if want('dinagua'):
    print('== DINAGUA/UY'); discover('https://www.ambiente.gub.uy/SIH-JSF/paginas/sdh/consultarDatosTiempoReal.xhtml')
if want('sgb'):
    print('== SGB/CPRM SACE'); discover('https://www.sgb.gov.br/sace/')
if want('sonda'):
    print('== SONDA'); probe('http://sonda.ccst.inpe.br/', 200)
