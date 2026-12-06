"""
Resumen de precios por el bot de cartera-app (hoy sale por Telegram).

06/12/2026 — lo que se manda cada mañana es UNA imagen con lo que cambió
(cambios de ±5 % o más contra el relevamiento anterior, hasta 10 filas, y dónde
queda EQ Carnes en esos cortes) con una leyenda corta. Si nada se movió 5 %,
no se manda nada. La lista completa (construir_resumen) queda solo para
`--texto`: los precios completos siguen en latest.json / PDF / panel.

El envío va al endpoint del bot:
    POST https://cartera-app.vercel.app/api/whatsapp/send
    Authorization: Bearer <WHATSAPP_SEND_KEY>

La clave se lee de la env var WHATSAPP_SEND_KEY (en GitHub Actions viene
de Secrets; local, del .env o del .env.local de cartera-app como fallback).

La imagen viaja como URL pública: se sube al bucket `reportes` de Midia con
SUPABASE_URL + SUPABASE_SERVICE_KEY (los mismos secrets que usa subir_snapshot.py).

Uso suelto:
    python wa_resumen.py                  # arma la imagen de lo que cambió y la manda
    python wa_resumen.py --dry [ruta.png] # arma la imagen y muestra la leyenda, no manda
    python wa_resumen.py --texto          # imprime la lista completa de antes (no manda)
"""
import logging
import os
import sqlite3
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import httpx

from normalizador import corte_pretty, SECCION
from storage import DB_PATH

log = logging.getLogger(__name__)

WA_ENDPOINT = "https://cartera-app.vercel.app/api/whatsapp/send"

# Fuentes con locales en Córdoba: se marcan con 📍 en el resumen
CORDOBA = {"Cordiez", "En Carne Propia", "La Anónima Córdoba", "Super MaMi", "Carnelandia", "La Cabaña", "Secretos de Campo"}

SECCIONES_ORDEN = [
    ("trasero_noble", "🥩 TRASERO NOBLE"),
    ("trasero_rueda", "🍖 TRASERO RUEDA"),
    ("asado_costillar", "🔥 ASADO / COSTILLAR"),
    ("cuarto_delantero", "💪 CUARTO DELANTERO"),
    ("picadas", "🥓 PICADAS"),
]


def _wa_key() -> str | None:
    key = os.getenv("WHATSAPP_SEND_KEY")
    if key:
        return key
    # Fallback local: leer del .env.local de cartera-app
    env_local = Path.home() / "Downloads" / "cartera-app" / ".env.local"
    if env_local.exists():
        for line in env_local.read_text().splitlines():
            if line.startswith("WHATSAPP_SEND_KEY="):
                return line.split("=", 1)[1].strip()
    return None


def _fmt(v: float) -> str:
    return f"${v:,.0f}".replace(",", ".")


def construir_resumen() -> str:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    rows = con.execute("""
        SELECT corte_normalizado, carniceria, AVG(precio_kg) p
        FROM precios
        WHERE fecha = (SELECT MAX(fecha) FROM precios)
          AND segmento NOT IN ('benchmark', 'propio_mayorista')
        GROUP BY corte_normalizado, carniceria
    """).fetchall()
    # Lista mayorista propia: referencia, no compite con precios al público
    mayorista = {r["corte_normalizado"]: r["p"] for r in con.execute("""
        SELECT corte_normalizado, AVG(precio_kg) p FROM precios
        WHERE fecha = (SELECT MAX(fecha) FROM precios) AND segmento='propio_mayorista'
        GROUP BY corte_normalizado
    """)}
    bench = {r["corte_normalizado"]: r["p"] for r in con.execute("""
        SELECT corte_normalizado, AVG(precio_kg) p FROM precios
        WHERE fecha = (SELECT MAX(fecha) FROM precios) AND segmento='benchmark'
        GROUP BY corte_normalizado
    """)}
    fecha = con.execute("SELECT MAX(fecha) FROM precios").fetchone()[0]
    con.close()

    if not rows:
        return ""

    por_corte: dict[str, dict[str, float]] = defaultdict(dict)
    for r in rows:
        por_corte[r["corte_normalizado"]][r["carniceria"]] = r["p"]

    n_cadenas = len({r["carniceria"] for r in rows})
    out = (f"🥩 *RELEVAMIENTO DE CARNES — {fecha}*\n"
           f"{len(rows)} precios · {n_cadenas} cadenas · {len(por_corte)} cortes\n")

    for sec_key, sec_titulo in SECCIONES_ORDEN:
        cortes_sec = sorted(c for c in por_corte if SECCION.get(c) == sec_key)
        if not cortes_sec:
            continue
        out += f"\n{sec_titulo}\n"
        for corte in cortes_sec:
            precios = por_corte[corte]
            barato = min(precios, key=precios.get)
            out += f"\n*{corte_pretty(corte)}*\n"
            for carn, p in sorted(precios.items(), key=lambda x: x[1]):
                marca = " 🏆" if carn == barato else ""
                cba = " 📍" if carn in CORDOBA else ""
                out += f"  {carn}{cba}: {_fmt(p)}{marca}\n"
            if corte in mayorista:
                out += f"  _EQ mayorista: {_fmt(mayorista[corte])}_\n"
            if corte in bench:
                out += f"  _INDEC ref: {_fmt(bench[corte])}_\n"

    out += "\n_Dashboard: relevador-carnes.streamlit.app_"
    return out


def enviar_whatsapp(texto: str) -> bool:
    key = _wa_key()
    if not key:
        log.warning("📱 WhatsApp omitido: WHATSAPP_SEND_KEY no configurada")
        return False
    try:
        r = httpx.post(
            WA_ENDPOINT,
            headers={"Authorization": f"Bearer {key}"},
            json={"text": texto},
            timeout=30,
        )
        r.raise_for_status()
        log.info("📱 Resumen enviado al WhatsApp")
        return True
    except Exception as e:
        log.error(f"📱 Falló envío WhatsApp: {e}")
        return False


WA_MAX_CHARS = 3800   # WhatsApp corta en 4096; margen para el "(1/2)"


def partir_mensajes(texto: str) -> list[str]:
    """Parte en mensajes ≤ WA_MAX_CHARS cortando entre cortes (bloques \\n\\n)."""
    bloques = texto.split("\n\n")
    partes, actual = [], ""
    for b in bloques:
        candidato = f"{actual}\n\n{b}" if actual else b
        if len(candidato) > WA_MAX_CHARS and actual:
            partes.append(actual)
            actual = b
        else:
            actual = candidato
    if actual:
        partes.append(actual)
    if len(partes) > 1:
        partes = [f"{p}\n\n_({i}/{len(partes)})_" for i, p in enumerate(partes, 1)]
    return partes


def enviar_resumen_whatsapp() -> bool:
    texto = construir_resumen()
    if not texto:
        log.warning("Sin datos para el resumen de WhatsApp")
        return False
    return all(enviar_whatsapp(p) for p in partir_mensajes(texto))

# ─── 06/12/2026: imagen de lo que cambió (reemplaza al texto largo) ─────────

UMBRAL_PCT = 5.0      # aprobado por Carlos: solo cambios de ±5 % o más
MAX_FILAS = 10        # hasta 10 filas en la imagen
TOPE_PCT = 60.0       # un salto mayor a esto casi seguro es un error de carga: no se muestra
NO_COMPITEN = ("benchmark", "propio", "propio_mayorista")   # ni INDEC/IPCVA ni las listas de EQ
SEG_EQ = "propio"     # EQ Minorista: el precio de EQ al público


def _fecha_corta(f: str) -> str:
    try:
        return datetime.strptime(str(f)[:10], "%Y-%m-%d").strftime("%d/%m")
    except ValueError:
        return str(f)


def _pct_txt(pct: float) -> str:
    return f"{pct:+.1f}".replace(".", ",") + " %"


def cambios_del_dia(umbral_pct: float = UMBRAL_PCT, db_path=None) -> dict:
    """
    Compara el último relevamiento contra el anterior y devuelve
    {fecha, fecha_ant, cambios: [...]} con los pares carnicería-corte que se
    movieron ±umbral_pct o más, ordenados por tamaño del cambio.

    Solo entran productos relevados LOS DOS días en la misma carnicería (se
    cruzan por corte_original): si una cadena sumó o perdió un producto, eso no
    cuenta como cambio de precio.
    """
    # Mismo freno que alertas.py: la corrida que cruza el arreglo de scrapers solo
    # compara las fuentes cuyo método no cambió (si no, salen saltos falsos).
    from alertas import ULTIMA_FECHA_METODO_VIEJO, SIN_CAMBIO_DE_METODO

    con = sqlite3.connect(db_path or DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        fechas = [r[0] for r in con.execute(
            "SELECT DISTINCT fecha FROM precios ORDER BY fecha DESC LIMIT 2")]
        if len(fechas) < 2:
            return {"fecha": fechas[0] if fechas else None, "fecha_ant": None, "cambios": []}
        hoy, ant = fechas
        marcas = ",".join("?" * len(NO_COMPITEN))
        pares = con.execute(f"""
            SELECT h.carniceria, h.corte_normalizado AS corte,
                   a.precio_kg AS p_ant, h.precio_kg AS p_hoy
            FROM precios h
            JOIN precios a ON a.fecha = ? AND a.carniceria = h.carniceria
                          AND a.corte_original = h.corte_original
                          AND a.corte_normalizado = h.corte_normalizado
            WHERE h.fecha = ? AND h.segmento NOT IN ({marcas})
              AND a.precio_kg > 0 AND h.precio_kg > 0
        """, (ant, hoy, *NO_COMPITEN)).fetchall()
        # Precios de hoy por corte, para ubicar a EQ frente a la competencia
        hoy_rows = con.execute("""
            SELECT corte_normalizado AS corte, carniceria, segmento, AVG(precio_kg) AS p
            FROM precios WHERE fecha = ? AND segmento NOT IN ('benchmark', 'propio_mayorista')
            GROUP BY corte_normalizado, carniceria, segmento
        """, (hoy,)).fetchall()
    finally:
        con.close()

    cruza_cambio = str(ant)[:10] <= ULTIMA_FECHA_METODO_VIEJO < str(hoy)[:10]
    competencia: dict[str, dict[str, float]] = defaultdict(dict)
    eq: dict[str, float] = {}
    for r in hoy_rows:
        if r["segmento"] == SEG_EQ:
            eq[r["corte"]] = r["p"]
        else:
            competencia[r["corte"]][r["carniceria"]] = r["p"]

    # 06/12/2026 (revisión): el tope va PRODUCTO por producto, antes de promediar.
    # Si no, un producto que salta al doble por error de carga (9.999 → 19.998) se
    # diluye en el promedio del corte y aparece como una suba "real" de 10-30 %.
    grupos: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    # El tope es simétrico (por cociente): el mismo error de vuelta es una "baja" a
    # la mitad (−50 %), que con un tope en % solo de subida se colaba.
    tope_x = 1 + TOPE_PCT / 100
    for r in pares:
        if max(r["p_hoy"] / r["p_ant"], r["p_ant"] / r["p_hoy"]) > tope_x:
            continue
        grupos[(r["carniceria"], r["corte"])].append((r["p_ant"], r["p_hoy"]))

    cambios = []
    for (carniceria, corte), ps in grupos.items():
        r = {"carniceria": carniceria, "corte": corte,
             "p_ant": sum(x[0] for x in ps) / len(ps),
             "p_hoy": sum(x[1] for x in ps) / len(ps)}
        if cruza_cambio and r["carniceria"] not in SIN_CAMBIO_DE_METODO:
            continue
        pct = (r["p_hoy"] - r["p_ant"]) / r["p_ant"] * 100
        if abs(pct) < umbral_pct or abs(pct) > TOPE_PCT:
            continue
        comp = competencia.get(r["corte"], {})
        p_eq = eq.get(r["corte"])
        puesto = None
        if p_eq is not None and comp:
            # 1 = el más barato. Solo posición: acá nunca se sugiere tocar el precio.
            puesto = 1 + sum(1 for v in comp.values() if v < p_eq)
        cambios.append({
            "carniceria": r["carniceria"], "corte": r["corte"],
            "p_ant": r["p_ant"], "p_hoy": r["p_hoy"], "pct": pct,
            "competencia": comp, "eq": p_eq, "puesto": puesto, "de": len(comp) + 1,
        })
    cambios.sort(key=lambda c: abs(c["pct"]), reverse=True)
    return {"fecha": hoy, "fecha_ant": ant, "cambios": cambios}


def _posicion_eq(c: dict) -> str:
    if c["eq"] is None:
        return "EQ: sin precio cargado"
    if c["puesto"] is None:
        return f"EQ {_fmt(c['eq'])}"
    if c["puesto"] == 1:
        lugar = "el más barato"
    elif c["puesto"] == c["de"]:
        lugar = "el más caro"
    else:
        lugar = f"{c['puesto']}.º más barato"
    return f"EQ {_fmt(c['eq'])} · {lugar} de {c['de']}"


def construir_leyenda(datos: dict) -> str:
    """Leyenda corta que acompaña a la imagen (el encabezado lo usa el bot para elegir el tema)."""
    cambios = datos["cambios"]
    subas = sum(1 for c in cambios if c["pct"] > 0)
    bajas = len(cambios) - subas
    partes = []
    if subas:
        partes.append(f"{subas} suba{'s' if subas != 1 else ''}")
    if bajas:
        partes.append(f"{bajas} baja{'s' if bajas != 1 else ''}")
    top = cambios[0]
    n = len(cambios)
    que = "precio se movió" if n == 1 else "precios se movieron"
    out = (f"🥩 RELEVAMIENTO DE CARNES — {_fecha_corta(datos['fecha'])}\n"
           f"{n} {que} 5 % o más contra el {_fecha_corta(datos['fecha_ant'])} ({' y '.join(partes)}).\n"
           f"El mayor: {corte_pretty(top['corte'])} en {top['carniceria']}, {_pct_txt(top['pct'])}.")
    if n > MAX_FILAS:
        out += f"\nEn la imagen van los {MAX_FILAS} más grandes."
    out += "\nLa lista completa está en el panel."
    return out


def generar_imagen(datos: dict, destino: Path) -> Path:
    """Dibuja la tabla de lo que cambió (hasta MAX_FILAS filas) y la guarda como PNG."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    filas = datos["cambios"][:MAX_FILAS]
    TINTA, GRIS, LINEA = "#1F2328", "#6B7280", "#E5E7EB"
    SUBE, BAJA = "#C2410C", "#15803D"          # con ▲/▼ al lado: nunca solo color
    C_COMP, C_MOVIO, C_EQ = "#B6BCC6", "#1D4ED8", "#B45309"

    alto_fila, cabeza, pie = 0.62, 1.55, 0.75
    alto = cabeza + pie + alto_fila * len(filas)
    fig = plt.figure(figsize=(10.8, alto), dpi=160)
    fig.patch.set_facecolor("white")
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 10.8)
    ax.set_ylim(0, alto)
    ax.axis("off")

    X_CORTE, X_PRECIO, X_PCT, X_TIRA0, X_TIRA1, X_EQ, X_FIN = 0.3, 2.5, 4.5, 5.95, 7.6, 7.9, 10.5
    pesos = lambda v: _fmt(v).replace("$", r"\$")   # matplotlib toma $…$ como fórmula

    ax.text(X_CORTE, alto - 0.42, "Carnes: lo que cambió hoy", fontsize=17, fontweight="bold",
            color=TINTA, va="center")
    ax.text(X_CORTE, alto - 0.82,
            f"{_fecha_corta(datos['fecha'])} contra {_fecha_corta(datos['fecha_ant'])} · "
            f"cambios de 5 % o más · $ por kilo", fontsize=10.5, color=GRIS, va="center")
    y_cab = alto - 1.28
    for x, t in ((X_CORTE, "Corte y dónde"), (X_PRECIO, "Antes → ahora"), (X_PCT, "Cambio"),
                 (X_TIRA0, "Competencia hoy"), (X_EQ, "EQ Carnes al público")):
        ax.text(x, y_cab, t, fontsize=9, color=GRIS, va="center")
    ax.plot([X_CORTE, X_FIN], [alto - cabeza + 0.05] * 2, color=LINEA, lw=1)

    for i, c in enumerate(filas):
        y = alto - cabeza - alto_fila * (i + 0.5)
        if i:
            ax.plot([X_CORTE, X_FIN], [y + alto_fila / 2] * 2, color=LINEA, lw=0.6)
        ax.text(X_CORTE, y + 0.11, corte_pretty(c["corte"]), fontsize=11.5, fontweight="bold",
                color=TINTA, va="center")
        ax.text(X_CORTE, y - 0.14, c["carniceria"], fontsize=9.5, color=GRIS, va="center")
        ax.text(X_PRECIO, y, f"{pesos(c['p_ant'])} → {pesos(c['p_hoy'])}", fontsize=10.5,
                color=TINTA, va="center")
        sube = c["pct"] > 0
        ax.scatter([X_PCT + 0.08], [y], marker="^" if sube else "v", s=70,
                   color=SUBE if sube else BAJA, zorder=3)
        ax.text(X_PCT + 0.25, y, _pct_txt(c["pct"]), fontsize=11.5, fontweight="bold",
                color=TINTA, va="center")

        # Tira: cada punto es una cadena; azul la que cambió, rombo EQ
        valores = list(c["competencia"].values()) + ([c["eq"]] if c["eq"] is not None else [])
        vmin, vmax = min(valores), max(valores)
        ancho = (vmax - vmin) or 1.0
        pos = lambda v: X_TIRA0 + (v - vmin) / ancho * (X_TIRA1 - X_TIRA0)
        ax.plot([X_TIRA0, X_TIRA1], [y + 0.04] * 2, color=LINEA, lw=2, solid_capstyle="round", zorder=1)
        otros = [v for k, v in c["competencia"].items() if k != c["carniceria"]]
        ax.scatter([pos(v) for v in otros], [y + 0.04] * len(otros), s=42, color=C_COMP,
                   edgecolors="white", linewidths=1, zorder=2)
        ax.scatter([pos(c["p_hoy"])], [y + 0.04], s=62, color=C_MOVIO, edgecolors="white",
                   linewidths=1.2, zorder=3)
        if c["eq"] is not None:
            ax.scatter([pos(c["eq"])], [y + 0.04], s=62, marker="D", color=C_EQ,
                       edgecolors="white", linewidths=1.2, zorder=4)
        ax.text(X_TIRA0, y - 0.19, pesos(vmin), fontsize=7.5, color=GRIS, va="center", ha="left")
        ax.text(X_TIRA1, y - 0.19, pesos(vmax), fontsize=7.5, color=GRIS, va="center", ha="right")
        ax.text(X_EQ, y, _posicion_eq(c).replace("$", r"\$"), fontsize=9.5, color=TINTA, va="center")

    y_pie = 0.42
    ax.plot([X_CORTE, X_FIN], [pie - 0.02] * 2, color=LINEA, lw=1)
    x = X_CORTE
    for marca, color, texto, paso in (("o", C_MOVIO, "la que cambió", 1.45), ("o", C_COMP, "otras cadenas", 1.5),
                                      ("D", C_EQ, "EQ Carnes", 1.3)):
        ax.scatter([x + 0.07], [y_pie], marker=marca, s=48, color=color, zorder=3)
        ax.text(x + 0.22, y_pie, texto, fontsize=9, color=GRIS, va="center")
        x += paso
    ax.text(X_FIN, y_pie, "Solo productos relevados los dos días en la misma carnicería",
            fontsize=8.5, color=GRIS, va="center", ha="right")
    ax.text(X_CORTE, 0.16, "El puesto de EQ va del más barato al más caro, contando a EQ.",
            fontsize=8.5, color=GRIS, va="center")

    destino = Path(destino)
    destino.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(destino, facecolor="white")
    plt.close(fig)
    return destino


def _subir_imagen(png: Path) -> str | None:
    """Sube el PNG al bucket público `reportes` de Midia y devuelve la URL (o None)."""
    url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_KEY", "")
    if not url or not key:
        return None
    # Nombre con fecha y hora: el CDN cachea la URL (igual que wa-img.sh de cartera-app)
    remoto = f"relevador/cambios-{datetime.now():%Y%m%d-%H%M%S}.png"
    try:
        r = httpx.post(
            f"{url}/storage/v1/object/reportes/{remoto}",
            headers={"apikey": key, "Authorization": f"Bearer {key}",
                     "Content-Type": "image/png", "x-upsert": "true"},
            content=png.read_bytes(), timeout=60,
        )
        r.raise_for_status()
        return f"{url}/storage/v1/object/public/reportes/{remoto}"
    except Exception as e:
        log.warning(f"📱 No se pudo subir la imagen: {e}")
        return None


def _enviar_foto_telegram(png: Path, leyenda: str) -> bool:
    """Respaldo: sendPhoto directo con el bot del relevamiento (si el bot de cartera-app no pudo)."""
    import config
    if not config.telegram_configurado():
        return False
    try:
        with open(png, "rb") as f:
            r = httpx.post(
                f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendPhoto",
                data={"chat_id": config.TELEGRAM_CHAT_ID, "caption": leyenda[:1024]},
                files={"photo": (png.name, f, "image/png")}, timeout=60,
            )
        r.raise_for_status()
        log.info("📱 Imagen enviada por Telegram (sendPhoto)")
        return True
    except Exception as e:
        # Nunca loguear la excepción cruda: la URL lleva el token del bot
        log.error(f"📱 Falló sendPhoto de Telegram ({type(e).__name__})")
        return False


def enviar_imagen(png: Path, leyenda: str) -> bool:
    """Manda la imagen con su leyenda por el bot de cartera-app; si no sale, sendPhoto directo."""
    key = _wa_key()
    link = _subir_imagen(png) if key else None
    if key and link:
        try:
            r = httpx.post(
                WA_ENDPOINT,
                headers={"Authorization": f"Bearer {key}"},
                json={"image": link, "text": leyenda, "tema": "carnes"},
                timeout=60,
            )
            r.raise_for_status()
            # 06/12/2026 (revisión): el bot contesta 200 con ok:false cuando la
            # imagen no salió; ahí hay que caer al respaldo, no darla por enviada.
            try:
                entregada = r.json().get("ok") is not False
            except Exception:
                entregada = True
            if entregada:
                log.info("📱 Imagen de cambios enviada al bot")
                return True
            log.error("📱 El bot no pudo entregar la imagen: va por sendPhoto")
        except Exception as e:
            log.error(f"📱 Falló envío de la imagen al bot: {e}")
    return _enviar_foto_telegram(png, leyenda)


def enviar_cambios(umbral_pct: float = UMBRAL_PCT) -> bool:
    """
    Lo que corre cada mañana: UNA imagen con lo que cambió y una leyenda corta.
    Si nada se movió ±umbral_pct, no manda nada (ni imagen ni texto).
    """
    datos = cambios_del_dia(umbral_pct)
    if not datos["cambios"]:
        log.info(f"📱 Nada se movió {umbral_pct:g} % o más: hoy no se manda nada")
        return False
    with tempfile.TemporaryDirectory() as tmp:
        png = generar_imagen(datos, Path(tmp) / f"relevamiento-cambios-{str(datos['fecha'])[:10]}.png")
        return enviar_imagen(png, construir_leyenda(datos))


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if "--texto" in sys.argv:
        for p in partir_mensajes(construir_resumen()):
            print(f"--- mensaje de {len(p)} chars ---\n{p}\n")
    elif "--dry" in sys.argv:
        datos = cambios_del_dia()
        if not datos["cambios"]:
            print("Nada se movió 5 % o más: no se mandaría nada.")
        else:
            resto = [a for a in sys.argv[1:] if not a.startswith("--")]
            destino = Path(resto[0]) if resto else Path(tempfile.gettempdir()) / "relevamiento-cambios.png"
            print(f"Imagen: {generar_imagen(datos, destino)}\n--- leyenda ---\n{construir_leyenda(datos)}")
    else:
        print("✅ Enviado" if enviar_cambios() else "Sin envío (nada cambió 5 % o falló)")
