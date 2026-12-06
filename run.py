"""
Orquestador principal del relevamiento (async, paralelo).

Uso:
    python run.py                      # corre todo en paralelo
    python run.py --solo coto          # solo un scraper
    python run.py --no-reportes        # solo releva y guarda
    python run.py --no-notif           # genera reportes pero no notifica
    python run.py --no-graficos        # más rápido
    python run.py --no-alertas         # sin alertas activas
    python run.py --no-ia              # sin análisis IA (Claude)
    python run.py --concurrencia 4     # cuántos scrapers en paralelo (default 6)
    python run.py -v                   # logging detallado
"""
import argparse
import asyncio
import logging
import sys
from datetime import datetime
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# Cadenas masivas / commodity (VTEX)
from scrapers.coto import CotoScraper
from scrapers.carrefour import CarrefourScraper
from scrapers.jumbo import JumboScraper
from scrapers.disco import DiscoScraper
from scrapers.dia import DiaScraper
from scrapers.vea import VeaScraper
from scrapers.changomas import ChangoMasScraper
# from scrapers.diaexpress import DiaExpressScraper  # activar si querés diferenciar
# from scrapers.maxiconsumo import MaxiconsumoScraper  # desactivado 06/12/2026
from scrapers.hiper_libertad import HiperLibertadScraper

# HTML / WooCommerce / custom
from scrapers.la_anonima import LaAnonimaScraper
from scrapers.res import ResScraper
# from scrapers.ganadera_las_heras import GanaderaLasHerasScraper  # dominio inexistente (06/12/2026)
from scrapers.josimar import JosimarScraper
# from scrapers.lo_de_steffano import LoDeSteffanoScraper  # activar con URL real

# SEPA — fuente oficial del gobierno (cubre ~50 cadenas en una corrida)
from scrapers.sepa import SepaScraper

# HTML scrapers (respaldo cuando la API VTEX devuelve 0)
from scrapers.carrefour_html import CarrefourHtmlScraper
from scrapers.jumbo_html import JumboHtmlScraper
from scrapers.dia_html import DiaHtmlScraper

# VTEX intelligent-search (API nueva — la vieja devolvía 0). Cubre 20+ cortes c/u.
from scrapers.vea_is import VeaIsScraper
from scrapers.disco_is import DiscoIsScraper
from scrapers.changomas_is import ChangoMasIsScraper
from scrapers.jumbo_is import JumboIsScraper

# Carnicerías premium con $/kg explícito
from scrapers.el_origen import ElOrigenScraper
# from scrapers.beef_club import BeefClubScraper  # web vacía desde el 23/10/2026
from scrapers.justino import JustinoScraper

# Córdoba
from scrapers.en_carne_propia import EnCarnePropiaScraper
from scrapers.cordiez import CordiezScraper
# from scrapers.la_senalada import LaSenaladaScraper  # 404 desde el 13/10/2026

# Precios propios (Supabase Midia)
from scrapers.eq_carnes import EqCarnesScraper
from scrapers.super_mami import SuperMamiScraper
from scrapers.pedix_cordoba import CarnelandiaScraper, LaCabanaScraper, SecretosDeCampoScraper

# Benchmark
from scrapers.ipcva import IpcvaScraper

from storage import guardar, registrar_corrida
from reporte import generar_todos
from graficos import generar_graficos
from notificaciones import notificar_todo
from alertas import detectar_y_notificar_alertas


SCRAPERS = {
    # 06/12/2026: arreglo de fuentes. Ojo: --todos (lo que corre Actions) corre TODO este dict e ignora
    # SCRAPERS_DEFAULT; para que algo no corra en Actions hay que sacarlo de acá.

    # ─── Fuente oficial: SEPA (~50 cadenas). Desde Actions el ZIP a veces da 403: ese día falla solo ───
    "sepa":         SepaScraper,

    # ─── VTEX intelligent-search: $/kg = Price (sin dividir por unitMultiplier), solo con stock ───
    "vea":          VeaIsScraper,
    "disco":        DiscoIsScraper,
    "changomas":    ChangoMasIsScraper,
    "jumbo":        JumboIsScraper,
    "carrefour":    CarrefourScraper,
    "dia":          DiaScraper,
    "josimar":      JosimarScraper,          # VTEX IO (no es WooCommerce)

    # ─── Otras cadenas ───
    "coto":         CotoScraper,             # Endeca JSON de cotodigital
    "la_anonima":   LaAnonimaScraper,        # sucursal fija (Comodoro)
    "hiper_libertad": HiperLibertadScraper,  # hoy «La Anónima Córdoba» (ex Hiper Libertad, sucursal 178)

    # ─── Carnicerías / premium ───
    "res":          ResScraper,
    "el_origen":    ElOrigenScraper,
    "justino":      JustinoScraper,
    "en_carne_propia": EnCarnePropiaScraper,
    "cordiez":      CordiezScraper,

    # ─── Córdoba (06/12/2026): supermercado regional y carnicerías con catálogo en Pedix ───
    "super_mami":   SuperMamiScraper,
    "carnelandia":  CarnelandiaScraper,
    "la_cabana":    LaCabanaScraper,
    "secretos_de_campo": SecretosDeCampoScraper,

    # ─── Precios propios ───
    "eq":           EqCarnesScraper,

    # ─── Benchmark ───
    "ipcva":        IpcvaScraper,

    # ─── Fuera de la corrida (archivos guardados, por si vuelven) ───
    # "carrefour_html" / "dia_html" / "jumbo_html": respaldo HTML; con --todos duplicaban a carrefour/dia/jumbo
    #     con el mismo nombre y pisaban la fila de corridas.
    # "beef_club": la web responde vacía desde el 23/10. "la_senalada": 404 desde el 13/10.
    # "las_heras": el dominio no existe. "maxiconsumo": no vende carne online / 404.
}

# Subset por defecto (run.py sin flags): los que devuelven datos hoy.
SCRAPERS_DEFAULT = [
    "sepa",
    "vea", "disco", "changomas", "jumbo", "carrefour", "dia", "josimar",
    "coto", "la_anonima", "hiper_libertad",
    "res", "el_origen", "justino",
    "en_carne_propia", "cordiez",
    "super_mami", "carnelandia", "la_cabana", "secretos_de_campo",
    "eq", "ipcva",
]


def configurar_logging(verboso: bool):
    nivel = logging.DEBUG if verboso else logging.INFO
    logging.basicConfig(
        level=nivel,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("matplotlib").setLevel(logging.WARNING)


def sanear_precios(precios):
    """
    Descarta precios que no son $/kg plausibles.

    Problema: los supermercados reportan a veces el precio de la bandeja
    (~100 g) o de la pieza entera envasada como si fuera por kg. Un
    "Osobuco X Kg $1.370" o un "Matambre $168.744" ensucian el comparativo.

    Reglas (solo para supers — commodity/intermedio/mayorista; las fuentes
    curadas EQ/RES/INDEC están exentas):
      1. Piso absoluto: < $6.000/kg no es carne vacuna hoy.
      2. Banda por corte: fuera de [0.35x, 2.2x] de la mediana del corte
         (mediana calculada solo con precios de supers, ≥4 muestras).
    """
    from collections import defaultdict
    from statistics import median

    SEGMENTOS_CURADOS = {"premium", "propio", "propio_mayorista", "benchmark"}
    PISO_ABS = 6000

    por_corte = defaultdict(list)
    for p in precios:
        if p.segmento not in SEGMENTOS_CURADOS and p.precio_kg >= PISO_ABS:
            por_corte[p.corte_normalizado].append(p.precio_kg)
    medianas = {c: median(v) for c, v in por_corte.items() if len(v) >= 4}

    ok, descartados = [], []
    for p in precios:
        if p.segmento in SEGMENTOS_CURADOS:
            ok.append(p)
            continue
        m = medianas.get(p.corte_normalizado)
        if p.precio_kg < PISO_ABS or (m and not (0.35 * m <= p.precio_kg <= 2.2 * m)):
            descartados.append(p)
        else:
            ok.append(p)
    return ok, descartados


async def correr_scraper(ScraperCls, sem: asyncio.Semaphore, log: logging.Logger):
    """Corre un scraper bajo el semáforo global de concurrencia."""
    async with sem:
        log.info(f"▶  {ScraperCls.nombre} ...")
        async with ScraperCls() as scraper:
            res = await scraper.correr()
        if res.ok:
            marca = "⚠️  sospechoso" if res.sospechoso else "✓"
            log.info(f"{marca} {res.nombre}: {len(res.precios)} cortes en {res.duracion_s}s")
        else:
            log.error(f"✗ {res.nombre}: {res.error}")
        return res


async def main_async(args):
    log = logging.getLogger("run")
    log.info("=" * 60)
    log.info(f"Inicio relevamiento — {datetime.now():%Y-%m-%d %H:%M:%S}")
    log.info("=" * 60)

    if args.solo:
        a_correr = [SCRAPERS[args.solo]]
    elif args.todos:
        a_correr = list(SCRAPERS.values())
    else:
        a_correr = [SCRAPERS[k] for k in SCRAPERS_DEFAULT]

    sem = asyncio.Semaphore(args.concurrencia)
    tareas = [correr_scraper(cls, sem, log) for cls in a_correr]
    resultados = await asyncio.gather(*tareas)

    todos_precios = []
    fallidos = []
    sospechosos = []
    ahora = datetime.now()

    for res in resultados:
        registrar_corrida(ahora, res.nombre, len(res.precios),
                          res.duracion_s, res.error, res.sospechoso)
        if res.ok:
            todos_precios.extend(res.precios)
            if res.sospechoso:
                sospechosos.append((res.nombre, len(res.precios)))
        else:
            fallidos.append((res.nombre, res.error))

    if not todos_precios:
        log.error("⚠️  Ningún scraper devolvió datos. Revisá la configuración.")
        sys.exit(1)

    todos_precios, descartados = sanear_precios(todos_precios)
    if descartados:
        log.info(f"🧹 Saneo: {len(descartados)} precios descartados por no ser $/kg plausible")
        for p in descartados[:8]:
            log.debug(f"   descartado ${p.precio_kg:,.0f} {p.carniceria} «{p.corte_original[:50]}»")

    log.info(f"📦 Guardando {len(todos_precios)} precios en BD...")
    guardar(todos_precios)

    if args.no_reportes:
        log.info("✅ Listo (sin reportes).")
        return

    paths_graficos = {}
    if not args.no_graficos:
        log.info("📈 Generando gráficos de tendencia...")
        graficos_dir = (Path(__file__).parent / "reports"
                        / f"graficos_{datetime.now():%Y-%m-%d_%H%M}")
        paths_graficos = generar_graficos(graficos_dir)
        log.info(f"   {len(paths_graficos)} gráficos generados")

    log.info("📄 Generando reportes md / xlsx / pdf...")
    paths = generar_todos(fallidos, paths_graficos=paths_graficos,
                          sospechosos=sospechosos)
    log.info(f"   md:   {paths['md']}")
    log.info(f"   xlsx: {paths['xlsx']}")
    log.info(f"   pdf:  {paths['pdf']}")

    if not args.no_alertas:
        log.info("🚨 Detectando alertas (variaciones >5%)...")
        # 06/12/2026: sin Telegram; las mismas variaciones van en la imagen de abajo (un solo mensaje)
        detectar_y_notificar_alertas(umbral_pct=5.0, telegram=False)

    if not args.no_notif:
        try:
            # 06/12/2026: en vez del texto largo va UNA imagen con lo que cambió ±5 % (y dónde
            # queda EQ). Si nada se movió, no se manda nada. Lo completo sigue en latest.json / PDF.
            from wa_resumen import enviar_cambios
            log.info("📱 Enviando la imagen de lo que cambió...")
            enviar_cambios(umbral_pct=5.0)
        except Exception as e:
            log.warning(f"📱 Imagen de cambios falló (sigo sin ella): {e}")

    analisis_ia = None
    if not args.no_ia:
        try:
            from analisis_ia import analizar_precios
            log.info("🤖 Generando análisis IA con Claude...")
            analisis_ia = analizar_precios(dias=30)
            ia_path = Path(__file__).parent / "reports" / f"analisis_ia_{datetime.now():%Y-%m-%d}.md"
            ia_path.write_text(analisis_ia, encoding="utf-8")
            log.info(f"   {ia_path}")
        except Exception as e:
            log.warning(f"⚠️  Análisis IA falló (sigo sin él): {e}")

    if not args.no_notif:
        log.info("─" * 60)
        # 06/12/2026: sin el resumen de texto por Telegram (sería un segundo resumen); el análisis sigue igual
        notificar_todo(paths, paths_graficos, analisis_ia=analisis_ia, resumen_telegram=False)

    if fallidos:
        log.warning(f"⚠️  {len(fallidos)} scraper(s) fallaron:")
        for nombre, err in fallidos:
            log.warning(f"     - {nombre}: {err}")
    if sospechosos:
        log.warning(f"⚠️  {len(sospechosos)} scraper(s) sospechosos (pocos cortes):")
        for nombre, n in sospechosos:
            log.warning(f"     - {nombre}: solo {n} cortes")

    # Exportar snapshot a data/latest.json (consumido por Midia desde GitHub raw)
    try:
        log.info("📤 Exportando latest.json...")
        from export_latest import main as export_main
        export_main()
    except Exception as e:
        log.warning(f"⚠️  Export latest.json falló (sigo): {e}")

    # Subir snapshot a Supabase (lo consume el panel de Carlos en vivo)
    try:
        log.info("☁️  Subiendo snapshot a Supabase...")
        from subir_snapshot import main as subir_main
        subir_main()
    except Exception as e:
        log.warning(f"⚠️  Subida a Supabase falló (sigo): {e}")

    log.info("✅ Listo.")


def main():
    parser = argparse.ArgumentParser(description="Relevador de precios de carne")
    parser.add_argument("--solo", choices=list(SCRAPERS.keys()),
                        help="Correr un solo scraper")
    parser.add_argument("--todos", action="store_true",
                        help=f"Correr TODOS los scrapers (default: solo {SCRAPERS_DEFAULT})")
    parser.add_argument("--no-reportes", action="store_true")
    parser.add_argument("--no-notif", action="store_true")
    parser.add_argument("--no-graficos", action="store_true")
    parser.add_argument("--no-alertas", action="store_true")
    parser.add_argument("--no-ia", action="store_true",
                        help="Saltar el análisis IA (Claude API)")
    parser.add_argument("--concurrencia", type=int, default=6,
                        help="Cantidad de scrapers en paralelo (default 6)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    configurar_logging(args.verbose)
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
