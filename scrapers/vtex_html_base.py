"""
Base alternativa para sitios VTEX IO leyendo el HTML de la página de categoría.

RESPALDO: la vía preferida es vtex_intelligent_base (JSON liviano, góndola
completa). Esta base lee solo la primera página de la categoría (~16-20
productos, ~0,3-3,5 MB de HTML), así que trae menos cortes.

VTEX IO renderiza en el servidor el estado de Apollo dentro de
    <template data-type="json" data-varname="__STATE__"><script>{...}</script></template>
Es un caché "normalizado": cada Product, SKU, Seller y commertialOffer es una
clave aparte y se enlazan con {"type": "id", "id": "<clave>"}. Se resuelven las
referencias y se calcula el $/kg con vtex_base.precio_kg_vtex (Price ya es $/kg
cuando measurementUnit = "kg"; sin stock → se descarta).

Si no hay __STATE__, se intenta con JSON-LD (schema.org Product), pero solo para
productos que dicen "x kg" en el nombre o traen el peso (el JSON-LD no informa
la unidad de medida).
"""
import json
import logging
import re
from datetime import datetime
from typing import Optional

from .base import ScraperBase, PrecioRelevado, ScraperError
from .vtex_base import (precio_kg_vtex, categoria_es_carne, peso_kg_en_nombre,
                        PRECIO_KG_MIN, PRECIO_KG_MAX, _POR_KG_RE)
from normalizador import normalizar

log = logging.getLogger(__name__)

_STATE_RE = re.compile(
    r'<template[^>]*data-varname="__STATE__"[^>]*>\s*<script>(.*?)</script>\s*</template>',
    re.S)
_PRODUCT_KEY_RE = re.compile(r"^Product:[^.]+$")


def _resolver(state: dict, valor, profundidad: int = 0):
    """Reemplaza recursivamente las referencias {"type": "id", "id": k} por state[k]."""
    if profundidad > 8:
        return valor
    if isinstance(valor, dict):
        if valor.get("type") == "id" and "id" in valor:
            clave = valor["id"]
            destino = state.get(clave)
            if destino is None:                 # a veces la clave guardada no lleva el "$"
                destino = state.get(clave.lstrip("$"), {})
            return _resolver(state, destino, profundidad + 1)
        return {k: _resolver(state, v, profundidad + 1) for k, v in valor.items()}
    if isinstance(valor, list):
        return [_resolver(state, v, profundidad + 1) for v in valor]
    return valor


def productos_desde_state(html: str) -> list[dict]:
    """Productos (con items/sellers/commertialOffer resueltos) del __STATE__ de VTEX IO."""
    m = _STATE_RE.search(html)
    if not m:
        return []
    try:
        state = json.loads(m.group(1))
    except json.JSONDecodeError:
        return []
    productos = []
    for clave, prod in state.items():
        if not _PRODUCT_KEY_RE.match(clave) or not isinstance(prod, dict):
            continue
        if not prod.get("productName"):
            continue
        # La clave de items varía: 'items', 'items({"filter":"ALL_AVAILABLE"})', etc.
        items_ref = next((v for k, v in prod.items() if k.startswith("items")), [])
        items = _resolver(state, items_ref) or []
        cats = _resolver(state, prod.get("categories"))
        if isinstance(cats, dict):           # {"type":"json","json":[...]}
            cats = cats.get("json") or []
        productos.append({
            "productId": prod.get("productId"),
            "productName": prod.get("productName"),
            "link": prod.get("link", ""),
            "brand": prod.get("brand"),
            "categories": cats if isinstance(cats, list) else [],
            "items": items if isinstance(items, list) else [],
        })
    return productos


class VTEXHtmlScraper(ScraperBase):
    """
    Subclases definen:
        nombre, base_url, segmento
        category_path: str   # ej "/carnes-y-pescados/carne-vacuna"
    """
    category_path: str = ""
    min_cortes_esperados = 5

    def _desde_state(self, html: str, url: str, ahora: datetime) -> list[PrecioRelevado]:
        resultados: list[PrecioRelevado] = []
        vistos: set[str] = set()
        for prod in productos_desde_state(html):
            nombre = (prod.get("productName") or "").strip()
            if not nombre or nombre in vistos:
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
            vistos.add(nombre)
            precio_kg, peso_g = res
            resultados.append(PrecioRelevado(
                carniceria=self.nombre,
                corte_original=nombre,
                corte_normalizado=corte,
                precio_kg=precio_kg,
                fecha=ahora,
                segmento=self.segmento,
                url_fuente=f"{self.base_url}{prod.get('link', '')}" if prod.get("link") else url,
                peso_g=peso_g,
                marca=prod.get("brand"),
            ))
        return resultados

    def _desde_jsonld(self, html: str, url: str, ahora: datetime) -> list[PrecioRelevado]:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "lxml")
        resultados: list[PrecioRelevado] = []
        vistos: set[str] = set()
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            items = data.get("itemListElement") if isinstance(data, dict) else data
            if items is None:
                items = [data]
            for entry in (items if isinstance(items, list) else [items]):
                if isinstance(entry, dict) and "item" in entry:
                    entry = entry["item"]
                if not isinstance(entry, dict) or entry.get("@type") not in ("Product", ["Product"]):
                    continue
                nombre = entry.get("name", "")
                if not nombre or nombre in vistos:
                    continue
                corte = normalizar(nombre)
                if not corte:
                    continue
                offer = entry.get("offers", {})
                if isinstance(offer, list):
                    offer = offer[0] if offer else {}
                try:
                    precio = float(offer.get("price") or offer.get("lowPrice") or 0)
                except (ValueError, TypeError):
                    continue
                # Sin unidad de medida: solo si el nombre dice "x kg" o trae el peso
                peso = peso_kg_en_nombre(nombre)
                if _POR_KG_RE.search(nombre):
                    precio_kg = precio
                elif peso:
                    precio_kg = precio / peso
                else:
                    continue
                if not (PRECIO_KG_MIN <= precio_kg <= PRECIO_KG_MAX):
                    continue
                vistos.add(nombre)
                resultados.append(PrecioRelevado(
                    carniceria=self.nombre,
                    corte_original=nombre,
                    corte_normalizado=corte,
                    precio_kg=round(precio_kg, 2),
                    fecha=ahora,
                    segmento=self.segmento,
                    url_fuente=entry.get("url") or url,
                    peso_g=round(peso * 1000) if peso else None,
                    marca=entry.get("brand", {}).get("name") if isinstance(entry.get("brand"), dict) else None,
                ))
        return resultados

    async def relevar(self) -> list[PrecioRelevado]:
        if not self.category_path:
            raise ScraperError(f"{self.nombre}: category_path no definido")

        url = f"{self.base_url}{self.category_path}"
        try:
            html = await self.get_html(url)
        except Exception as e:
            raise ScraperError(f"{self.nombre}: no se pudo cargar {url}: {e}")

        ahora = datetime.now()
        resultados = self._desde_state(html, url, ahora)
        origen = "__STATE__"
        if not resultados:
            resultados = self._desde_jsonld(html, url, ahora)
            origen = "JSON-LD"

        if not resultados:
            raise ScraperError(
                f"{self.nombre}: no se pudieron extraer productos del HTML de {url}. "
                f"Probable cambio en la estructura de la página (usar la variante "
                f"intelligent-search)."
            )
        log.info(f"[{self.nombre}] {len(resultados)} cortes desde HTML ({origen})")
        return resultados
