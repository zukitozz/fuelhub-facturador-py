"""
Lee la BD de la aplicación y la traduce al vocabulario que el resto del daemon
espera: el emisor, el receptor y los ítems de un comprobante, y los comprobantes
por emitir — incluidas las boletas, que ahora van por el mismo camino que
cualquier otro tipo (ver aplicacion/ciclo_generacion.py: facturador-api las
firma pero no las envía solas, las agrupa en el resumen diario por su cuenta).
"""
import logging
import re

from config import EMISOR_RUC_OVERRIDE, MOTIVO_NOTA_POR_DEFECTO, _TIPOS_NOTA, _TIPOS_VALIDOS, _MOTIVOS_NOTA
from dominio.texto import _texto, _codigo, _tipo_sunat
from dominio.montos import _base_e_igv, _desglosar_igv
from dominio.monto_en_letras import numero_a_letras
from dominio.comprobante import _validar_campos_obligatorios
from aplicacion.bd_app import _bd

logger = logging.getLogger(__name__)

# Comprobantes ya reportados como incompletos. Una venta a la que le falta un dato
# se queda así hasta que alguien la corrija, y repetir el aviso en cada ciclo llenaría
# el log de la misma línea cada 60 segundos. Se avisa una vez por corrida: si sigue
# sin resolverse, vuelve a aparecer en el próximo arranque.
_avisados_incompletos: set = set()


def _avisar_incompleto(clave, mensaje: str, *args):
    if clave in _avisados_incompletos:
        return
    _avisados_incompletos.add(clave)
    logger.warning(mensaje, *args)


def obtener_emisor(conn):
    """
    Datos del emisor. La aplicación no tiene tabla de emisores —solo guarda el nombre
    en Configuracion—, así que el RUC sale de EMISOR_RUC en el .env.
    """
    razon = _texto(_bd().emisor(conn))
    if not EMISOR_RUC_OVERRIDE:
        return None
    return {"ruc": EMISOR_RUC_OVERRIDE, "razon_social": razon}


def obtener_receptor(conn, factura_id):
    """
    Receptor del comprobante. Cada esquema lo guarda distinto —uno separa tipo y
    número de documento, otro los deduce del RUC o el DNI—, así que la traducción vive
    en el adaptador y acá llega ya normalizado.
    """
    if not factura_id:
        return {}
    return _bd().receptor(conn, factura_id) or {}


def obtener_items(conn, factura_id):
    """
    Ítems del comprobante, con el desglose de IGV que la aplicación no guarda.

    FacturaItem tiene columnas para el desglose (valor, valorVenta, igvVenta, precio)
    pero la aplicación solo llena nombre, cantidad, precioUnit y total. Cuando faltan
    se calculan desde el precio con IGV incluido; si algún día empieza a llenarlas,
    se respetan las suyas. valor_venta SIEMPRE queda en el dict devuelto, calculado si
    hiciera falta: facturador-api lo exige en el payload (items[].valor_venta).
    """
    filas = _bd().items(conn, factura_id)
    items = []
    for f in filas:
        cantidad = f["dec_cantidad"] or f["cantidad"] or 1
        precio_unit = f["precio"] if f["precio"] is not None else f["precio_unit"]
        valor_unit, valor_venta, igv_venta = _desglosar_igv(precio_unit, cantidad, f["total"])
        items.append({
            "descripcion":     f["descripcion"],
            "codigo_producto": f["codigo_producto"],
            # ZZ = "servicio" en el catálogo 03 de SUNAT. Si el esquema del cliente
            # trae su propia unidad de medida (un grifo factura galones), se respeta.
            "medida":          f.get("medida") or "ZZ",
            "cantidad":        cantidad,
            "valor":           f["valor"]     if f["valor"]     is not None else valor_unit,
            "valor_venta":     valor_venta,
            "igv_venta":       f["igv_venta"] if f["igv_venta"] is not None else igv_venta,
            "precio":          precio_unit,
        })
    return items


# Mismos formatos que src/utils/placa.ts de fuelhub-local: ABC123, A1B234 y AB1234
# (vehículos), 1234AB y 12345A (motos).
_RE_PLACA = re.compile(r"[A-Z][A-Z0-9]{2}[0-9]{3}|[0-9]{4}[A-Z]{2}|[0-9]{5}[A-Z]")


def _placa_valida(valor) -> str:
    """Placa sin separadores y en mayúsculas, o "" si no tiene formato de placa. Hay datos
    antiguos cortados ("AJT-85") o con palabras ("GALONE"): mejor omitirlos que declarar
    a SUNAT una placa equivocada."""
    placa = re.sub(r"[^A-Z0-9]", "", _texto(valor).upper())
    return placa if _RE_PLACA.fullmatch(placa) else ""


def agregar_placas(conn, factura_id, items: list) -> list:
    """
    Agrega "placa" a los ítems que la tengan. Es un dato opcional: si no hay, o si no se
    puede leer (p. ej. una BD sin la columna), el comprobante se envía igual sin ella.

    Una factura de notas de despacho trae la placa de cada vehículo en su ítem; ahí un
    ítem sin placa se queda sin ella, para no atribuirle la de otro. En un despacho
    directo ningún ítem la trae y vale la de la cabecera para todos.
    """
    try:
        placas = _bd().placas(conn, factura_id)
        por_item = placas["items"]
        if not any(por_item):
            por_item = [placas["cabecera"]] * len(items)
        if len(por_item) != len(items):
            return items
        por_item = [_placa_valida(p) for p in por_item]
        return [{**it, "placa": p} if p else it for it, p in zip(items, por_item)]
    except Exception:
        logger.warning("No se pudo leer la placa del comprobante id=%s; se envía sin ella.",
                       factura_id, exc_info=True)
        return items


def agregar_codigos_sunat(conn, factura_id, items: list) -> list:
    """
    Agrega "codigo_sunat" (catálogo 25, UNSPSC de 8 dígitos) a los ítems que lo tengan. Es
    opcional: si no hay, o si no se puede leer (p. ej. una BD sin la columna), el
    comprobante se envía igual sin él.
    """
    try:
        codigos = _bd().codigos_sunat(conn, factura_id)
        if len(codigos) != len(items):
            return items
        return [{**it, "codigo_sunat": c} if re.fullmatch(r"[0-9]{8}", c) else it
                for it, c in zip(items, codigos)]
    except Exception:
        logger.warning("No se pudo leer el código SUNAT del comprobante id=%s; se envía sin él.",
                       factura_id, exc_info=True)
        return items


def _completar_referencia_nota(f: dict) -> dict | None:
    """
    Objeto 'referencia' del payload de facturador-api, solo para notas (07/08).
    None si falta algo —la nota no se emite hasta que se complete, igual que
    siempre—. El código de motivo NO se deduce: es un dato tributario y una nota
    con el motivo equivocado es una declaración incorrecta ante SUNAT.

    La única forma de rellenarlo es que alguien lo declare explícitamente en
    MOTIVO_NOTA_POR_DEFECTO, y eso solo tiene sentido donde la aplicación de
    origen no puede generar más de un tipo de nota (ver el comentario de esa
    constante en config.py).
    """
    tipo_comp = _tipo_sunat(f["tipo_comprobante"] or f.get("tipo_enum"))
    cod_motivo = _codigo(f.get("tipo_nota"))
    tip_afectado = _codigo(f.get("tipo_documento_afectado"))
    num_afectado = _texto(f.get("numeracion_documento_afectado"))

    if not cod_motivo and MOTIVO_NOTA_POR_DEFECTO:
        candidato = _codigo(MOTIVO_NOTA_POR_DEFECTO)
        catalogo = _MOTIVOS_NOTA.get(tipo_comp, {})
        if candidato in catalogo:
            cod_motivo = candidato
            logger.info(
                "Nota %s sin tipo_nota en la BD; se usa MOTIVO_NOTA_POR_DEFECTO=%s (%s).",
                f["numeracion_comprobante"], candidato, catalogo[candidato],
            )
        else:
            logger.error(
                "MOTIVO_NOTA_POR_DEFECTO=%r no es un motivo válido para el tipo %s "
                "(catálogo: %s); se ignora y la nota no se emite.",
                MOTIVO_NOTA_POR_DEFECTO, tipo_comp, ", ".join(sorted(catalogo)) or "ninguno",
            )

    faltantes = [
        nombre for nombre, valor in (
            ("tipo_nota (código de motivo)",        cod_motivo),
            ("tipo_documento_afectado",              tip_afectado),
            ("numeracion_documento_afectado",        num_afectado),
        ) if not valor
    ]
    if faltantes:
        _avisar_incompleto(
            f["id"],
            "Nota %s sin datos obligatorios (%s); no se emite hasta completarlos.",
            f["numeracion_comprobante"] or f["id"], ", ".join(faltantes),
        )
        return None

    catalogo = _MOTIVOS_NOTA.get(tipo_comp, {})
    return {
        "tipo_nota": cod_motivo,
        "tipo_documento_afectado": tip_afectado,
        "numeracion_documento_afectado": num_afectado,
        "motivo_documento_afectado": _texto(f.get("motivo_documento_afectado")) or catalogo.get(cod_motivo, ""),
    }


def obtener_comprobantes_pendientes(conn):
    """
    Comprobantes por emitir, con los nombres de campo que espera el resto del
    daemon — incluidas las boletas (03): a diferencia del SFS local, acá cada
    comprobante se manda individualmente a facturador-api sin importar el tipo;
    es la propia API la que, para una boleta, firma pero no envía sola (queda a
    la espera del resumen diario — ver aplicacion/ciclo_generacion.py).
    """
    filas = _bd().pendientes(conn)
    pendientes = []
    fuera_de_alcance = 0
    for f in filas:
        tipo_comp = _tipo_sunat(f["tipo_comprobante"] or f["tipo_enum"])
        if not tipo_comp:
            _avisar_incompleto(
                f["id"], "Comprobante id=%s sin tipo reconocible; no se emite.", f["id"],
            )
            continue
        if tipo_comp not in _TIPOS_VALIDOS:
            # Fuera de alcance: la tabla de origen guarda en la misma columna
            # otros tipos de documento (guías, liquidaciones, lo que sea) que
            # esta aplicación nunca maneja. Se descarta ANTES de construir el
            # payload — mandarlo sería un rechazo seguro de facturador-api que
            # además quema los 3 reintentos hasta bloquearlo por nada. No es
            # un dato que alguien vaya a corregir, así que no se reporta fila
            # por fila (eso era puro ruido en el log, un WARNING por cada una
            # en cada corrida): se cuenta y se informa una sola vez al final.
            fuera_de_alcance += 1
            continue
        faltantes = _validar_campos_obligatorios(f)
        if faltantes:
            _avisar_incompleto(
                f["id"],
                "Comprobante %s sin datos obligatorios (%s); no se emite hasta completarlos.",
                f["numeracion_comprobante"] or f["id"], ", ".join(faltantes),
            )
            continue
        gravadas, igv = f["gravadas"], f["igv"]
        if gravadas is None or igv is None:
            gravadas, igv = _base_e_igv(f["total"])
        comp = {
            "id":                             f["id"],
            "factura_id":                     f["id"],
            "tipo_comprobante":               tipo_comp,
            "numeracion_comprobante":         f["numeracion_comprobante"],
            "fecha_emision":                  f["fecha_emision"],
            "tipo_moneda":                    f["tipo_moneda"] or "PEN",
            "gravadas":                       gravadas,
            "igv":                            igv,
            "total":                          f["total"],
            "monto_letras": _texto(f["monto_letras"]) or numero_a_letras(f["total"], f["tipo_moneda"] or "PEN"),
            "referencia": None,
        }
        if tipo_comp in _TIPOS_NOTA:
            referencia = _completar_referencia_nota(f)
            if referencia is None:
                continue   # ya se avisó en _completar_referencia_nota
            comp["referencia"] = referencia
        pendientes.append(comp)
    if fuera_de_alcance:
        logger.info(
            "%d comprobante(s) de tipo fuera de alcance (solo se emiten %s); se descartan sin reintento.",
            fuera_de_alcance, ", ".join(sorted(_TIPOS_VALIDOS)),
        )
    return pendientes
