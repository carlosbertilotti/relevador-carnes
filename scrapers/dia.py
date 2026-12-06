"""
Scraper de Día Argentina (https://diaonline.supermercadosdia.com.ar)
Plataforma: VTEX IO.

La API vieja (catalog_system, fq=C:141) devuelve 0 productos desde el 11/08/2026
sin la cookie de segmentación, y la categoría vieja /frescos/carniceria/... da 404.
Ahora se usa intelligent-search por categoría "Carnicería > Carne Vacuna"
(sin cookies, ~45 productos).

Precio: measurementUnit=kg, commertialOffer.Price = $/kg (el envasado al vacío
"x 1 Kg." trae unitMultiplier 1,2: se cobra Price × 1,2 por pieza, pero el
$/kg sigue siendo Price).
"""
from .vtex_intelligent_base import VTEXIntelligentScraper


class DiaScraper(VTEXIntelligentScraper):
    nombre = "Día"
    segmento = "commodity"  # Día apunta al segmento de mayor sensibilidad al precio
    base_url = "https://diaonline.supermercadosdia.com.ar"
    categoria_facets = "category-1/carniceria/category-2/carne-vacuna"
