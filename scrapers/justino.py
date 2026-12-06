"""
Justino Carni (https://justino.com.ar) — carnicería premium, CABA.

WooCommerce. OJO: la Store API devuelve el precio ESTIMADO DE LA PIEZA
(ej. Colita $40.150 = $36.500/kg × 1,1 kg), no el precio por kg.

Estrategia (dic-2026):
  1. La Store API trae, además del precio de la pieza, el PESO con el que
     la tienda calcula ese precio ("weight": "1.1", "formatted_weight":
     "1,1 kg"). $/kg = precio ÷ peso. Chequeado contra el $/kg que mostraba
     la página de cada producto (corrida del 26/11/2026): 24 de 27 iguales
     al peso; los otros 3 eran promos de noviembre que ya no están.
  2. Solo si un producto no trae peso, se intenta leer el "$ X /kg" de la
     página del producto (bloque p.price), como hacía antes.

Por qué cambió: desde el 27/11/2026 la tienda está en modo "Próximamente"
(WooCommerce coming soon): las páginas de producto muestran "¡Disculpa este
desastre!..." sin precios, pero la Store API sigue respondiendo. Además así
se hace 1 request en vez de ~28.
"""
import logging
import re
from datetime import datetime

from bs4 import BeautifulSoup

from .base import ScraperBase, PrecioRelevado, ScraperError
from normalizador import normalizar

log = logging.getLogger(__name__)

API = "https://justino.com.ar/wp-json/wc/store/v1/products?per_page=100&page={page}"

# Rango plausible de $/kg al público (premium, dic-2026). Fuera de esto,
# el peso o el precio de la API están mal cargados y se descarta.
PRECIO_KG_MIN = 5_000
PRECIO_KG_MAX = 150_000


def _precio_kg(html: str) -> float | None:
    """$/kg leído de la página del producto ("$ 36.500,00 /kg")."""
    soup = BeautifulSoup(html, "lxml")
    for p in soup.select(".summary p.price, p.price"):
        t = p.get_text(" ", strip=True)
        if "/kg" not in t.lower():
            continue
        # Si hay descuento, <ins> es el precio vigente
        ins = p.select_one("ins")
        t = (ins.get_text(" ", strip=True) if ins else t)
        m = re.search(r"([\d\.]+),(\d{2})", t)
        if m:
            return float(f"{m.group(1).replace('.', '')}.{m.group(2)}")
    return None


def _precio_pieza(p: dict) -> float | None:
    pr = p.get("prices") or {}
    try:
        return int(pr["price"]) / 10 ** int(pr.get("currency_minor_unit", 2))
    except (KeyError, ValueError, TypeError):
        return None


def _peso_kg(p: dict) -> float | None:
    """Peso de la pieza en kg según la Store API ("weight" + unidad de "formatted_weight")."""
    w = (p.get("weight") or "").strip().replace(",", ".")
    try:
        val = float(w)
    except ValueError:
        return None
    unidad = (p.get("formatted_weight") or "").strip().lower()
    if unidad.endswith(" g") or unidad.endswith(" gr"):
        val /= 1000
    return val if 0.1 <= val <= 15 else None


class JustinoScraper(ScraperBase):
    nombre = "Justino"
    segmento = "premium"
    base_url = "https://justino.com.ar"
    min_cortes_esperados = 8

    async def relevar(self) -> list[PrecioRelevado]:
        productos: list[dict] = []
        for page in range(1, 4):
            lote = await self.get_json(API.format(page=page))
            if not lote:
                break
            productos.extend(lote)
            if len(lote) < 100:
                break

        ahora = datetime.now()
        out: list[PrecioRelevado] = []
        sin_peso: list[tuple[dict, str]] = []
        n_cortes = 0

        for p in productos:
            nombre = (p.get("name") or "").strip()
            corte = normalizar(nombre)
            if not corte:
                continue
            n_cortes += 1
            precio = _precio_pieza(p)
            peso = _peso_kg(p)
            if not precio or precio <= 0:
                continue
            if not peso:
                sin_peso.append((p, corte))
                continue
            precio_kg = round(precio / peso, 2)
            if not (PRECIO_KG_MIN <= precio_kg <= PRECIO_KG_MAX):
                log.debug(f"[Justino] descarto «{nombre}»: ${precio_kg:,.0f}/kg fuera de rango")
                continue
            out.append(PrecioRelevado(
                carniceria=self.nombre,
                corte_original=nombre,
                corte_normalizado=corte,
                precio_kg=precio_kg,
                fecha=ahora,
                segmento=self.segmento,
                url_fuente=p.get("permalink", self.base_url),
                peso_g=int(round(peso * 1000)),
                disponible=bool(p.get("is_in_stock", True)),
            ))

        # Plan B, solo para los que no traen peso: el "$ X /kg" de la página.
        for p, corte in sin_peso:
            if not p.get("permalink"):
                continue
            try:
                html = await self.get_html(p["permalink"])
            except Exception as e:
                log.debug(f"[Justino] {p.get('name')}: {e}")
                continue
            precio_kg = _precio_kg(html)
            if not precio_kg or not (PRECIO_KG_MIN <= precio_kg <= PRECIO_KG_MAX):
                continue
            out.append(PrecioRelevado(
                carniceria=self.nombre,
                corte_original=p["name"],
                corte_normalizado=corte,
                precio_kg=precio_kg,
                fecha=ahora,
                segmento=self.segmento,
                url_fuente=p["permalink"],
                disponible=bool(p.get("is_in_stock", True)),
            ))

        if not out:
            raise ScraperError(
                f"Justino: {n_cortes} cortes en catálogo pero ninguno con peso "
                f"en la Store API ni precio /kg en la página"
            )
        return out
