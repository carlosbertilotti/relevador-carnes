"""
Scraper de SEPA (Sistema Electrónico de Publicidad de Precios Argentinos).

SEPA es el sistema oficial donde los supermercados grandes están obligados a
publicar sus precios. Un solo archivo trae Coto, Carrefour, Día, Jumbo, Disco,
Vea, ChangoMás, La Anónima, Toledo y otros; este scraper devuelve
PrecioRelevado con `carniceria` = la cadena (no "SEPA").

Dónde están los datos (dataset "sepa-precios", id 6f47ec76-...):
  - Hay 7 ZIP fijos, uno por día de la semana (sepa_lunes.zip ... sepa_domingo.zip),
    que se pisan cada semana. El del día se publica ~16:20 hora AR, así que a
    las 9 AR el más nuevo es el de AYER (el "de hoy" tiene 7 días).
    -> se ordenan por last_modified, no por nombre del día.
  - Catálogo: primero el CKAN de datos.produccion.gob.ar (el mismo host de los
    ZIP), después el de datos.gob.ar (que da 502/504 seguido). Si no responde
    ninguno, se usan las URL conocidas de los recursos, empezando por la de ayer.
  - Cada ZIP (~330 MB) es un ZIP de ZIPs, uno por comercio, con comercio.csv,
    sucursales.csv y productos.csv separados por "|". productos.csv trae una
    fila por producto y sucursal (~15 millones de filas en total).

Robustez y tiempo (Actions corta todo a los 20 min):
  - La descarga va en streaming a un archivo temporal y por HTTP/1.1 (con HTTP/2
    el servidor tiraba FrameTooLargeError), con un presupuesto total de tiempo.
  - El procesamiento corre en un thread: lectura línea por línea con split("|")
    y caché por descripción (~15 s para todo el archivo, antes eran 10-16 min).
  - Se prueban como mucho 2 ZIP. Nunca pasa de ~3 min.

Precio por kilo:
  - Presentación en kg o g: precio_lista / peso.
  - Por unidad: peso del nombre ("x 500 g"), o la referencia del comercio si es
    1 kg, o la referencia en gramos si cierra con precio_lista; si no, se descarta.
  - Paquetes de menos de 250 g se descartan (son fiambres, condimentos, etc.).
  - Por cadena y producto se toma la mediana entre sucursales.

Filtro de carne vacuna fresca: el normalizador reconoce cortes por nombre, pero
en un super eso trae ruido ("Pimienta molida" -> picada, "Pan de lomo" -> lomo,
"Falda denim" -> falda, fiambres, congelados, guanaco, cerdo, comidas
preparadas). _EXCLUIR saca todo eso antes de normalizar.
"""
import asyncio
import io
import logging
import os
import re
import tempfile
import time
import unicodedata
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Optional

import httpx

from .base import ScraperBase, PrecioRelevado, ScraperError, USER_AGENT
from normalizador import normalizar

log = logging.getLogger(__name__)

SEPA_DATASET_URL = "https://datos.produccion.gob.ar/dataset/sepa-precios"
SEPA_CATALOGOS = [
    "https://datos.produccion.gob.ar/api/3/action/package_show?id=sepa-precios",
    "https://datos.gob.ar/api/3/action/package_show?id=precios-claros-base-sepa1",
]
_BASE_RECURSOS = ("https://datos.produccion.gob.ar/dataset/"
                  "6f47ec76-d1ce-4e34-a7e1-621fe9b1d0b5/resource")
# weekday() -> (id de recurso, archivo). Plan C si los dos catálogos se caen.
SEPA_ZIPS_CONOCIDOS = {
    0: ("0a9069a9-06e8-4f98-874d-da5578693290", "sepa_lunes.zip"),
    1: ("9dc06241-cc83-44f4-8e25-c9b1636b8bc8", "sepa_martes.zip"),
    2: ("1e92cd42-4f94-4071-a165-62c4cb2ce23c", "sepa_miercoles.zip"),
    3: ("d076720f-a7f0-4af8-b1d6-1b99d5a90c14", "sepa_jueves.zip"),
    4: ("91bc072a-4726-44a1-85ec-4a8467aad27e", "sepa_viernes.zip"),
    5: ("b3c3da5d-213d-41e7-8d74-f23fda0a3c30", "sepa_sabado.zip"),
    6: ("f8e75128-515a-436e-bf8d-5c63a62f2005", "sepa_domingo.zip"),
}
HORA_AR = timezone(timedelta(hours=-3))
HORA_PUBLICACION_AR = 17          # el ZIP del día ya está publicado después de esta hora

# Si querés forzar un ZIP (mirror propio, por ejemplo). Para pruebas locales
# también se puede apuntar a un archivo ya bajado con la variable SEPA_ZIP_LOCAL.
SEPA_FORCED_ZIP_URL: Optional[str] = None

PRESUPUESTO_S = 170               # tope de todo el scraper (catálogo + descarga)
MAX_ZIPS = 2                      # cuántos ZIP probar como mucho
PESO_MIN_G = 250                  # paquetes más chicos no son un corte
PRECIO_KG_MIN = 5_000
PRECIO_KG_MAX = 120_000

# Cadenas que nos interesan: regex sobre el nombre de la bandera (y, si no
# matchea, sobre la URL de la bandera: Carrefour publica sus formatos como
# "Maxi", "Market", "Express"). Siempre con límites de palabra: "DIA" no debe
# matchear "MEDIA" ni "MAS" cualquier cosa.
BANDERAS = [
    (re.compile(r"\bcoto\b"), "Coto"),
    (re.compile(r"\bcarrefour\b"), "Carrefour"),
    (re.compile(r"\bjumbo\b"), "Jumbo"),
    (re.compile(r"\bdisco\b"), "Disco"),
    (re.compile(r"\bvea\b"), "Vea"),
    (re.compile(r"\bdia\b"), "Día"),
    (re.compile(r"chango\s*mas|\bmasonline\b"), "ChangoMás"),
    (re.compile(r"\bwalmart\b"), "Walmart"),
    (re.compile(r"\bla\s+anonima\b"), "La Anónima"),
    (re.compile(r"\bmaxiconsumo\b"), "Maxiconsumo"),
    (re.compile(r"\bvital\b"), "Vital"),
    (re.compile(r"\bdiarco\b"), "Diarco"),
    (re.compile(r"\byaguar\b"), "Yaguar"),
    (re.compile(r"\bjosimar\b"), "Josimar"),
    (re.compile(r"\btoledo\b"), "Toledo"),
    (re.compile(r"\bmakro\b"), "Makro"),
]

# Segmento por cadena (mismo criterio que el resto de los scrapers)
SEGMENTOS = {
    "Coto": "commodity", "Carrefour": "commodity", "Día": "commodity",
    "Vea": "commodity", "ChangoMás": "commodity", "Walmart": "commodity",
    "La Anónima": "commodity",
    "Jumbo": "intermedio", "Disco": "intermedio",
    "Maxiconsumo": "mayorista", "Vital": "mayorista", "Diarco": "mayorista",
    "Yaguar": "mayorista", "Makro": "mayorista",
    "Josimar": "premium", "Toledo": "intermedio",
}

# Lo que NO es carne vacuna fresca aunque el nombre tenga un corte.
# Se aplica sobre la descripción en minúsculas y sin acentos.
_EXCLUIR = re.compile(r"""
    \b(cong|congel\w*|descong\w*|desco)\b
  | \b(cerdo|porcin\w*|ovin\w*|cordero|chivito|cabrito|guanaco|pollo|pavo|pescado
       |merluza|atun|lechon|conejo|ciervo|jabali|bufalo)\b
  | \bcaba[nñ]a\s+argentina\b
  | \b(fiambre\w*|fiam|jamon\w*|panceta|salame\w*|mortadel\w*|bondiola|chistorra
       |salchich\w*|morcilla|feta|fetas|lomito|trozer|recorte|barolo|lario|paladini)\b
  | (?<!bife\sde\s)\bchorizo\w*
  | (?<!bola\sde\s)\blomo\s+fet | finas\s+hierb | \bc\.?\s?aus(tral)?\b | \bcampo\s+austral\b
  | \b(ahumad\w*|curad\w*|embuchad\w*|horneado|praga|cocid\w*|coci)\b
  | \(vacio\)
  | \bpaleta\s+fet
  | \b(milanesa\w*|milane|mila|rebozad\w*|empanad\w*|hamburgues\w*|albondig\w*
       |arrollad\w*|rellen[oa]s?|braseado|escabeche|guiso|estofado)\b
  | \ba\s+la\s+(criolla|cazadora|provenzal|portuguesa|pizza|parrilla)\b
  | \bal\s+(horno|malbec|verdeo|champignon)\b
  | \bcomida\w* | \bensalada | \bagnolot\w* | \bravioles?\b | \bpizza\w* | \bpanini\b
  | \bkepe\b | \bsandwich\w* | \bpan\b | \btartas?\b | \bquento\b | \bpapas\b
  | \b(pimienta|canela|moscada|curcuma|albahaca|azucar|oregano|pimenton|comino|perejil
       |tomillo|romero|laurel|jengibre|condiment\w*|aderez\w*|mayonesa|chimichurri
       |merken|curry|especias?|caldo|sopa|salsa|sal|ajo|desecad\w*|deshidratad\w*)\b
  | locos\s+x\s+el\s+asado
  | (?<!carne\s)\bmolid[ao]s?\b
  | \b(discos?\s+(de\s+)?arroz|lays|check|alfajor\w*|bizcocho\w*|luccianos|haulani|sorbete
       |chocola\w*|helado\w*|snack\w*|galletit\w*|papas\s+fritas)\b
  | \b(arbol|pino|tornillo\w*|cuchill\w*|juego|jgo|iniciador|bolsa|expositor|cepillo
       |bombilla|maquillaje\w*|stiga|juguete|peine|tex|denim|volado|bijouterie|formitas
       |tuiti|perro|gato|mascota\w*|alimento|plato|cubierto\w*|pinchos?|set|madera|pelota
       |pelo|mo\s+o)\b
  | \b\d+\s*cm\b
  | \bpicada\s*["“”]|\bpicada\s+(de\s+fiambre\w*|d/fiam|gourmet)|\bgran\s+picada|\bcombo?\b
  | \bbife\s+con\s+lomo\b|\bcon\s+lomo\b|\bcinta\s+de\s+lomo\b|\blomo\s+chato\b|\bcostillar\b
  | \bcuarto\s+trasero\b|\bmedia\s+res\b
  | \b(swift|paty|union\s+ganadera)\b
  | \babc\b                      # códigos genéricos de ChangoMás, todos a $30.000
""", re.IGNORECASE | re.VERBOSE)

# Marcas de fiambres, cerdo y elaborados (sobre la marca sin acentos).
_EXCLUIR_MARCA = re.compile(
    r"\bcaban|agroporc|paladini|\bswift\b|\bpaty\b|union\s+ganadera|\blario\b|cagnoli|\bebro\b"
    r"|las\s+dinas|la\s+casona|barolo|campo\s+austral|trozer|\baliada\b|flor\s+de\s+linares"
    r"|granja|\bsadia\b|\bcalchaqui\b|\bpaladini\b|\bpiamontesa\b|\bbocatti\b",
    re.IGNORECASE)

_RE_PESO = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kgs?|kgr|kilos?|grs?|grm|gramos|g)\b", re.IGNORECASE)
_U_KG = {"kg", "kgm", "kgr", "kgs", "kilo", "kilos", "kilogramo", "kilogramos"}
_U_G = {"g", "gr", "grs", "grm", "gramo", "gramos"}
_U_UNI = {"", "uni", "un", "unid", "unidad", "unidades", "ea", "u", "ud", "uds"}
_MARCAS_VACIAS = {"", "s/d", "sd", "no aplica marca", "sin marca", "generico", "-"}


def _sin_acentos(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def _num(s: str) -> Optional[float]:
    s = (s or "").strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _unidad(s: str) -> str:
    return re.sub(r"[^a-z]", "", (s or "").lower())


def _bandera(nombre: str, url: str) -> Optional[str]:
    texto = _sin_acentos(nombre or "")
    for rx, etiqueta in BANDERAS:
        if rx.search(texto):
            return etiqueta
    # Por URL solo Carrefour: sus formatos se llaman "Maxi", "Market", "Express".
    # (Topsy y Bomba tienen la URL de La Anónima pero no son La Anónima.)
    if re.search(r"\bcarrefour\b", _sin_acentos(url or "")):
        return "Carrefour"
    return None


_cache_marca: dict = {}


def _excluir_marca(marca: str) -> bool:
    r = _cache_marca.get(marca)
    if r is None:
        r = _cache_marca[marca] = bool(_EXCLUIR_MARCA.search(_sin_acentos(marca)))
    return r


def _clasificar(desc: str):
    """-> (corte, descripción limpia, peso en g del nombre) o False si no es carne vacuna."""
    limpia = re.sub(r"\s+", " ", desc).strip().strip('"').strip()
    if not limpia:
        return False
    if _EXCLUIR.search(_sin_acentos(limpia)):
        return False
    corte = normalizar(limpia)
    if not corte:
        return False
    peso_g = None
    m = _RE_PESO.search(limpia)
    if m:
        cant = _num(m.group(1))
        if cant and cant > 0:
            peso_g = cant * 1000 if m.group(2).lower().startswith("k") else cant
    return corte, limpia, peso_g


def _precio_kg(pl, cant, um, pref, cref, uref, peso_desc) -> tuple[Optional[float], Optional[int]]:
    """-> ($/kg, peso del paquete en g o None si se vende por kilo)."""
    precio = _num(pl)
    if not precio or precio <= 0:
        return None, None
    u = _unidad(um)
    c = _num(cant) or 0.0
    if u in _U_KG and c > 0:
        peso_g = c * 1000
    elif u in _U_G and c > 0:
        peso_g = c
    elif u in _U_UNI:
        ur, cr, pr = _unidad(uref), _num(cref) or 0.0, _num(pref) or 0.0
        ref_g = cr * 1000 if ur in _U_KG else (cr if ur in _U_G else 0.0)
        if peso_desc:
            peso_g = peso_desc
        elif abs(ref_g - 1000) < 1:
            return (pr or precio), None          # precio de referencia = por kilo
        elif ref_g >= PESO_MIN_G and pr and abs(pr - precio * 1000 / ref_g) <= 0.02 * pr:
            peso_g = ref_g                       # la referencia es el peso del paquete
        else:
            return None, None
    else:
        return None, None
    if peso_g < PESO_MIN_G:
        return None, None
    return precio * 1000 / peso_g, (None if abs(peso_g - 1000) < 1 else int(round(peso_g)))


def _leer_banderas(zf: zipfile.ZipFile, nombre: str) -> dict[str, str]:
    """comercio.csv -> {id_bandera: cadena} solo para las cadenas de interés."""
    texto = zf.read(nombre).decode("utf-8-sig", errors="replace").splitlines()
    if not texto:
        return {}
    hdr = [h.strip().lower() for h in texto[0].split("|")]
    idx = {h: i for i, h in enumerate(hdr)}
    i_b, i_n, i_u = idx.get("id_bandera"), idx.get("comercio_bandera_nombre"), idx.get("comercio_bandera_url")
    if i_b is None or i_n is None:
        return {}
    out = {}
    for linea in texto[1:]:
        p = linea.split("|")
        if len(p) <= max(i_b, i_n):
            continue
        etiqueta = _bandera(p[i_n], p[i_u] if i_u is not None and len(p) > i_u else "")
        if etiqueta:
            out[p[i_b].strip()] = etiqueta
    return out


def _buscar(zf: zipfile.ZipFile, clave: str) -> Optional[str]:
    for n in zf.namelist():
        low = n.lower()
        if clave in low and low.endswith((".csv", ".txt")):
            return n
    return None


def _procesar_comercio(data: bytes, cache: dict, acum: dict, stats: Counter) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        f_com, f_prod = _buscar(zf, "comercio"), _buscar(zf, "producto")
        if not f_com or not f_prod:
            stats["sin_csv"] += 1
            return
        banderas = _leer_banderas(zf, f_com)
        if not banderas:
            stats["comercios_ignorados"] += 1
            return
        stats["comercios_leidos"] += 1
        with zf.open(f_prod) as raw:
            f = io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="")
            hdr = [h.strip().lower() for h in f.readline().rstrip("\r\n").split("|")]
            idx = {h: i for i, h in enumerate(hdr)}
            try:
                i_band = idx["id_bandera"]
                i_desc = idx["productos_descripcion"]
                i_cant = idx["productos_cantidad_presentacion"]
                i_um = idx["productos_unidad_medida_presentacion"]
                i_pl = idx["productos_precio_lista"]
            except KeyError as e:
                raise ScraperError(f"SEPA: falta la columna {e} en productos.csv (cambió el formato)")
            i_pr = idx.get("productos_precio_referencia")
            i_cr = idx.get("productos_cantidad_referencia")
            i_ur = idx.get("productos_unidad_medida_referencia")
            i_marca = idx.get("productos_marca")
            n_min = max(i_band, i_desc, i_cant, i_um, i_pl) + 1

            def col(p, i):
                return p[i] if i is not None and i < len(p) else ""

            for linea in f:
                p = linea.split("|")
                if len(p) < n_min:
                    continue
                etiqueta = banderas.get(p[i_band].strip())
                if etiqueta is None:
                    continue
                stats["filas"] += 1
                desc = p[i_desc]
                info = cache.get(desc)
                if info is None:
                    info = _clasificar(desc)
                    cache[desc] = info
                if not info:
                    continue
                precio_kg, peso_g = _precio_kg(p[i_pl], p[i_cant], p[i_um], col(p, i_pr),
                                               col(p, i_cr), col(p, i_ur), info[2])
                if precio_kg is None:
                    stats["sin_kg"] += 1
                    continue
                if not (PRECIO_KG_MIN <= precio_kg <= PRECIO_KG_MAX):
                    stats["fuera_rango"] += 1
                    continue
                marca = col(p, i_marca).strip()
                if marca and _excluir_marca(marca):
                    continue
                clave = (etiqueta, info[1])
                a = acum.get(clave)
                if a is None:
                    a = acum[clave] = {
                        "corte": info[0], "peso_g": peso_g, "precios": [],
                        "marca": None if marca.lower() in _MARCAS_VACIAS else marca,
                    }
                a["precios"].append(precio_kg)


def procesar_zip_sepa(path: str) -> tuple[list[PrecioRelevado], Counter]:
    """Procesa un ZIP SEPA ya descargado (sincrónico: correr en un thread)."""
    try:
        madre = zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise ScraperError(f"SEPA: ZIP corrupto o incompleto: {e}")
    cache: dict = {}
    acum: dict = {}
    stats: Counter = Counter()
    with madre:
        subs = [n for n in madre.namelist() if n.lower().endswith(".zip")]
        if not subs:
            raise ScraperError(f"SEPA: el ZIP no trae sub-ZIP por comercio "
                               f"({madre.namelist()[:5]})")
        stats["comercios"] = len(subs)
        for n in subs:
            try:
                _procesar_comercio(madre.read(n), cache, acum, stats)
            except ScraperError:
                raise
            except Exception as e:
                stats["comercios_con_error"] += 1
                log.warning(f"[SEPA] error procesando {n.rsplit('/', 1)[-1]}: {type(e).__name__}: {e}")

    ahora = datetime.now()
    out: list[PrecioRelevado] = []
    for (etiqueta, nombre), a in acum.items():
        out.append(PrecioRelevado(
            carniceria=etiqueta,
            corte_original=nombre,
            corte_normalizado=a["corte"],
            precio_kg=round(median(a["precios"]), 2),
            fecha=ahora,
            segmento=SEGMENTOS.get(etiqueta, "commodity"),
            url_fuente=SEPA_DATASET_URL,
            peso_g=a["peso_g"],
            marca=a["marca"],
        ))
    return out, stats


def _urls_conocidas(ahora_ar: datetime) -> list[str]:
    """URL fijas de los 7 ZIP, del más nuevo al más viejo según la hora AR."""
    dia = ahora_ar.date() if ahora_ar.hour >= HORA_PUBLICACION_AR else ahora_ar.date() - timedelta(days=1)
    urls = []
    for d in range(7):
        rid, archivo = SEPA_ZIPS_CONOCIDOS[(dia - timedelta(days=d)).weekday()]
        urls.append(f"{_BASE_RECURSOS}/{rid}/download/{archivo}")
    return urls


class SepaScraper(ScraperBase):
    """
    Descarga el ZIP SEPA más reciente y devuelve precios de cortes vacunos
    para las cadenas de BANDERAS.
    """
    nombre = "SEPA (oficial)"
    segmento = "benchmark"   # se sobrescribe por cadena
    base_url = SEPA_DATASET_URL
    timeout = 15.0           # catálogo: respuestas chicas, que no cuelgue
    max_retries = 2
    min_cortes_esperados = 50
    delay_range = (0.3, 0.8)
    presupuesto_s = PRESUPUESTO_S

    async def _resolver_zip_urls(self) -> list[str]:
        if SEPA_FORCED_ZIP_URL:
            return [SEPA_FORCED_ZIP_URL]
        for catalogo in SEPA_CATALOGOS:
            host = catalogo.split("/")[2]
            try:
                data = await self.get_json(catalogo)
                recursos = (data.get("result") or {}).get("resources") or []
                zips = [r for r in recursos
                        if (r.get("format") or "").upper() == "ZIP" and r.get("url")]
                if not zips:
                    log.warning(f"[SEPA] el catálogo {host} no listó ZIP")
                    continue
                zips.sort(key=lambda r: r.get("last_modified") or r.get("created") or "",
                          reverse=True)
                mas_nuevo = zips[0].get("last_modified") or "?"
                log.info(f"[SEPA] catálogo {host}: {len(zips)} ZIP; el más nuevo es "
                         f"{zips[0]['url'].rsplit('/', 1)[-1]} ({mas_nuevo})")
                try:
                    edad = datetime.now() - datetime.fromisoformat(mas_nuevo[:19])
                except ValueError:
                    edad = None
                # 06/12/26: el catálogo de datos.gob.ar tiene las fechas congeladas en julio aunque apunta
                # a los mismos ZIP: ordenar por esas fechas elige un ZIP de hasta 7 días como si fuera de hoy.
                # Si el catálogo está viejo (o sin fecha legible), su orden no sirve: van las URL fijas por día.
                if edad is None or edad > timedelta(days=2):
                    log.warning(f"[SEPA] el catálogo {host} está viejo "
                                f"({edad.days if edad else '?'} días): uso las URL fijas por día")
                    continue
                return [r["url"] for r in zips]
            except Exception as e:
                log.warning(f"[SEPA] catálogo {host} no respondió ({type(e).__name__}: {e})")
        urls = _urls_conocidas(datetime.now(HORA_AR))
        log.warning(f"[SEPA] sin catálogo: pruebo las URL conocidas desde "
                    f"{urls[0].rsplit('/', 1)[-1]}")
        return urls

    async def _descargar(self, url: str, destino: str, limite: float) -> int:
        """Baja el ZIP en streaming a `destino` (HTTP/1.1). Un reintento si hay tiempo."""
        timeout = httpx.Timeout(connect=15.0, read=45.0, write=30.0, pool=15.0)
        ultimo: Optional[Exception] = None
        for intento in (1, 2):
            try:
                async with httpx.AsyncClient(http2=False, timeout=timeout, follow_redirects=True,
                                             headers={"User-Agent": USER_AGENT}) as cli:
                    async with cli.stream("GET", url) as r:
                        if r.status_code != 200:
                            raise ScraperError(f"HTTP {r.status_code}")
                        total = 0
                        with open(destino, "wb") as fh:
                            async for chunk in r.aiter_bytes(1 << 20):
                                fh.write(chunk)
                                total += len(chunk)
                                if time.monotonic() > limite:
                                    raise ScraperError(f"descarga cortada por tiempo "
                                                       f"({total / 1e6:.0f} MB bajados)")
                        return total
            except (httpx.HTTPError, ScraperError) as e:
                ultimo = e
                if "por tiempo" in str(e) or intento == 2 or limite - time.monotonic() < 60:
                    break
                log.warning(f"[SEPA] descarga falló ({type(e).__name__}: {e}); reintento en 5 s")
                await asyncio.sleep(5)
        raise ScraperError(f"no se pudo bajar: {type(ultimo).__name__}: {ultimo}")

    async def relevar(self) -> list[PrecioRelevado]:
        t0 = time.monotonic()
        fin = t0 + self.presupuesto_s

        local = os.environ.get("SEPA_ZIP_LOCAL")
        if local:
            log.info(f"[SEPA] usando ZIP local {local}")
            precios, stats = await asyncio.to_thread(procesar_zip_sepa, local)
            return self._cerrar(precios, stats, local, t0)

        urls = await self._resolver_zip_urls()
        errores = []
        for url in urls[:MAX_ZIPS]:
            archivo = url.rsplit("/", 1)[-1]
            restante = fin - time.monotonic()
            if restante < 60:
                errores.append(f"{archivo}: sin tiempo ({restante:.0f}s)")
                break
            fd, tmp = tempfile.mkstemp(prefix="sepa_", suffix=".zip")
            os.close(fd)
            try:
                t1 = time.monotonic()
                log.info(f"[SEPA] descargando {archivo} ...")
                # Dejar ~25 s para procesar dentro del presupuesto.
                tam = await asyncio.wait_for(self._descargar(url, tmp, fin - 25),
                                             timeout=max(10.0, fin - 20 - time.monotonic()))
                log.info(f"[SEPA] {archivo}: {tam / 1e6:.0f} MB en {time.monotonic() - t1:.0f}s; procesando")
                precios, stats = await asyncio.to_thread(procesar_zip_sepa, tmp)
                if precios:
                    return self._cerrar(precios, stats, archivo, t0)
                errores.append(f"{archivo}: 0 cortes ({dict(stats)})")
            except Exception as e:
                errores.append(f"{archivo}: {type(e).__name__}: {e}")
                log.warning(f"[SEPA] {archivo} falló ({type(e).__name__}: {e})")
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        raise ScraperError("SEPA: no pude bajar/procesar ningún ZIP en "
                           f"{time.monotonic() - t0:.0f}s. " + " | ".join(errores))

    def _cerrar(self, precios, stats, archivo, t0) -> list[PrecioRelevado]:
        por_cadena = Counter(p.carniceria for p in precios)
        log.info(f"[SEPA] {archivo}: {len(precios)} cortes de {len(por_cadena)} cadenas "
                 f"({dict(por_cadena)}) en {time.monotonic() - t0:.0f}s · "
                 f"filas={stats['filas']:,} sin_kg={stats['sin_kg']} fuera_rango={stats['fuera_rango']}")
        if not precios:
            raise ScraperError(f"SEPA: {archivo} no dio cortes vacunos ({dict(stats)})")
        return precios
