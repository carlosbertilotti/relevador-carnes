"""
Base para tiendas armadas en Pedix (https://pedix.app), la plataforma cordobesa
de catálogos con pedido por WhatsApp que usan muchas carnicerías de Córdoba.

Pedix renderiza del lado del servidor (Angular SSR) y deja TODO el catálogo
embebido en el HTML de la home, en el estado de transferencia de Angular:

    <script id="ng-state" type="application/json">{"app-request-context-state":
        {"catalog": {"establishment": {...}, "categories": [
            {"name": "TERNERA", "active": true, "products": [
                {"name": "VACIO", "price": 23480, "priceDiscount": null, "active": true,
                 "presentations": {"items": [{"name": "Vacio x kg", "price": 25000}, ...]}}
            ]}]}}}

Así que alcanza con UN GET a la home de la tienda (sin API, sin navegador).
Ojo: Cloudflare cachea esa página varias horas, así que el precio puede tener
hasta medio día de atraso; para un relevamiento diario alcanza.

$/kg — cada tienda carga los precios a su manera:
  - "VACIO X KG", "Vacio x kg", "1 kilo"             → precio por kg
  - "2KG DE FALDA", "Molida x 0,500 kg",
    "Lomo entero (1,650 kg aproximado)"                → precio ÷ peso
  - descripción "PRECIO X KG"                           → precio por kg
  - nada de lo anterior                                 → se descarta, salvo que la
    tienda tenga `precio_kg_por_defecto = True` (carnicería que vende todo al corte
    y lista el precio del kilo sin aclararlo; ver cada subclase).
Si el producto tiene "presentaciones", se prefiere la de 1 kg; si no hay, la primera
con peso explícito. Precio efectivo = priceDiscount si es una rebaja, si no price.

Subclases definen: nombre, url_tienda (con / final) y, si hace falta,
precio_kg_por_defecto.
"""
import json
import logging
import re
from datetime import datetime
from html import unescape
from typing import Optional

from .base import ScraperBase, PrecioRelevado, ScraperError
from normalizador import normalizar

log = logging.getLogger(__name__)

_RE_STATE = re.compile(r'<script id="ng-state" type="application/json">(.*?)</script>', re.S)

# Peso explícito: "2KG", "0,500 kg", "1 kilo", "500 gr.", "1,650 kg aproximado"
_PESO = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kgs?|kilos?|kilogramos?|grs?|gramos|g)\b", re.I)
# Precio por kilo sin número: "x kg", "por kg", "/kg", "x kilo"
_POR_KG = re.compile(r"(?:\bx|\bpor|/)\s*(?:kg|kilo)s?\b", re.I)
# En la descripción: "PRECIO X KG" / "PRECIO POR KG" (no "PRECIO X 2KG")
_DESC_KG = re.compile(r"\bprecio\s*(?:x|por)\s*(?:1\s*)?(?:kg|kilo)\b", re.I)

# Categorías que no son carne vacuna al corte
_CAT_EXCLUIR = re.compile(
    r"cerdo|pollo|avicol|achura|bro[sz]a|almac[eé]n|bebida|\bvinos?\b|cerveza|condiment|"
    r"\bespecias?\b|\bmar\b|pescad|fiambre|chacinad|\bpastas?\b|verdur|fruta|snack|l[aá]cteo|"
    r"carb[oó]n|\ble[ñn]a\b|hielo|congelad|elaborad|milanesa|hamburgues|queso|cordero|"
    r"lech[oó]n|regalo|\bcajas?\b",
    re.I,
)
# Productos que el normalizador podría agarrar y no son un corte suelto
_PROD_EXCLUIR = re.compile(
    r"pimienta|condimento|\bespecias?\b|adobo|chimichurri|marinad|bro[sz]a|\bcombo|\bpromo\b|"
    r"bols[oó]n|\bpack\b|\bkit\b|\bcajas?\b|\+|congelad|alb[oó]ndiga",
    re.I,
)
# Alias locales antes de normalizar (sin tocar normalizador.py)
_ALIAS = [(re.compile(r"\btapita\s+de\s+cuadril\b", re.I), "tapa de cuadril")]


def peso_kg(texto: str) -> Optional[float]:
    """Kg que cubre el precio según el texto; 1.0 si dice 'x kg'; None si no dice."""
    m = _PESO.search(texto or "")
    if m:
        val = float(m.group(1).replace(",", "."))
        unidad = m.group(2).lower()
        if not unidad.startswith("k"):
            val /= 1000
        return val if 0.1 <= val <= 15 else None
    if _POR_KG.search(texto or ""):
        return 1.0
    return None


def precio_efectivo(d: dict) -> Optional[float]:
    p, pd = d.get("price"), d.get("priceDiscount")
    if isinstance(pd, (int, float)) and pd > 0 and (not isinstance(p, (int, float)) or pd < p):
        return float(pd)
    if isinstance(p, (int, float)) and p > 0:
        return float(p)
    return None


def leer_catalogo(html: str) -> dict:
    m = _RE_STATE.search(html)
    if not m:
        raise ScraperError("Pedix: la página no trae el catálogo embebido (ng-state)")
    raw = m.group(1)
    try:
        st = json.loads(raw)
    except json.JSONDecodeError:
        # Angular viejo escapaba el JSON con &q; &a; &l; &g; &s;
        raw = (raw.replace("&q;", '"').replace("&s;", "'").replace("&l;", "<")
                  .replace("&g;", ">").replace("&a;", "&"))
        st = json.loads(unescape(raw))
    ctx = st.get("app-request-context-state") or {}
    if ctx.get("catalogUnavailable"):
        raise ScraperError("Pedix: la tienda tiene el catálogo no disponible")
    cat = ctx.get("catalog")
    if not cat or not cat.get("categories"):
        raise ScraperError("Pedix: catálogo vacío en ng-state")
    return cat


class PedixScraper(ScraperBase):
    segmento = "intermedio"
    url_tienda: str = ""                 # ej. "https://pedix.app/carnelandia/" o "https://x.pedix.app/"
    precio_kg_por_defecto: bool = False  # ver docstring del módulo
    rango_kg: tuple[float, float] = (4000, 100000)
    rango_kg_por_defecto: tuple[float, float] = (7000, 60000)   # más estricto si el kg es supuesto
    min_cortes_esperados = 8
    delay_range = (1.0, 2.0)

    def _elegir(self, prod: dict) -> Optional[tuple[float, float, Optional[str], bool]]:
        """Devuelve (precio, kg, presentación usada, kg_supuesto) o None."""
        nombre = prod.get("name") or ""
        pres = [i for i in ((prod.get("presentations") or {}).get("items") or [])
                if precio_efectivo(i)]
        if pres:
            candidatos = []
            for it in pres:
                kg = peso_kg(it.get("name") or "")
                if kg:
                    candidatos.append((precio_efectivo(it), kg, it.get("name"), False))
            if not candidatos:
                return None
            por_kg = [c for c in candidatos if c[1] == 1.0]
            return (por_kg or candidatos)[0]

        precio = precio_efectivo(prod)
        if not precio:
            return None
        kg = peso_kg(nombre)
        if kg:
            return precio, kg, None, False
        if _DESC_KG.search(prod.get("description") or ""):
            return precio, 1.0, None, False
        if self.precio_kg_por_defecto:
            return precio, 1.0, None, True
        return None

    async def relevar(self) -> list[PrecioRelevado]:
        html = await self.get_html(self.url_tienda)
        cat = leer_catalogo(html)

        ahora = datetime.now()
        out: list[PrecioRelevado] = []
        vistos: set[str] = set()
        n_prod = 0
        for c in cat.get("categories", []):
            if not c.get("active", True) or _CAT_EXCLUIR.search(c.get("name") or ""):
                continue
            for prod in c.get("products") or []:
                n_prod += 1
                nombre = re.sub(r"\s+", " ", prod.get("name") or "").strip()
                if not nombre or not prod.get("active", True) or _PROD_EXCLUIR.search(nombre):
                    continue
                para_normalizar = nombre
                for pat, rep in _ALIAS:
                    para_normalizar = pat.sub(rep, para_normalizar)
                corte = normalizar(para_normalizar)
                if not corte:
                    continue
                elegido = self._elegir(prod)
                if not elegido:
                    continue
                precio, kg, presentacion, supuesto = elegido
                precio_kg = precio / kg
                lo, hi = self.rango_kg_por_defecto if supuesto else self.rango_kg
                if not (lo <= precio_kg <= hi):
                    log.debug(f"[{self.nombre}] fuera de rango: {nombre} ${precio_kg:,.0f}/kg")
                    continue
                original = nombre if not presentacion or presentacion.lower() == nombre.lower() \
                    else f"{nombre} · {presentacion}"
                if original in vistos:
                    continue
                vistos.add(original)
                out.append(PrecioRelevado(
                    carniceria=self.nombre,
                    corte_original=original,
                    corte_normalizado=corte,
                    precio_kg=round(precio_kg, 2),
                    fecha=ahora,
                    segmento=self.segmento,
                    url_fuente=f"{self.url_tienda}categoria/{c.get('id', '')}/producto/{prod.get('id', '')}",
                    peso_g=int(round(kg * 1000)) if kg != 1.0 else None,
                ))

        if not out:
            raise ScraperError(f"{self.nombre}: 0 cortes con $/kg en el catálogo Pedix ({n_prod} productos)")
        return out
