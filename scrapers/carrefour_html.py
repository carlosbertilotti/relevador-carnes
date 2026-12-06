"""Carrefour vía HTML de la categoría (respaldo; preferir carrefour.CarrefourScraper,
intelligent-search, que trae la góndola completa y no solo la primera página)."""
from .vtex_html_base import VTEXHtmlScraper


class CarrefourHtmlScraper(VTEXHtmlScraper):
    nombre = "Carrefour"
    segmento = "commodity"
    base_url = "https://www.carrefour.com.ar"
    category_path = "/carnes-y-pescados/carne-vacuna"
