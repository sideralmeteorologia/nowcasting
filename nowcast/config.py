"""Configuração do processamento de nowcasting (GOES-19 ABI + GLM)."""
from __future__ import annotations

import os

BUCKET_URL = os.environ.get("GOES_BUCKET_URL", "https://noaa-goes19.s3.amazonaws.com")
SATELLITE = "G19"

# Recorte: América do Sul inteira, da Terra do Fogo ao Caribe (lon oeste negativo).
# Linhas de norte para sul. O lado maior fica abaixo de 4096 px, limite de muitos celulares.
LON0, LON1 = -92.0, -28.0
LAT0, LAT1 = -58.0, 15.0
HI_STEP = 0.02  # graus (~2,2 km)
LO_FACTOR = 2   # quadro "lo" = média 2x2 do "hi" (~4,4 km)

# Banda -> (nome, unidade, vmin, vmax). Valores fora viram 1 ou 255; 0 = sem dado.
BANDS = {
    "C01": ("Azul 0,47 µm", "refl", 0.0, 1.2),
    "C02": ("Vermelho 0,64 µm (visível)", "refl", 0.0, 1.2),
    "C03": ("Vegetação 0,86 µm", "refl", 0.0, 1.2),
    "C05": ("Neve/gelo 1,6 µm", "refl", 0.0, 1.2),
    "C07": ("Onda curta IR 3,9 µm", "K", 190.0, 350.0),
    "C08": ("Vapor d'água alto 6,2 µm", "K", 180.0, 280.0),
    "C09": ("Vapor d'água médio 6,9 µm", "K", 180.0, 290.0),
    "C10": ("Vapor d'água baixo 7,3 µm", "K", 180.0, 300.0),
    "C12": ("Ozônio 9,6 µm", "K", 180.0, 300.0),
    "C13": ("Infravermelho limpo 10,3 µm", "K", 170.0, 330.0),
    "C15": ("IR sujo 12,3 µm", "K", 170.0, 330.0),
}
# Bandas que também ganham o quadro de alta resolução (zoom).
HI_BANDS = ("C02", "C13", "C08")

# Fator de redução da resolução nativa até 2 km.
NATIVE_BLOCK = {"C02": 4, "C01": 2, "C03": 2, "C05": 2}

LO_WINDOW_HOURS = float(os.environ.get("NOWCAST_LO_HOURS", "4"))
HI_WINDOW_FRAMES = int(os.environ.get("NOWCAST_HI_FRAMES", "6"))
GLM_WINDOW_HOURS = float(os.environ.get("NOWCAST_GLM_HOURS", "3"))
GLM_BIN_SECONDS = 600
GLM_PUBLISH_SECONDS = int(os.environ.get("NOWCAST_GLM_PUBLISH_SECONDS", "90"))
POLL_SECONDS = int(os.environ.get("NOWCAST_POLL_SECONDS", "30"))
# Espera máxima por bandas que faltam antes de publicar o quadro incompleto.
ABI_COMPLETE_WAIT_SECONDS = 900
BACKFILL_FRAMES = int(os.environ.get("NOWCAST_BACKFILL_FRAMES", "3"))

RELEASE_TAG = os.environ.get("NOWCAST_RELEASE_TAG", "nowcast-data")
