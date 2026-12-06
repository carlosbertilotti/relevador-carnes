"""
Super MaMi / Dino Online (https://www.supermami.com.ar) — supermercados del
grupo Dinosaurio, Córdoba capital. dinoonline.com.ar redirige acá.

Plataforma Oracle Commerce (ATG/Endeca), HTML server-side. La categoría
"Fresco > Carnes > Vaca" lista todo en una sola página con Nrpp=100.
Cada producto trae, por ley de góndolas, el precio por unidad de medida:

    <div class="precio-referencia">$ 16900.0 x Kilogramo</div>

Ese es el precio vigente (si hay rebaja, el "antes $..." aparece aparte en
precio-unidad). Se toma sólo lo que viene "x Kilogramo"; si algún día aparece
un producto por unidad, se intenta con el peso del nombre o se descarta.
"""
import logging
import re
from datetime import datetime
from html import unescape
from typing import Optional

from .base import ScraperBase, PrecioRelevado, ScraperError
from normalizador import normalizar

log = logging.getLogger(__name__)

CATEGORIA = "/super/categoria/supermami-fresco-carnes-vaca/_/N-1l7b1b7"
_RE_CATEGORIA = re.compile(r'href="(/super/categoria/supermami-fresco-carnes-vaca/_/N-[A-Za-z0-9]+)')

_RE_BLOQUE = re.compile(r'(?=<div[^>]*\bclass="product"[^>]*\bid="prod\d+")')
_RE_NOMBRE = re.compile(r'class="description[^"]*"[^>]*\btitle="([^"]+)"')
_RE_LINK = re.compile(r'href="(/super/producto/[^";]+)')
_RE_REF = re.compile(r'class="precio-referencia">\s*\$\s*([0-9][0-9.,]*)\s*x\s*([A-Za-zé]+)', re.I)
_RE_TOTAL = re.compile(r'Resultado\s*<strong>\d+</strong>\s*a\s*<strong>\d+</strong>\s*de\s*<strong>(\d+)</strong>')
_PESO = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kgs?|grs?|gramos|g)\b", re.I)


def _num(txt: str) -> Optional[float]:
    """'16900.0' → 16900.0 ; '16,900.00' → 16900.0 ; '16.900,00' → 16900.0"""
    t = txt.strip()
    if "," in t and "." in t:
        t = t.replace(",", "") if t.rfind(".") > t.rfind(",") else t.replace(".", "").replace(",", ".")
    elif "," in t:
        t = t.replace(",", ".") if len(t.split(",")[-1]) <= 2 else t.replace(",", "")
    try:
        return float(t)
    except ValueError:
        return None


def _peso_kg(nombre: str) -> Optional[float]:
    m = _PESO.search(nombre)
    if not m:
        return None
    val = float(m.group(1).replace(",", "."))
    if not m.group(2).lower().startswith("k"):
        val /= 1000
    return val if 0.1 <= val <= 15 else None


class SuperMamiScraper(ScraperBase):
    nombre = "Super MaMi"
    segmento = "commodity"
    base_url = "https://www.supermami.com.ar"
    min_cortes_esperados = 15
    delay_range = (1.0, 2.0)

    def _url(self, categoria: str, offset: int) -> str:
        return f"{self.base_url}{categoria}?No={offset}&Nrpp=100"

    async def _paginas(self, categoria: str) -> list[str]:
        paginas = [await self.get_html(self._url(categoria, 0))]
        m = _RE_TOTAL.search(paginas[0])
        total = int(m.group(1)) if m else 0
        offset = 100
        while offset < min(total, 400):
            paginas.append(await self.get_html(self._url(categoria, offset)))
            offset += 100
        return paginas

    async def relevar(self) -> list[PrecioRelevado]:
        categoria = CATEGORIA
        try:
            paginas = await self._paginas(categoria)
        except Exception as e:
            paginas, err = [], e
        else:
            err = None
        if not any('class="precio-referencia"' in p for p in paginas):
            # El id de la categoría (N-xxxx) es de Endeca y puede cambiar: buscarlo en la home.
            home = await self.get_html(f"{self.base_url}/super/home")
            m = _RE_CATEGORIA.search(home)
            if not m:
                raise ScraperError(f"Super MaMi: no encontré la categoría de carne vacuna ({err or 'sin productos'})")
            categoria = m.group(1)
            log.info(f"[{self.nombre}] categoría nueva: {categoria}")
            paginas = await self._paginas(categoria)

        ahora = datetime.now()
        out: list[PrecioRelevado] = []
        vistos: set[str] = set()
        for html in paginas:
            for bloque in _RE_BLOQUE.split(html)[1:]:
                bloque = bloque[:8000]
                mn = _RE_NOMBRE.search(bloque)
                mr = _RE_REF.search(bloque)
                if not mn or not mr:
                    continue
                nombre = re.sub(r"\s+", " ", unescape(mn.group(1))).strip().rstrip(".")
                if nombre in vistos:
                    continue
                vistos.add(nombre)
                corte = normalizar(nombre)
                if not corte:
                    continue
                precio = _num(mr.group(1))
                unidad = mr.group(2).lower()
                if not precio:
                    continue
                peso = None
                if unidad.startswith("kilo"):
                    precio_kg = precio
                else:
                    peso = _peso_kg(nombre)
                    if not peso:
                        continue          # por unidad y sin peso: no se puede pasar a $/kg
                    precio_kg = precio / peso
                if not (3000 <= precio_kg <= 150000):
                    continue
                ml = _RE_LINK.search(bloque)
                out.append(PrecioRelevado(
                    carniceria=self.nombre,
                    corte_original=nombre,
                    corte_normalizado=corte,
                    precio_kg=round(precio_kg, 2),
                    fecha=ahora,
                    segmento=self.segmento,
                    url_fuente=f"{self.base_url}{ml.group(1)}" if ml else f"{self.base_url}{categoria}",
                    peso_g=int(peso * 1000) if peso else None,
                    marca="Cabaña Beltrán" if "BELTRAN" in nombre.upper() else None,
                ))

        if not out:
            raise ScraperError(f"Super MaMi: 0 cortes reconocibles ({len(vistos)} productos vistos)")
        return out
