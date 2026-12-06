"""
Base para sitios VTEX usando el endpoint moderno *intelligent-search*.

La API vieja (/api/catalog_system/pub/products/search?fq=C:...) dejó de
devolver productos sin la cookie de segmentación. La API nueva de búsqueda
inteligente SÍ funciona sin cookies, de dos formas:

  1) Por categoría (lo preferido: trae TODA la góndola de carne vacuna):
     GET https://<host>/api/io/_v/api/intelligent-search/product_search/
         category-1/carnes/category-2/carne-vacuna
         ?count=50&page=<n>&locale=es-AR&hideUnavailableItems=true

  2) Por texto (respaldo, o si la tienda no define `categoria_facets`):
     .../product_search/?query=<termino>&count=50&page=<n>&locale=es-AR

Devuelve products[] con la misma estructura de SKU que la API vieja
(items[].sellers[].commertialOffer.Price, measurementUnit, unitMultiplier).

$/kg: ver vtex_base.precio_kg_vtex — Price YA es el precio por kg cuando
measurementUnit = "kg" (no se divide por unitMultiplier). Se descartan los
productos sin stock (traen precios viejos) y los de categorías que no son
carne vacuna fresca (rotisería, menudencias, fiambres, etc.).
"""
import asyncio
import logging
import math
from datetime import datetime
from typing import Optional
from urllib.parse import quote

from .base import ScraperBase, PrecioRelevado, ScraperError
from .vtex_base import precio_kg_vtex, categoria_es_carne
from normalizador import normalizar

log = logging.getLogger(__name__)


# Términos de búsqueda que cubren los cortes que trackeamos (modo texto).
# Cuantos más, más cobertura (el normalizador y el filtro de categoría filtran el ruido).
QUERIES_CARNE = [
    "carne vacuna", "asado", "lomo", "vacio", "matambre", "cuadril",
    "nalga", "peceto", "bife", "picada", "osobuco", "paleta", "roast beef",
    "entraña", "falda", "tapa", "bola de lomo", "aguja", "tortuguita",
]


class VTEXIntelligentScraper(ScraperBase):
    """
    Subclases definen: nombre, base_url, segmento.
    Opcional:
        categoria_facets: str   ruta de facetas de la categoría de carne vacuna,
                                ej "category-1/carnes/category-2/carne-vacuna".
                                Si está, se recorre la categoría completa; si no
                                (o si devuelve 0), se usan las búsquedas por texto.
        locale (default es-AR), count (default 50).
    """
    locale: str = "es-AR"
    count: int = 50
    categoria_facets: str = ""
    max_paginas_categoria: int = 15
    max_paginas_query: int = 2
    max_queries_concurrent: int = 3
    min_cortes_esperados = 4

    # ─── URLs ───
    def _url(self, query: str, page: int = 1) -> str:
        return (
            f"{self.base_url}/api/io/_v/api/intelligent-search/product_search/"
            f"?query={quote(query)}&count={self.count}&page={page}"
            f"&locale={self.locale}&hideUnavailableItems=true"
        )

    def _url_categoria(self, page: int = 1) -> str:
        return (
            f"{self.base_url}/api/io/_v/api/intelligent-search/product_search/"
            f"{self.categoria_facets.strip('/')}"
            f"?count={self.count}&page={page}&locale={self.locale}"
            f"&hideUnavailableItems=true"
        )

    # Compatibilidad: algunas subclases/otros módulos llaman a este método.
    def _extraer_precio_kg(self, item: dict, nombre: str) -> Optional[float]:
        r = precio_kg_vtex(item, nombre)
        return r[0] if r else None

    # ─── Descarga ───
    async def _paginas(self, url_de_pagina, max_paginas: int) -> list[dict]:
        """Pide la página 1 y, según recordsFiltered, las siguientes (en serie)."""
        data = await self.get_json(url_de_pagina(1))
        if not isinstance(data, dict):
            return []
        productos = list(data.get("products") or [])
        total = data.get("recordsFiltered") or len(productos)
        paginas = min(max_paginas, math.ceil(total / self.count)) if total else 1
        for page in range(2, paginas + 1):
            try:
                d = await self.get_json(url_de_pagina(page))
            except Exception as e:
                log.debug(f"[{self.nombre}] página {page} falló: {e}")
                break
            nuevos = (d or {}).get("products") or []
            if not nuevos:
                break
            productos.extend(nuevos)
        return productos

    async def _buscar(self, query: str) -> list[dict]:
        try:
            return await self._paginas(lambda p: self._url(query, p), self.max_paginas_query)
        except Exception as e:
            log.debug(f"[{self.nombre}] query '{query}' falló: {e}")
            return []

    async def _por_categoria(self) -> list[dict]:
        try:
            return await self._paginas(self._url_categoria, self.max_paginas_categoria)
        except Exception as e:
            log.warning(f"[{self.nombre}] categoría '{self.categoria_facets}' falló: {e}")
            return []

    async def _por_queries(self) -> list[dict]:
        sem = asyncio.Semaphore(self.max_queries_concurrent)

        async def _run(q):
            async with sem:
                return await self._buscar(q)

        listas = await asyncio.gather(*[_run(q) for q in QUERIES_CARNE],
                                      return_exceptions=True)
        out: list[dict] = []
        for lista in listas:
            if isinstance(lista, Exception) or not lista:
                continue
            out.extend(lista)
        return out

    # ─── Relevamiento ───
    async def relevar(self) -> list[PrecioRelevado]:
        productos: list[dict] = []
        modo = "texto"
        if self.categoria_facets:
            productos = await self._por_categoria()
            modo = "categoría"
            if not productos:
                log.warning(f"[{self.nombre}] la categoría no devolvió productos; "
                            f"pruebo con búsquedas por texto")
        if not productos:
            productos = await self._por_queries()
            modo = "texto"

        ahora = datetime.now()
        ids_vistos: set[str] = set()
        nombres_vistos: set[str] = set()
        out: list[PrecioRelevado] = []
        n_unicos = 0

        for prod in productos:
            pid = str(prod.get("productId") or prod.get("cacheId") or prod.get("productName"))
            if pid in ids_vistos:
                continue
            ids_vistos.add(pid)
            n_unicos += 1

            nombre = (prod.get("productName") or "").strip()
            if not nombre or nombre in nombres_vistos:
                continue
            if not categoria_es_carne(prod.get("categories")):
                continue
            corte = normalizar(nombre)
            if not corte:
                continue

            res = None
            for item in prod.get("items") or []:
                res = precio_kg_vtex(item, nombre)
                if res:
                    break
            if res is None:
                continue
            precio_kg, peso_g = res
            nombres_vistos.add(nombre)

            out.append(PrecioRelevado(
                carniceria=self.nombre,
                corte_original=nombre,
                corte_normalizado=corte,
                precio_kg=precio_kg,
                fecha=ahora,
                segmento=self.segmento,
                url_fuente=f"{self.base_url}{prod.get('link', '')}",
                peso_g=peso_g,
                marca=prod.get("brand"),
                disponible=True,
            ))

        if not out:
            raise ScraperError(
                f"{self.nombre}: intelligent-search no devolvió cortes "
                f"reconocibles con stock ({n_unicos} productos vistos, modo {modo})."
            )
        log.info(f"[{self.nombre}] {len(out)} cortes vía intelligent-search ({modo})")
        return out
