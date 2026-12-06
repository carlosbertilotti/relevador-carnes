"""
Supermercados Josimar (https://www.josimar.com.ar) — cadena de supermercados
de CABA. NO es WooCommerce: es VTEX IO (cuenta "arjosimarprod"). Por eso la
WC Store API "no devolvía JSON": josimar.com.ar redirige a la home de VTEX.

Usamos la búsqueda inteligente de VTEX filtrada por la categoría
Carnicería > Vacuno (sin cookies, sin login):

    GET /api/io/_v/api/intelligent-search/product_search/
        category-1/carniceria/category-2/vacuno?count=50&page=N&locale=es-AR

Precio por kilo: los cortes se venden en bandeja ("Lomo de Novillito Bandeja
500 gr.") con measurementUnit="kg" y unitMultiplier=0.5. En Josimar
commertialOffer.Price YA ES el $/kg: la web muestra "$ 34.990,00 x kg" y la
bandeja a $ 17.495 (= Price × unitMultiplier). Ojo: es al revés que en otras
tiendas VTEX, por eso no se usa VTEXIntelligentScraper (que divide por el
multiplicador).
"""
import logging
import re
from datetime import datetime
from typing import Optional

from .base import ScraperBase, PrecioRelevado, ScraperError
from normalizador import normalizar

log = logging.getLogger(__name__)

URL = ("https://www.josimar.com.ar/api/io/_v/api/intelligent-search/product_search/"
       "category-1/carniceria/category-2/vacuno?count={count}&page={page}&locale=es-AR")

_PESO = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kgs?|grs?|gramos|g)\b\.?", re.I)

PRECIO_KG_MIN = 3_000
PRECIO_KG_MAX = 150_000


def _peso_kg(nombre: str) -> Optional[float]:
    m = _PESO.search(nombre)
    if not m:
        return None
    val = float(m.group(1).replace(",", "."))
    if not m.group(2).lower().startswith("kg"):
        val /= 1000
    return val if 0.1 <= val <= 15 else None


class JosimarScraper(ScraperBase):
    nombre = "Josimar"
    segmento = "commodity"   # supermercado (antes figuraba como "premium")
    base_url = "https://www.josimar.com.ar"
    min_cortes_esperados = 10
    count = 50
    max_pages = 5

    def _precio_kg(self, item: dict, nombre: str) -> Optional[float]:
        sellers = item.get("sellers") or []
        if not sellers:
            return None
        precio = (sellers[0].get("commertialOffer") or {}).get("Price")
        if not precio or precio <= 0:
            return None
        unidad = (item.get("measurementUnit") or "").lower()
        if unidad in ("kg", "kgr"):
            return float(precio)                       # ya es $/kg (ver docstring)
        if unidad in ("g", "gr"):
            return None                                # no visto en Josimar: no adivinar
        # Vendido por unidad: solo si el nombre dice el peso
        peso = _peso_kg(nombre)
        return float(precio) / peso if peso else None

    async def relevar(self) -> list[PrecioRelevado]:
        productos: list[dict] = []
        for page in range(1, self.max_pages + 1):
            data = await self.get_json(URL.format(count=self.count, page=page))
            lote = data.get("products", []) if isinstance(data, dict) else []
            productos.extend(lote)
            total = data.get("recordsFiltered", 0) if isinstance(data, dict) else 0
            if not lote or len(productos) >= total:
                break

        ahora = datetime.now()
        vistos: set[str] = set()
        out: list[PrecioRelevado] = []
        for prod in productos:
            nombre = (prod.get("productName") or "").strip()
            if not nombre or nombre in vistos:
                continue
            vistos.add(nombre)
            # "Bife con Lomo" es un bife con hueso (tipo T-bone), no lomo; el
            # normalizador hoy lo manda a "lomo" y ensuciaría la mediana.
            if re.search(r"\bbife\s+con\s+lomo\b", nombre, re.I):
                continue
            corte = normalizar(nombre)
            if not corte:
                continue
            items = prod.get("items") or []
            if not items:
                continue
            item = items[0]
            precio_kg = self._precio_kg(item, nombre)
            if not precio_kg or not (PRECIO_KG_MIN <= precio_kg <= PRECIO_KG_MAX):
                continue
            offer = ((item.get("sellers") or [{}])[0].get("commertialOffer") or {})
            mult = item.get("unitMultiplier")
            peso_g = (int(round(mult * 1000))
                      if (item.get("measurementUnit") or "").lower() == "kg" and mult
                      else None)
            out.append(PrecioRelevado(
                carniceria=self.nombre,
                corte_original=nombre,
                corte_normalizado=corte,
                precio_kg=round(precio_kg, 2),
                fecha=ahora,
                segmento=self.segmento,
                url_fuente=f"{self.base_url}{prod.get('link', '')}",
                peso_g=peso_g,
                marca=prod.get("brand"),
                disponible=(offer.get("AvailableQuantity") or 0) > 0,
            ))

        if not out:
            raise ScraperError(
                f"Josimar: la búsqueda de VTEX (Carnicería > Vacuno) no devolvió "
                f"cortes reconocibles ({len(productos)} productos vistos)")
        return out
