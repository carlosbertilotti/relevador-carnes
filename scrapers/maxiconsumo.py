"""
Maxiconsumo (mayorista) -- DESACTIVAR.

Diagnóstico (dic-2026):
  - El scraper viejo asumía VTEX (/api/catalog_system/... en maxiconsumo.com),
    pero Maxiconsumo nunca fue VTEX: la tienda es Magento
    (https://www.maxiconsumo.com/sucursal_<sucursal>/) y esa ruta da 404.
  - En la tienda online NO venden carne vacuna fresca: lo único de carne son
    productos congelados o envasados (hamburguesas, milanesas, cortes
    congelados), casi todos "Sin stock" y sin precio visible.
  - En el SEPA oficial (dataset mayorista) Maxiconsumo también informa solo
    carne congelada, que el relevador no compara.

No hay un precio de carne fresca por kilo que relevar, así que la propuesta es
sacarlo de run.SCRAPERS (y del --todos). Mientras siga registrado, este scraper
falla al instante, con un mensaje claro y sin pedirle nada al sitio.
"""
from .base import ScraperBase, PrecioRelevado, ScraperError


class MaxiconsumoScraper(ScraperBase):
    nombre = "Maxiconsumo"
    segmento = "mayorista"
    base_url = "https://www.maxiconsumo.com"
    min_cortes_esperados = 0

    async def relevar(self) -> list[PrecioRelevado]:
        raise ScraperError(
            "Maxiconsumo no vende carne vacuna fresca online (tienda Magento, solo "
            "congelados sin stock); fuente desactivada: sacarla de run.SCRAPERS"
        )
