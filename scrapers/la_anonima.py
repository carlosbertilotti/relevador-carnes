"""
Scraper async de La Anónima (https://www.laanonima.com.ar).

Historia (dic-2026):
  - laanonimaonline.com ya no existe: redirige a www.laanonima.com.ar.
  - hiperlibertad.com.ar también redirige acá: La Anónima se quedó con Libertad y
    los hiper de Córdoba (Jacinto Ríos, Rivera, Ruta 9, Lugones) son ahora
    sucursales de La Anónima. Ver scrapers/hiper_libertad.py.

El sitio es HTML armado en el servidor (PHP detrás de CloudFront). La categoría
"Carne Vacuna" (/carne-vacuna/n2_586/) trae TODOS los productos en una sola
página: cada tarjeta es un div.producto-item con los datos en atributos data-*
(data-nombre, data-precio, data-marca...) y una leyenda "Kilos" o "Unidades".

Sucursal y precios: los precios cambian según la sucursal "super" elegida, que el
sitio guarda en la cookie Id-Sucursal-Super. Para elegirla como lo hace cualquier
visitante, se consulta la API pública del propio sitio:
    GET https://api.laanonima.com.ar/sucursal/<codigo_postal>
y se toma la primera sucursal super (igual que su JavaScript). Si esa API no
responde, se usa un id de sucursal conocido (sucursal_fallback).

Precio por kilo:
  - Tarjeta "Kilos" (se vende por peso): data-precio ya es $/kg.
  - Tarjeta "Unidades" (bandeja / paquete): se usa la leyenda del sitio
    "Precio por 1 kg: $ X"; si no está, el peso del nombre ("x 500 g."); si no
    hay peso, el producto se descarta.
"""
import logging
import re
from datetime import datetime
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from .base import ScraperBase, PrecioRelevado, ScraperError
from normalizador import normalizar

log = logging.getLogger(__name__)

# Rango de $/kg que aceptamos acá (lo fino lo hace sanear_precios en run.py).
PRECIO_KG_MIN = 3_000
PRECIO_KG_MAX = 150_000

# "Precio por 1 kg: $ 17.980" / "Precio por 100 g: $ 1.798"
_RE_REFERENCIA = re.compile(
    r"precio\s+por\s+([\d.,]+)\s*(kg|kilo|g|gr|grs)\b[^$]*\$\s*([\d.]+(?:,\d+)?)",
    re.IGNORECASE,
)
# Peso en el nombre: "x 500 g.", "x 1 kg", "1,5 kg", "x 750 grs"
_RE_PESO = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kg|kgs|kilos?|g|gr|grs|gramos)\b\.?", re.IGNORECASE)
_RE_POR_KG = re.compile(r"\(\s*kg\s*\)|\bx\s*kg\b|\bpor\s+kg\b", re.IGNORECASE)


def _num_ar(texto: str) -> Optional[float]:
    """'17.980' -> 17980.0 ; '1,5' -> 1.5 ; '8990' -> 8990.0"""
    if not texto:
        return None
    t = texto.strip()
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    try:
        return float(t)
    except ValueError:
        return None


def _peso_g_del_nombre(nombre: str) -> Optional[int]:
    m = _RE_PESO.search(nombre)
    if not m:
        return None
    cant = _num_ar(m.group(1))
    if not cant or cant <= 0:
        return None
    unidad = m.group(2).lower()
    gramos = cant * 1000 if unidad.startswith("k") else cant
    return int(round(gramos)) if gramos >= 50 else None


class LaAnonimaScraper(ScraperBase):
    nombre = "La Anónima"
    segmento = "commodity"
    base_url = "https://www.laanonima.com.ar"
    api_url = "https://api.laanonima.com.ar"
    categoria_path = "/carne-vacuna/n2_586/"
    # Sucursal: por código postal, como la elige un visitante. 9000 = Comodoro
    # Rivadavia, que es la que el sitio muestra por defecto sin cookie.
    codigo_postal = "9000"
    sucursal_fallback = "47"          # Comodoro Riv. 13 de Diciembre
    min_cortes_esperados = 8
    delay_range = (0.8, 1.6)
    max_concurrent_requests = 1

    async def _id_sucursal(self) -> str:
        """Pide al sitio la sucursal super para el código postal configurado."""
        try:
            data = await self.get_json(f"{self.api_url}/sucursal/{self.codigo_postal}")
            sucursales = (data.get("super") or {}).get("sucursales") or []
            elegida = next((s for s in sucursales if not s.get("soloInformatica")),
                           sucursales[0] if sucursales else None)
            if elegida and elegida.get("idSucursal"):
                log.info(f"[{self.nombre}] CP {self.codigo_postal} -> sucursal "
                         f"{elegida['idSucursal']} ({(elegida.get('descLocalidad') or '').strip()})")
                return str(elegida["idSucursal"])
            log.warning(f"[{self.nombre}] CP {self.codigo_postal} sin sucursal super; "
                        f"uso la {self.sucursal_fallback}")
        except Exception as e:
            log.warning(f"[{self.nombre}] no pude consultar la sucursal ({e}); "
                        f"uso la {self.sucursal_fallback}")
        return self.sucursal_fallback

    def _precio_kg(self, card, nombre: str, precio: float) -> tuple[Optional[float], Optional[int]]:
        """Devuelve ($/kg, peso_g del paquete) o (None, None) si no se puede saber."""
        unidad_el = card.select_one('[id^="unidades_"]')
        unidad = unidad_el.get_text(" ", strip=True).lower() if unidad_el else ""
        ref_el = card.select_one(".leyenda-precio-referencia")
        ref_txt = ref_el.get_text(" ", strip=True) if ref_el else ""
        peso_g = _peso_g_del_nombre(nombre)

        if unidad.startswith("kilo") or (not unidad and _RE_POR_KG.search(nombre)):
            return precio, None        # se vende por peso: el precio es por kilo

        m = _RE_REFERENCIA.search(ref_txt)
        if m:
            cant = _num_ar(m.group(1))
            valor = _num_ar(m.group(3))
            if cant and valor:
                gramos = cant * 1000 if m.group(2).lower().startswith("k") else cant
                return round(valor * 1000 / gramos, 2), peso_g
        if peso_g:
            return round(precio * 1000 / peso_g, 2), peso_g
        return None, None

    def _parsear(self, html: str, url: str) -> list[PrecioRelevado]:
        soup = BeautifulSoup(html, "lxml")
        cards = soup.select("div.producto-item")
        ahora = datetime.now()
        out: list[PrecioRelevado] = []
        vistos: set[str] = set()
        for card in cards:
            a = card.select_one("a[data-nombre]")
            if not a:
                continue
            nombre = (a.get("data-nombre") or "").strip()
            if not nombre or nombre in vistos:
                continue
            vistos.add(nombre)
            corte = normalizar(nombre)
            if not corte:
                continue
            try:
                precio = float(a.get("data-precio") or 0)
            except ValueError:
                continue
            if precio <= 0:
                continue
            precio_kg, peso_g = self._precio_kg(card, nombre, precio)
            if precio_kg is None:
                log.debug(f"[{self.nombre}] sin $/kg: {nombre}")
                continue
            if not (PRECIO_KG_MIN <= precio_kg <= PRECIO_KG_MAX):
                log.debug(f"[{self.nombre}] fuera de rango ${precio_kg:,.0f}/kg: {nombre}")
                continue
            boton = card.select_one("button[data-existencia-super]")
            disponible = (boton.get("data-existencia-super") == "S") if boton else True
            out.append(PrecioRelevado(
                carniceria=self.nombre,
                corte_original=nombre,
                corte_normalizado=corte,
                precio_kg=precio_kg,
                fecha=ahora,
                segmento=self.segmento,
                url_fuente=urljoin(self.base_url, a.get("href") or "") or url,
                peso_g=peso_g,
                marca=(a.get("data-marca") or "").strip() or None,
                disponible=disponible,
            ))
        if not cards:
            raise ScraperError(
                f"{self.nombre}: la página no trajo tarjetas div.producto-item. "
                f"Probable cambio de HTML en {url}"
            )
        return out

    async def relevar(self) -> list[PrecioRelevado]:
        sucursal = await self._id_sucursal()
        # Misma cookie que pone el sitio cuando el visitante elige sucursal.
        dominio = ".laanonima.com.ar"
        self._client.cookies.set("Id-Sucursal-Super", sucursal, domain=dominio)
        self._client.cookies.set("codigoPostal", self.codigo_postal, domain=dominio)
        self._client.cookies.set("seleccionocp", "1", domain=dominio)

        url = f"{self.base_url}{self.categoria_path}"
        html = await self.get_html(url)
        resultados = self._parsear(html, url)
        if not resultados:
            raise ScraperError(
                f"{self.nombre}: la categoría cargó pero ningún producto dio un "
                f"corte vacuno con $/kg (¿cambió el HTML o la categoría?)"
            )
        log.info(f"[{self.nombre}] {len(resultados)} cortes (sucursal {sucursal})")
        return resultados
