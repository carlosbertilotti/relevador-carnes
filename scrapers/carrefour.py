"""
Scraper de Carrefour Argentina (https://www.carrefour.com.ar)
Plataforma: VTEX IO.

La API vieja (catalog_system, fq=C:322) devuelve 0 productos desde el 11/08/2026
sin la cookie de segmentación. Ahora se usa intelligent-search por categoría
"Carnes y pescados > Carne vacuna" (sin cookies, ~80 productos con stock).

Precio: los cortes "x kg" vienen con measurementUnit=kg y unitMultiplier = peso
mínimo a pedir (0,6 / 1 / 1,5 kg); commertialOffer.Price ya es el $/kg.
"""
from .vtex_intelligent_base import VTEXIntelligentScraper


class CarrefourScraper(VTEXIntelligentScraper):
    nombre = "Carrefour"
    segmento = "commodity"
    base_url = "https://www.carrefour.com.ar"
    categoria_facets = "category-1/carnes-y-pescados/category-2/carne-vacuna"
