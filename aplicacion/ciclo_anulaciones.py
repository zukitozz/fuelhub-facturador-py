"""
Anulación de boletas modificadas sin nota de crédito (fuelhub-local, tabla
dbo.AnulacionesBoleta): se informan a facturador-api para que el resumen diario las lleve
con estado 3.

SUNAT solo acepta el estado 3 de una boleta que ya recibió, así que el flujo tiene dos
noches (ver README de facturador-api, "Anular una boleta ya declarada"):
  1. Día D: la boleta se emite y se modifica. Va con estado 1 en el RC de D+1 (00:10),
     como cualquier otra: acá no se hace nada ese día.
  2. Día D+1, cuando su RC ya está aceptado: se manda con `anulada: true`. Mientras SUNAT
     no acepte ese RC, la API responde 409 y se reintenta más tarde.
  3. En el RC de D+2 va con estado 3. Se consulta la boleta (GET) hasta que la API
     responda baja_aceptada.

Estados de dbo.AnulacionesBoleta que maneja este módulo:
  PENDIENTE -> falta mandarla (o hay que volver a mandarla: su RC fue rechazado).
  ENVIADA   -> la API la tiene (baja_pendiente / baja_enviada).
  ACEPTADA  -> SUNAT aceptó el RC que la llevó con estado 3. Fin.
  RECHAZADA -> no se puede anular (p.ej. venció el plazo): requiere intervención manual,
               porque la boleta sigue vigente en SUNAT junto al comprobante nuevo.
"""
import logging
import time
from datetime import date, datetime

from aplicacion.bd_app import _bd, _escribir_bd
from dominio.fechas import formatear_fecha_hora
from fuelhub_api import cliente

logger = logging.getLogger(__name__)

PENDIENTE, ENVIADA, ACEPTADA, RECHAZADA = "PENDIENTE", "ENVIADA", "ACEPTADA", "RECHAZADA"

# Cada cuánto se vuelve a preguntar por una misma anulación que todavía no avanza (409 o
# RC a la espera de SUNAT). El ciclo corre cada minuto; preguntar tan seguido solo llena el log.
ESPERA_REINTENTO_SEG = 15 * 60

_proximo_intento: dict[str, float] = {}


def _ahora() -> float:
    return time.time()


def _fecha(valor) -> date | None:
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    try:
        return date.fromisoformat(str(valor)[:10])
    except ValueError:
        return None


def _payload(a: dict) -> dict:
    """Lo mínimo que la API necesita: la línea del estado 3 la copia de la que declaró la
    boleta; estos datos solo se usan si ese archivo ya no está."""
    payload = {
        "numeracion_comprobante": a["numeracion_comprobante"],
        "tipo_comprobante": "03",
        "anulada": True,
        "fecha_emision": formatear_fecha_hora(a["fecha_emision"]).isoformat(),
        "total": a["total"],
        "gravadas": a["gravadas"],
        "igv": a["igv"],
        "items": [],
    }
    if a.get("numero_documento"):
        payload["receptor"] = {
            "tipo_documento": str(a.get("tipo_documento") or "0").strip(),
            "numero_documento": str(a["numero_documento"]).strip(),
            "razon_social": str(a.get("razon_social") or "CLIENTE VARIOS").strip(),
        }
    return payload


_MAX_DETALLE = 500   # AnulacionesBoleta.detalle es NVARCHAR(500)


def _detalle(texto: str) -> str:
    return f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {texto}"[:_MAX_DETALLE]


def _guardar(conn, a: dict, estado: str, texto: str):
    _escribir_bd(_bd().actualizar_anulacion, conn, a["id"], estado, _detalle(texto))


def _segun_estado_api(conn, a: dict, body: dict) -> None:
    """Pasa a la tabla lo que la API dice de la anulación (POST o GET)."""
    numero = a["numeracion_comprobante"]
    estado_api = body.get("estado", "")
    obse = body.get("des_obse") or estado_api
    if estado_api == "baja_aceptada":
        _guardar(conn, a, ACEPTADA, obse)
        _proximo_intento.pop(numero, None)
        logger.info("Boleta %s anulada en SUNAT (estado 3 aceptado).", numero)
    elif estado_api in ("baja_pendiente", "baja_enviada"):
        if a["estado"] != ENVIADA:
            _guardar(conn, a, ENVIADA, obse)
            logger.info("Anulación de la boleta %s registrada en facturador-api.", numero)
        _proximo_intento[numero] = _ahora() + ESPERA_REINTENTO_SEG
    elif estado_api == "baja_rechazada":
        # El RC que la llevaba fue rechazado (o venció sin enviarse): se vuelve a pedir.
        _guardar(conn, a, PENDIENTE, f"La anulación no quedó en SUNAT; se vuelve a pedir: {obse}")
        _proximo_intento.pop(numero, None)
        logger.warning("Anulación de la boleta %s rechazada; se vuelve a pedir: %s", numero, obse)
    else:
        # La API no conoce la anulación (p.ej. responde el estado de la boleta): se manda de nuevo.
        if a["estado"] == ENVIADA:
            _guardar(conn, a, PENDIENTE, f"facturador-api no tiene la anulación ({estado_api}); se vuelve a mandar")
        _proximo_intento[numero] = _ahora() + ESPERA_REINTENTO_SEG


def _mandar(conn, ruc: str, a: dict) -> None:
    numero = a["numeracion_comprobante"]
    resp = cliente.crear_comprobante(ruc, _payload(a), numero, incluir="")
    if resp.status in (200, 201) and resp.body:
        _segun_estado_api(conn, a, resp.body)
        return
    detalle = (resp.body or {}).get("detail") if isinstance(resp.body, dict) else None
    if resp.status == 409:
        # Su resumen todavía no está aceptado: es lo normal las primeras horas del día siguiente.
        logger.info("Anulación de la boleta %s todavía no admitida: %s", numero, detalle)
        _proximo_intento[numero] = _ahora() + ESPERA_REINTENTO_SEG
        return
    if resp.status == 422:
        _guardar(conn, a, RECHAZADA, f"facturador-api no admite la anulación: {detalle or resp.error}")
        _proximo_intento.pop(numero, None)
        logger.error("La boleta %s no se puede anular en SUNAT (requiere intervención): %s",
                     numero, detalle or resp.error)
        return
    # 502, 404, sin respuesta: problema de infraestructura, el próximo ciclo reintenta.
    logger.warning("No se pudo mandar la anulación de la boleta %s (HTTP %s).", numero, resp.status)


def _consultar(conn, ruc: str, a: dict) -> None:
    resp = cliente.consultar_comprobante(ruc, f"03-{a['numeracion_comprobante']}")
    if resp.status == 200 and resp.body:
        _segun_estado_api(conn, a, resp.body)


def procesar_anulaciones(conn, ruc: str) -> None:
    try:
        anulaciones = _bd().anulaciones_pendientes(conn)
    except Exception:
        logger.exception("No se pudieron leer las anulaciones de boletas pendientes")
        return
    hoy = date.today()
    ahora = _ahora()
    for a in anulaciones:
        numero = a["numeracion_comprobante"]
        if _proximo_intento.get(numero, 0) > ahora:
            continue
        try:
            if a["estado"] == PENDIENTE:
                emision = _fecha(a["fecha_emision"])
                # Una boleta de hoy recién entra al resumen de mañana a las 00:10: antes de eso
                # SUNAT no la tiene y la API respondería 409 de todas formas.
                if emision is None or emision >= hoy:
                    continue
                _mandar(conn, ruc, a)
            else:
                _consultar(conn, ruc, a)
        except Exception:
            logger.exception("Error procesando la anulación de la boleta %s", numero)
