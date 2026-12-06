"""Jumbo vía VTEX intelligent-search (categoría Carnes > Carne Vacuna completa).

Cencosud (Disco/Jumbo/Vea) vende los cortes "por fracciones de 0,5 kg":
measurementUnit=kg, unitMultiplier=0.5 y commertialOffer.Price = $/kg.
El $/kg es Price (ver vtex_base.precio_kg_vtex); antes se dividía por 0,5 y
aparecían precios dobles (Ojo de Bife Premium $96.998 en vez de $48.499).
"""
from .vtex_intelligent_base import VTEXIntelligentScraper


class JumboIsScraper(VTEXIntelligentScraper):
    nombre = "Jumbo"
    segmento = "intermedio"
    base_url = "https://www.jumbo.com.ar"
    categoria_facets = "category-1/carnes/category-2/carne-vacuna"
