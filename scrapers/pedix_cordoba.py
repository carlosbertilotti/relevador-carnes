"""
Carnicerías de Córdoba capital con tienda Pedix (catálogo público con precios).
Toda la lógica está en pedix_base.PedixScraper; acá sólo va cada tienda.

Para sumar otra carnicería Pedix alcanza con una subclase más (nombre + url_tienda).
El directorio público de Pedix lista las de la provincia en
https://tiendas.pedix.app/listados/carniceria.json (provinceSlug == "cordoba").
"""
from .pedix_base import PedixScraper


class CarnelandiaScraper(PedixScraper):
    """Carnelandia — cadena de 9 carnicerías en Córdoba capital (carnelandia.com.ar).
    La tienda Pedix es la de O'Higgins 5450. Lista los cortes de ternera con el
    precio del kilo sin aclararlo ("VACIO $23.480"); la única con presentaciones
    (Molida especial: "1 kilo" $18.500 / "500 gr." $9.250) confirma que el precio
    base es por kg. Por eso precio_kg_por_defecto, con rango estricto 7.000–60.000."""
    nombre = "Carnelandia"
    base_url = "https://pedix.app/carnelandia"
    url_tienda = "https://pedix.app/carnelandia/"
    precio_kg_por_defecto = True


class LaCabanaScraper(PedixScraper):
    """Carnicerías La Cabaña — Córdoba capital (J. M. Bedoya 207, Cofico).
    Cada corte viene con presentaciones: "Vacio x kg" $25.000, "Vacio Entero
    (3,500 kg aproximado)" $87.500, etc. Se toma la de x kg."""
    nombre = "La Cabaña"
    base_url = "https://carnicerias-la-cabana.pedix.app"
    url_tienda = "https://carnicerias-la-cabana.pedix.app/"


class SecretosDeCampoScraper(PedixScraper):
    """Secretos de Campo — carnicería de Av. Colón 1146 (Alberdi), Córdoba capital.
    Nombres "VACIO X KG" y descripciones "PRECIO X KG"; promos "2KG DE FALDA" ÷ 2.
    (Opcional: una tienda sola, sumarla sólo si se quieren más referencias de barrio.)"""
    nombre = "Secretos de Campo"
    base_url = "https://secretos-de-campo.pedix.app"
    url_tienda = "https://secretos-de-campo.pedix.app/"
