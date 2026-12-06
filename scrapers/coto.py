"""
Scraper de Coto (https://www.coto.com.ar).

Historia: el scraper viejo pegaba a /api/catalog_system/... (VTEX) en
cotodigital.com.ar. Coto NUNCA usó VTEX: cotodigital.com.ar redirige a
www.coto.com.ar (Angular) y esa ruta devolvía el HTML de la app -> JSONDecodeError.

Lo que sí sirve: el catálogo de Coto Digital sigue sirviendo sus páginas de
navegación Oracle Endeca en JSON, sin claves ni cookies, agregando
`format=json`:
    GET https://www.coto.com.ar/sitios/cdigi/browse/<categoria>/_/N-<id>?format=json&Nrpp=100&No=0
La categoría que usamos es Frescos > Carnicería > Carnes > Bovinos (~50
productos). Si el id N- cambia, se redescubre recorriendo el árbol desde
/sitios/cdigi/browse?format=json por los nombres de las categorías.

Precio: sku.dtoPrice.precioLista (= sku.activePrice) de la lista de la sucursal
200, la que usa la web por defecto. Los cortes de carnicería son "pesables"
(product.unidades.esPesable = 1, unidad KGS): el precio ya es por kilo aunque el
nombre diga "(peso aproximado de la unidad 440 g)". Si un producto no es
pesable, se convierte con el peso del nombre ("x 500 g") o se descarta.
"""
import json
import logging
import re
from datetime import datetime
from typing import Optional
from urllib.parse import quote

from .base import ScraperBase, PrecioRelevado, ScraperError
from normalizador import normalizar

log = logging.getLogger(__name__)

PRECIO_KG_MIN = 3_000
PRECIO_KG_MAX = 150_000

# Camino de categorías hasta los cortes vacunos (para redescubrir el N- si cambia).
CAMINO_CATEGORIAS = ["Frescos", "Carniceria", "Carnes", "Bovinos"]

# Nombres que el normalizador mapearía mal: "Bife con lomo" NO es lomo.
_EXCLUIR = re.compile(r"\bbife\s+con\s+lomo\b", re.IGNORECASE)
_RE_PESO = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kg|kgs|g|gr|grs|grm)\b", re.IGNORECASE)


def _attr(attrs: dict, key: str) -> Optional[str]:
    v = attrs.get(key)
    if isinstance(v, list):
        return v[0] if v else None
    return v


def _buscar_lista(o):
    """Encuentra el bloque de resultados (dict con 'records' y 'totalNumRecs')."""
    if isinstance(o, dict):
        if isinstance(o.get("records"), list) and "totalNumRecs" in o:
            return o
        for v in o.values():
            r = _buscar_lista(v)
            if r is not None:
                return r
    elif isinstance(o, list):
        for v in o:
            r = _buscar_lista(v)
            if r is not None:
                return r
    return None


def _refinamientos_categoria(o):
    """Refinamientos del menú CATEGORIA: lista de (label, navigationState)."""
    out = []
    if isinstance(o, dict):
        if o.get("@type") == "RefinementMenu" and o.get("dimensionName") == "product.category":
            for r in o.get("refinements") or []:
                out.append((r.get("label") or "", r.get("navigationState") or ""))
        for v in o.values():
            out.extend(_refinamientos_categoria(v))
    elif isinstance(o, list):
        for v in o:
            out.extend(_refinamientos_categoria(v))
    return out


class CotoScraper(ScraperBase):
    nombre = "Coto"
    segmento = "commodity"
    base_url = "https://www.coto.com.ar"
    browse_path = "/sitios/cdigi/browse"
    categoria = "/catalogo-frescos-carniceria-carnes-bovinos/_/N-y3azc5"
    por_pagina = 100
    max_paginas = 5
    min_cortes_esperados = 10
    delay_range = (0.6, 1.2)
    max_concurrent_requests = 2

    def _url(self, categoria: str, offset: int = 0) -> str:
        cat = quote(categoria.split("?")[0], safe="/_-")
        return (f"{self.base_url}{self.browse_path}{cat}"
                f"?Nrpp={self.por_pagina}&No={offset}&format=json")

    async def _descubrir_categoria(self) -> Optional[str]:
        """Recorre Frescos > Carniceria > Carnes > Bovinos por nombre."""
        estado = ""
        for nombre_cat in CAMINO_CATEGORIAS:
            url = f"{self.base_url}{self.browse_path}{estado.split('?')[0]}?format=json"
            data = await self.get_json(url)
            refs = _refinamientos_categoria(data)
            elegido = next((ns for lab, ns in refs
                            if lab.strip().lower() == nombre_cat.lower()), None)
            if not elegido:
                log.warning(f"[{self.nombre}] no encontré la categoría '{nombre_cat}' "
                            f"(había: {[lab for lab, _ in refs][:12]})")
                return None
            estado = elegido
        log.info(f"[{self.nombre}] categoría redescubierta: {estado.split('?')[0]}")
        return estado.split("?")[0]

    async def _traer_registros(self, categoria: str) -> list[dict]:
        registros: list[dict] = []
        total = None
        for pagina in range(self.max_paginas):
            data = await self.get_json(self._url(categoria, pagina * self.por_pagina))
            bloque = _buscar_lista(data)
            if not bloque:
                break
            total = bloque.get("totalNumRecs") or 0
            recs = bloque.get("records") or []
            registros.extend(recs)
            if not recs or len(registros) >= total:
                break
        log.debug(f"[{self.nombre}] {len(registros)} registros de {total}")
        return registros

    def _a_precio(self, rec: dict, ahora: datetime) -> Optional[PrecioRelevado]:
        inner = (rec.get("records") or [rec])[0]
        attrs = dict(inner.get("attributes") or {})
        for k, v in (rec.get("attributes") or {}).items():
            attrs.setdefault(k, v)

        nombre = re.sub(r"\s+", " ", (_attr(attrs, "product.displayName")
                                      or _attr(attrs, "sku.displayName") or "")).strip()
        if not nombre or _EXCLUIR.search(nombre):
            return None
        tipo_carne = (_attr(attrs, "product.TIPO DE CARNE") or "").upper()
        if tipo_carne and "VACUN" not in tipo_carne:
            return None
        corte = normalizar(nombre)
        if not corte:
            return None

        precio = None
        try:
            precio = float(json.loads(_attr(attrs, "sku.dtoPrice") or "{}").get("precioLista") or 0)
        except (ValueError, TypeError):
            precio = None
        if not precio:
            try:
                precio = float(_attr(attrs, "sku.activePrice") or 0)
            except ValueError:
                precio = None
        if not precio or precio <= 0:
            return None

        pesable = _attr(attrs, "product.unidades.esPesable") == "1"
        unidad = (_attr(attrs, "product.unidades.descUnidad") or "").upper()
        peso_g = None
        if pesable or unidad.startswith("KG"):
            precio_kg = precio
        else:
            m = _RE_PESO.search(nombre)
            if not m:
                log.debug(f"[{self.nombre}] sin peso, descarto: {nombre}")
                return None
            cant = float(m.group(1).replace(",", "."))
            peso_g = int(round(cant * 1000 if m.group(2).lower().startswith("k") else cant))
            if peso_g < 100:
                return None
            precio_kg = precio * 1000 / peso_g
        precio_kg = round(precio_kg, 2)
        if not (PRECIO_KG_MIN <= precio_kg <= PRECIO_KG_MAX):
            log.debug(f"[{self.nombre}] fuera de rango ${precio_kg:,.0f}/kg: {nombre}")
            return None

        estado = ((rec.get("detailsAction") or {}).get("recordState")
                  or (inner.get("detailsAction") or {}).get("recordState") or "")
        url = f"{self.base_url}/productos{estado.split('?')[0]}" if estado else self.base_url
        return PrecioRelevado(
            carniceria=self.nombre,
            corte_original=nombre,
            corte_normalizado=corte,
            precio_kg=precio_kg,
            fecha=ahora,
            segmento=self.segmento,
            url_fuente=url,
            peso_g=peso_g,
            marca=_attr(attrs, "product.brand") or _attr(attrs, "product.MARCA"),
            disponible=_attr(attrs, "product.sDisp_200") in (None, "1004"),
        )

    async def relevar(self) -> list[PrecioRelevado]:
        try:
            registros = await self._traer_registros(self.categoria)
        except Exception as e:
            log.warning(f"[{self.nombre}] categoría {self.categoria} falló ({e}); redescubro")
            registros = []
        if not registros:
            nueva = await self._descubrir_categoria()
            if not nueva:
                raise ScraperError(f"{self.nombre}: no encontré la categoría Bovinos en el "
                                   f"catálogo Endeca (¿cambió el sitio?)")
            registros = await self._traer_registros(nueva)

        ahora = datetime.now()
        out: list[PrecioRelevado] = []
        vistos: set[str] = set()
        for rec in registros:
            p = self._a_precio(rec, ahora)
            if p and p.corte_original not in vistos:
                vistos.add(p.corte_original)
                out.append(p)
        if not out:
            raise ScraperError(f"{self.nombre}: {len(registros)} productos en Bovinos pero "
                               f"ninguno dio corte vacuno con $/kg")
        log.info(f"[{self.nombre}] {len(out)} cortes de {len(registros)} productos")
        return out
