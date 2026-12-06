"""ChangoMás (masonline.com.ar) vía VTEX intelligent-search.

Recorre la categoría Carnicería y Pescadería > Carnicería > Carnes. Los cortes
vienen en bandeja con measurementUnit=kg y unitMultiplier = peso de la bandeja
("Bife De Chorizo 900 G": mult 0.9, Price $33.899 = $/kg; la bandeja cuesta
$30.509). El $/kg es Price, sin dividir (ver vtex_base.precio_kg_vtex).
"""
from .vtex_intelligent_base import VTEXIntelligentScraper


class ChangoMasIsScraper(VTEXIntelligentScraper):
    nombre = "ChangoMás"
    segmento = "commodity"
    base_url = "https://www.masonline.com.ar"
    categoria_facets = "category-1/carniceria-y-pescaderia/category-2/carniceria/category-3/carnes"
