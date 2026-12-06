"""
Base async para sitios construidos sobre VTEX + helpers de precio compartidos.

VTEX expone una API pública de búsqueda de catálogo (la "vieja"):
    GET https://<dominio>/api/catalog_system/pub/products/search
        ?fq=C:<categoria_id>
        &_from=<inicio>&_to=<fin>

Desde ago-2026 varias cadenas (Carrefour, Día, Cencosud) devuelven 0 productos
por esa API sin la cookie de segmentación; para ellas se usa
vtex_intelligent_base.VTEXIntelligentScraper. Los helpers de abajo (precio por
kilo, disponibilidad, categoría) los usan las tres bases VTEX.

─── Cómo leer el precio en VTEX (verificado dic-2026 en Jumbo, Disco, Vea,
    Carrefour, Día, ChangoMás y Cordiez) ───────────────────────────────────
  item.measurementUnit = "kg"  y  item.unitMultiplier = 0.5 (por ejemplo)
  commertialOffer.Price = 48.499

  → Price es el precio POR measurementUnit (por kg). La unidad que se agrega al
    carrito pesa unitMultiplier kg y cuesta Price × unitMultiplier (24.249,5):
    es lo que muestran las cuotas (Installments) y la web ("$48.499 x kg").
  → El $/kg es Price, SIN dividir por el multiplicador. Dividir (lo que se hacía
    antes) duplicaba el precio con multiplicador 0,5 ("Ojo de Bife Premium"
    $96.998/kg en Disco) y lo achicaba con multiplicadores > 1 ("Lomo Especial
    Novara" de Cordiez, mult 2,5: $12.800 en vez de $31.999).
  → measurementUnit = "un": el precio es por unidad/bandeja; solo se puede pasar
    a $/kg si el nombre trae el peso ("x 500 g", "1,2 Kg"). Si no, se descarta.
  → Productos sin stock (AvailableQuantity = 0) traen precios viejos o basura
    ($8,45, $219,99 el kg): se descartan.
"""
import asyncio
import logging
import re
import unicodedata
from datetime import datetime
from typing import Optional

from .base import ScraperBase, PrecioRelevado, ScraperError
from normalizador import normalizar

log = logging.getLogger(__name__)


# ─── Helpers compartidos por las bases VTEX ──────────────────────────────────

# Rango de $/kg aceptado en la base (descarta basura evidente; el saneo fino
# por corte lo hace run.sanear_precios).
PRECIO_KG_MIN = 3_000
PRECIO_KG_MAX = 150_000

_PESO_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(kgs?|kilos?|grs?|gramos|g)(?![a-z])", re.I)
_POR_KG_RE = re.compile(r"(?:\bx|\bpor|/)\s*kg\b|\bkg\.?$", re.I)


_PESO_MEDIO_RE = re.compile(r"(?<![\d/])(1/2|½|medio)\s*(?:kg|kilo)", re.I)
_PESO_MILES_RE = re.compile(r"(?<![\d.,])(\d{1,2}\.\d{3})\s*(g|gr|grs|gramos)\b", re.I)


def peso_kg_en_nombre(nombre: str) -> Optional[float]:
    """Peso del envase según el nombre ("900 G" → 0.9, "1,2 Kg" → 1.2, "1/2 Kg" → 0.5, "1.000 Gr" → 1.0). None si no hay."""
    nombre = nombre or ""
    if _PESO_MEDIO_RE.search(nombre):          # «x 1/2 Kg» se leía como 2 kg
        return 0.5
    m = _PESO_MILES_RE.search(nombre)          # «1.000 Gr» se leía como 1 g
    if m:
        kg = float(m.group(1).replace(".", "")) / 1000
        return kg if 0.05 <= kg <= 30 else None
    m = _PESO_RE.search(nombre)
    if not m:
        return None
    try:
        valor = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    if valor <= 0:
        return None
    unidad = m.group(2).lower()
    kg = valor if unidad.startswith("k") else valor / 1000
    return kg if 0.05 <= kg <= 30 else None


def oferta_vtex(item: dict) -> Optional[dict]:
    """commertialOffer del primer seller con precio > 0 y stock. None si no hay."""
    for seller in item.get("sellers") or []:
        offer = seller.get("commertialOffer") or {}
        precio = offer.get("Price") or 0
        disponible = (offer.get("AvailableQuantity") or 0) > 0 or offer.get("IsAvailable") is True
        if precio > 0 and disponible:
            return offer
    return None


def precio_kg_vtex(item: dict, nombre: str) -> Optional[tuple[float, Optional[int]]]:
    """
    Devuelve (precio_kg, peso_g) para un SKU VTEX, o None si no se puede saber
    el $/kg (sin stock, vendido por unidad sin peso en el nombre, fuera de rango).
    peso_g es el peso del envase según el nombre, si lo dice.
    """
    offer = oferta_vtex(item)
    if offer is None:
        return None
    precio = float(offer["Price"])
    mult = float(item.get("unitMultiplier") or 1)
    unidad = (item.get("measurementUnit") or "").strip().lower()
    peso_kg = peso_kg_en_nombre(nombre)
    peso_g = round(peso_kg * 1000) if peso_kg else None

    if unidad in ("kg", "kgr", "kgs", "kilo", "kilogramo"):
        precio_kg = precio                       # Price ya es $/kg
    elif unidad in ("g", "gr", "grs", "gramo", "gramos"):
        precio_kg = precio * 1000                # Price es $/g
    else:
        # "un" (o vacío): Price es por unidad; el carrito cobra Price × mult.
        if peso_kg:
            precio_kg = precio * mult / peso_kg
        elif _POR_KG_RE.search(nombre or ""):
            precio_kg = precio                   # "Asado x kg" vendido por kilo
        else:
            log.debug(f"sin peso para pasar a $/kg: {nombre!r} (unit={unidad}, ${precio})")
            return None

    if not (PRECIO_KG_MIN <= precio_kg <= PRECIO_KG_MAX):
        log.debug(f"$/kg fuera de rango ({precio_kg:,.0f}): {nombre!r}")
        return None
    return round(precio_kg, 2), peso_g


def _sin_acentos(s: str) -> str:
    s = unicodedata.normalize("NFKD", (s or "").lower())
    return "".join(c for c in s if not unicodedata.combining(c))


# Partes de la ruta de categoría que NO son carne vacuna fresca, aunque cuelguen
# de "Carnes" (Cencosud: "/Carnes/Menudencias/", "/Rotiseria/Platos Principales/Carnes/").
_CATEGORIA_EXCLUIR = (
    "rotiser", "listos para cocinar", "menudencia", "cordero", "lechon", "chivito",
    "conejo", "pollo", "pavo", "cerdo", "fiambre", "embutido", "congelad",
    "comidas", "platos", "elaborad", "mascota",
)


def categoria_es_carne(categorias) -> bool:
    """
    True si la categoría más profunda del producto es de carne (vacuna) fresca.
    Si el producto no trae categorías, no se filtra (devuelve True).
    """
    if isinstance(categorias, str):
        categorias = [categorias]
    if not categorias:
        return True
    ruta = _sin_acentos(categorias[0])
    if "carne" not in ruta and "carnic" not in ruta:
        return False
    return not any(x in ruta for x in _CATEGORIA_EXCLUIR)


# ─── Scraper por la API vieja (catalog_system) ───────────────────────────────

class VTEXScraper(ScraperBase):
    """
    Scraper genérico para sitios VTEX (API vieja catalog_system).

    Subclases DEBEN definir:
        nombre, base_url, categoria_carne_id, segmento

    Para descubrir el categoria_carne_id:
        python discover_vtex.py https://www.<sitio>.com.ar
    """
    categoria_carne_id: str = ""
    page_size: int = 50
    max_pages: int = 30
    sales_channel: Optional[int] = 1   # default: la mayoría de supers AR requieren sc=1
    paginar_en_paralelo: bool = True

    def _url_busqueda(self, desde: int, hasta: int) -> str:
        url = (
            f"{self.base_url}/api/catalog_system/pub/products/search"
            f"?fq=C:{self.categoria_carne_id}"
            f"&_from={desde}&_to={hasta}"
        )
        if self.sales_channel:
            url += f"&sc={self.sales_channel}"
        return url

    def _extraer_precio_kg(self, item: dict, nombre: str) -> Optional[float]:
        r = precio_kg_vtex(item, nombre)
        return r[0] if r else None

    def _disponible(self, item: dict) -> bool:
        return oferta_vtex(item) is not None

    async def _fetch_page(self, page: int) -> list[dict]:
        desde = page * self.page_size
        hasta = desde + self.page_size - 1
        try:
            return await self.get_json(self._url_busqueda(desde, hasta))
        except Exception as e:
            if page == 0:
                raise
            log.debug(f"[{self.nombre}] fin de paginación en página {page}: {e}")
            return []

    async def relevar(self) -> list[PrecioRelevado]:
        if not self.categoria_carne_id:
            raise ScraperError(
                f"{self.nombre}: categoria_carne_id no definida. "
                f"Ejecutá: python discover_vtex.py {self.base_url}"
            )

        ahora = datetime.now()
        items_total: list[dict] = []

        if self.paginar_en_paralelo:
            # Pedimos primero la página 0 para confirmar que la API responde
            primer = await self._fetch_page(0)
            if not primer:
                raise ScraperError(
                    f"{self.nombre}: la API VTEX respondió 200 pero con 0 productos. "
                    f"Probables causas: (a) sales_channel incorrecto (probá sc=2 o sc=3), "
                    f"(b) categoria_carne_id es padre con subcategorías "
                    f"(buscar IDs hijos), (c) la categoría requiere geolocalización. "
                    f"Alternativa: VTEXIntelligentScraper (vtex_intelligent_base.py)."
                )
            items_total.extend(primer)

            # Si la primera página llenó el page_size, traemos el resto en paralelo
            if len(primer) >= self.page_size:
                tareas = [self._fetch_page(p) for p in range(1, self.max_pages)]
                paginas = await asyncio.gather(*tareas, return_exceptions=True)
                for p in paginas:
                    if isinstance(p, Exception) or not p:
                        continue
                    items_total.extend(p)
                    if len(p) < self.page_size:
                        break
        else:
            for page in range(self.max_pages):
                items = await self._fetch_page(page)
                if not items:
                    break
                items_total.extend(items)
                if len(items) < self.page_size:
                    break

        resultados: list[PrecioRelevado] = []
        vistos: set[str] = set()

        for prod in items_total:
            nombre = prod.get("productName", "")
            if not nombre or nombre in vistos:
                continue
            if not categoria_es_carne(prod.get("categories")):
                continue
            corte = normalizar(nombre)
            if not corte:
                continue

            # Primer SKU con stock y $/kg calculable
            res = None
            for sku in prod.get("items", []) or []:
                res = precio_kg_vtex(sku, nombre)
                if res:
                    break
            if res is None:
                continue
            vistos.add(nombre)
            precio_kg, peso_g = res

            resultados.append(PrecioRelevado(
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

        return resultados
