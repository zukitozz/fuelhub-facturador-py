"""
Pruebas de aplicacion/ciclo_anulaciones.py: cómo se informa a facturador-api la anulación
(estado 3) de una boleta modificada sin nota de crédito. Sin red ni BD real.
"""
import os, sys, logging
from datetime import date, datetime, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
logging.disable(logging.CRITICAL)

import aplicacion.ciclo_anulaciones as ca
from fuelhub_api.cliente import RespuestaAPI

FALLAS = 0
def check(cond, msg):
    global FALLAS
    if not cond: FALLAS += 1
    print(("  OK    " if cond else "  FALLA "), msg)


RUC = "20609785269"
AYER = datetime.combine(date.today() - timedelta(days=1), datetime.min.time())
HOY = datetime.combine(date.today(), datetime.min.time())

FILAS = []
ACTUALIZADAS = []
class FakeBD:
    @staticmethod
    def anulaciones_pendientes(conn):
        return [dict(f) for f in FILAS]
    @staticmethod
    def actualizar_anulacion(conn, anulacion_id, estado, detalle):
        ACTUALIZADAS.append((anulacion_id, estado, detalle))
        for f in FILAS:
            if f["id"] == anulacion_id:
                f["estado"] = estado
        return 1
ca._bd = lambda: FakeBD()
ca._escribir_bd = lambda fn, conn, *a: fn(conn, *a)

POSTS, GETS = [], []
respuesta_post = {"v": None}
respuesta_get = {"v": None}
def _post(ruc, payload, numeracion="", incluir="xml"):
    POSTS.append(payload)
    return respuesta_post["v"]
def _get(ruc, codigo):
    GETS.append(codigo)
    return respuesta_get["v"]
ca.cliente.crear_comprobante = _post
ca.cliente.consultar_comprobante = _get

reloj = [1_000_000.0]
ca._ahora = lambda: reloj[0]


def fila(numero="B001-000010", fecha=AYER, estado="PENDIENTE", id_=1):
    return {"id": id_, "numeracion_comprobante": numero, "estado": estado, "fecha_emision": fecha,
            "gravadas": 8.47, "igv": 1.53, "total": 10.0,
            "tipo_documento": "1", "numero_documento": "12345678", "razon_social": "JUAN PEREZ"}


def reset(*filas):
    FILAS[:] = list(filas); ACTUALIZADAS.clear(); POSTS.clear(); GETS.clear()
    ca._proximo_intento.clear()


print("1. Boleta de hoy: todavía no se manda")
reset(fila(fecha=HOY))
ca.procesar_anulaciones(None, RUC)
check(POSTS == [] and ACTUALIZADAS == [], "no se llama a la API")

print("2. Boleta de ayer, su RC aún no aceptado (409): espera y no insiste cada minuto")
reset(fila())
respuesta_post["v"] = RespuestaAPI(409, {"detail": "todavía no está aceptado"})
ca.procesar_anulaciones(None, RUC)
check(len(POSTS) == 1 and POSTS[0]["anulada"] is True and POSTS[0]["tipo_comprobante"] == "03", "se manda con anulada=true")
check(POSTS[0]["receptor"]["numero_documento"] == "12345678" and POSTS[0]["items"] == [], "payload mínimo con receptor")
check(ACTUALIZADAS == [] and FILAS[0]["estado"] == "PENDIENTE", "sigue PENDIENTE")
ca.procesar_anulaciones(None, RUC)
check(len(POSTS) == 1, "el ciclo siguiente no vuelve a preguntar")
reloj[0] += ca.ESPERA_REINTENTO_SEG + 1

print("3. Ya aceptada en un RC: la API la registra (baja_pendiente) -> ENVIADA")
respuesta_post["v"] = RespuestaAPI(201, {"estado": "baja_pendiente", "des_obse": "pendiente"})
ca.procesar_anulaciones(None, RUC)
check(len(POSTS) == 2 and FILAS[0]["estado"] == "ENVIADA", f"queda ENVIADA ({FILAS[0]['estado']})")

print("4. ENVIADA: se consulta hasta baja_aceptada -> ACEPTADA")
reloj[0] += ca.ESPERA_REINTENTO_SEG + 1
respuesta_get["v"] = RespuestaAPI(200, {"estado": "baja_enviada", "des_obse": "en RC"})
ca.procesar_anulaciones(None, RUC)
check(GETS == ["03-B001-000010"] and FILAS[0]["estado"] == "ENVIADA", "baja_enviada: sigue ENVIADA")
check(len(ACTUALIZADAS) == 1, "no reescribe la fila si no cambió")
reloj[0] += ca.ESPERA_REINTENTO_SEG + 1
respuesta_get["v"] = RespuestaAPI(200, {"estado": "baja_aceptada", "des_obse": "Anulada en RC-1"})
ca.procesar_anulaciones(None, RUC)
check(FILAS[0]["estado"] == "ACEPTADA", "queda ACEPTADA")

print("5. RC de la anulación rechazado: vuelve a PENDIENTE y se manda de nuevo")
reset(fila(estado="ENVIADA"))
respuesta_get["v"] = RespuestaAPI(200, {"estado": "baja_rechazada", "des_obse": "RC rechazado"})
ca.procesar_anulaciones(None, RUC)
check(FILAS[0]["estado"] == "PENDIENTE", "vuelve a PENDIENTE")
respuesta_post["v"] = RespuestaAPI(201, {"estado": "baja_pendiente", "des_obse": "pendiente"})
ca.procesar_anulaciones(None, RUC)
check(len(POSTS) == 1 and FILAS[0]["estado"] == "ENVIADA", "se vuelve a mandar en el mismo ciclo siguiente")

print("6. Fuera de plazo (422): RECHAZADA, requiere intervención")
reset(fila())
respuesta_post["v"] = RespuestaAPI(422, {"detail": "venció el plazo"})
ca.procesar_anulaciones(None, RUC)
check(FILAS[0]["estado"] == "RECHAZADA" and "venció el plazo" in ACTUALIZADAS[-1][2], "queda RECHAZADA con el motivo")

print("7. API caída (sin respuesta): no cambia nada, reintenta el próximo ciclo")
reset(fila())
respuesta_post["v"] = RespuestaAPI(None, None, "timeout")
ca.procesar_anulaciones(None, RUC)
ca.procesar_anulaciones(None, RUC)
check(len(POSTS) == 2 and ACTUALIZADAS == [], "reintenta sin marcar nada")

print("8. Esquema sin la tabla: no hace nada")
class SinTabla(FakeBD):
    @staticmethod
    def anulaciones_pendientes(conn):
        return []
ca._bd = lambda: SinTabla()
reset()
ca.procesar_anulaciones(None, RUC)
check(POSTS == [] and GETS == [], "sin llamadas")

print("\nTODO OK" if FALLAS == 0 else f"\n{FALLAS} FALLA(S)")
sys.exit(1 if FALLAS else 0)
