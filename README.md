# Sideral · Nowcasting

Processa dados brutos e abertos do satélite **GOES-19** (NOAA, AWS Open Data) para a página de nowcasting do Sideral:

- **ABI L2 CMIPF** (disco completo a cada 10 min): 11 bandas recortadas para a América do Sul
  (82°O–32°O, 45°S–10°N), reprojetadas para lat/lon regular.
  - `lo`: 0,04° (~4,4 km), todas as bandas, últimas 4 h (animação).
  - `hi`: 0,02° (~2,2 km), bandas C02, C13 e C08, últimos 6 quadros (zoom).
- **Radares e estações** (`nowcast/radar.py`, release `nowcast-radar`): CPTEC direto (cores convertidas em valor pela legenda oficial), REDEMET (API oficial, segredo `REDEMET_API_KEY`), SIMEPAR direto da fonte e IPMet pelo site do Sideral (cores originais, histórico guardado aqui), e estações METAR. Pacotes `rpk_<fonte>_<produto>_<AAAAMMDDHHMM>.bin` por janela de 10 min, índice `radar.json`, estações em `stations.json.gz`.
- **GLM L2 LCFA** (arquivos a cada 20 s): flashes (todos os níveis de qualidade) agrupados em blocos de 10 min, últimas 3 h.

Os arquivos são publicados como assets da release `nowcast-data` (janela móvel, os antigos são apagados),
e o site os lê pelo Worker (`/api/data/nowcast/...`). As cores, os realces e as composições RGB são
aplicados no navegador, a partir dos valores físicos.

## Formatos

- `manifest.json`: domínio, bandas (`vmin`, `vmax`, unidade), lista de quadros e de blocos GLM.
- `sat_<AAAAMMDDHHMM>_<banda>_<lo|hi>.png`: PNG 8 bits em tons de cinza.
  `0` = sem dado; valor = `vmin + (p − 1) / 254 × (vmax − vmin)` (K ou fator de refletância).
  Linha 0 = latitude norte; pixels centrados em `lon0 + (i + 0,5)·step`, `lat1 − (j + 0,5)·step`.
- `glm_<AAAAMMDDHHMM>.bin.gz`: gzip de `GLM1 | u32 tamanho | JSON | alinhamento 4 |
  int16 lat×500 | int16 (lon+57,5)×500 | uint16 Δt×10 s | uint16 energia (fJ) | uint16 área (km²)`.

## Execução

O workflow `nowcast.yml` roda uma execução por vez. Modo padrão `loop`: processa continuamente e
se encerra após `NOWCAST_MAX_SECONDS` (padrão 10200 s = 2 h 50 min); a próxima execução agendada
assume em seguida. Para execuções curtas, crie a variável do repositório `NOWCAST_MODE=once`.

Teste local sem publicar: `python -m nowcast.main --mode once --local saida/`.
Testes: `python -m pytest -q`.

## Modelos WRF e globais (`nowcast/modelos.py`)

Workflow **Modelos WRF e globais** (a cada 15 min e a cada mudança do conversor).
Converte uma vez por rodada, com o mesmo código do backend (`wrf_adapter.py`), o que o
Render convertia a cada visita, e publica na release `modelos-data`:

- `modelos-a.json` / `modelos-b.json`: ponteiro, gravado alternadamente (sempre há um inteiro);
- `idx_<produto>_<versão>.json`: índice caminho público → posição no pacote;
- `mpk_<produto>_<versão>_<n>.bin`: pacotes com quadros WRF `.bin`, metadados, grade,
  hodógrafas e os arquivos globais separados por variável (formato NWX1).

O Worker do site (`src/lib/edge-models.ts`) lê o índice, busca o trecho com `Range` e, para os
globais, monta o mesmo binário SDB2 do backend só com as variáveis pedidas (`?sel=`).
Se algo não estiver na release, a requisição segue para o Render como antes.
Só o que mudou é reprocessado; arquivos substituídos são apagados 45 min depois.
