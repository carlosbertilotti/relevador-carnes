"""Día vía HTML de la categoría (respaldo; preferir dia.DiaScraper, intelligent-search).

La categoría vieja /frescos/carniceria/carnes-de-vaca da 404 desde 2026;
la actual es /carniceria/carne-vacuna.
"""
from .vtex_html_base import VTEXHtmlScraper


class DiaHtmlScraper(VTEXHtmlScraper):
    nombre = "Día"
    segmento = "commodity"
    base_url = "https://diaonline.supermercadosdia.com.ar"
    category_path = "/carniceria/carne-vacuna"
