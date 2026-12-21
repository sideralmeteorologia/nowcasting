"""Gera a tabela de postos do CGE/SP (nome, código) com coordenadas via Nominatim (uma vez, 1 req/s)."""
import re, json, time, html, requests
S = requests.Session(); S.headers['User-Agent'] = 'SideralMeteorologia/3.2 (contato via github.com/sideralmeteorologia)'
t = S.get('https://www.cgesp.org/v3/estacoes-meteorologicas.jsp', timeout=30).text
postos = [(c, html.unescape(n).strip()) for c, n in re.findall(r'estacao\.jsp\?POSTO=(\d+)"[^>]*>([^<]+)</a>', t)]
print(len(postos))
special = {'Riacho Grande': 'Riacho Grande, São Bernardo do Campo, SP', 'Mauá - Paço Municipal': 'Paço Municipal, Mauá, SP',
           'Santana do Parnaíba': 'Santana de Parnaíba, SP', 'Sé - CGE': 'Sé, São Paulo, SP', 'Barragem Parelheiros': 'Parelheiros, São Paulo, SP',
           'M Boi Mirim': "M'Boi Mirim, São Paulo, SP", 'Vila Maria / Guilherme': 'Vila Maria, São Paulo, SP', 'Santana/Tucuruvi': 'Santana, São Paulo, SP',
           'Capela do Socorro - Subprefeitura': 'Subprefeitura Capela do Socorro, São Paulo, SP', 'Móoca': 'Mooca, São Paulo, SP'}
out = []
for c, n in postos:
    q = special.get(n, f'{n}, São Paulo, SP')
    r = S.get('https://nominatim.openstreetmap.org/search', params={'q': q, 'format': 'json', 'limit': 1, 'countrycodes': 'br'}, timeout=30).json()
    la, lo = (round(float(r[0]['lat']), 4), round(float(r[0]['lon']), 4)) if r else (None, None)
    out.append([c, n, la, lo]); print(c, n, la, lo, (r[0]['display_name'][:80] if r else '-'))
    time.sleep(1.2)
print('JSON', json.dumps(out, ensure_ascii=False))
