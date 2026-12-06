"""
Hiper Libertad (Córdoba) -> hoy es La Anónima Córdoba.

hiperlibertad.com.ar ya no tiene tienda propia: redirige a www.laanonima.com.ar
(la API VTEX vieja daba 403 desde Actions y 404 desde Argentina). Los hiper de
Córdoba capital (Jacinto Ríos, Rivera, Ruta 9 / Sabattini, Lugones) figuran
como sucursales de La Anónima con precios propios, distintos de los de la
Patagonia.

Reusa el scraper de La Anónima eligiendo la sucursal por código postal 5000
(Córdoba capital), igual que lo haría un visitante del sitio.
"""
from .la_anonima import LaAnonimaScraper


class HiperLibertadScraper(LaAnonimaScraper):
    nombre = "La Anónima Córdoba"
    segmento = "commodity"
    codigo_postal = "5000"
    sucursal_fallback = "178"         # Córdoba Jacinto Ríos (ex Hiper Libertad)
