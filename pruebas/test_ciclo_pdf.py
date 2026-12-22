"""
Pruebas de aplicacion/ciclo_pdf.py: el buzón temporal de PDF (pdf_bytes se
vacía recién tras confirmar la subida, idempotencia si otra corrida ya cerró
la fila, el lote no intenta más de PDF_LOTE_CANTIDAD por corrida, y el backoff
de ciclo entero cuando una corrida no logra subir nada habiendo algo para
subir). El filtro de qué tipos llegan acá (solo factura y nota de crédito de
factura) vive en la consulta SQL de fuelhub_core.bd, no en este módulo —no se
puede probar sin una BD real, así que estas pruebas asumen que pendientes_pdf
ya solo devuelve esos tipos. Sin red ni BD real: se reemplazan el cliente HTTP
y el adaptador de fuelhub_core.bd por dobles.
"""
import os, sys, tempfile, logging
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
logging.disable(logging.CRITICAL)

import config
import estado.envio_pdf as envio_pdf
import aplicacion.ciclo_pdf as cp
from fuelhub_api.cliente import RespuestaAPI

TMP = tempfile.mkdtemp()
envio_pdf._ENVIO_PDF_PATH = os.path.join(TMP, "envio_pdf.json")

FALLAS = 0
def check(cond, msg):
    global FALLAS
    if not cond: FALLAS += 1
    print(("  OK    " if cond else "  FALLA "), msg)


def _limpiar_estado():
    if os.path.exists(envio_pdf._ENVIO_PDF_PATH):
        os.remove(envio_pdf._ENVIO_PDF_PATH)


def _fallos_actuales():
    import json as _json
    try:
        with open(envio_pdf._ENVIO_PDF_PATH, encoding="utf-8") as fh:
            return _json.load(fh).get("fallos_ciclo_consecutivos", 0)
    except FileNotFoundError:
        return 0


def _fila(numeracion="F001-000001", tipo="01", pdf=b"PDF", xml="<xml/>"):
    return {
        "id": hash(numeracion) % 10_000, "numeracion_comprobante": numeracion,
        "tipo_comprobante": tipo, "xml_envio": xml, "fecha_emision": "2026-11-14",
        "pdf_bytes": pdf, "numero_documento_receptor": "0",
    }


# --- dobles comunes ----------------------------------------------------------
class _FakeConn:
    def close(self): pass
cp.conectar_bd = lambda: _FakeConn()
cp.repositorio.motor_de = lambda url: "sqlserver"
cp.codigo_estacion = lambda conn: "ESTACION"
cp.FUELHUB_CORE_CLIENT_ID = "id"
cp.FUELHUB_CORE_CLIENT_SECRET = "secret"
cp.time.sleep = lambda seg: None  # el backoff no debe demorar la prueba
cp.consultar_comprobante = lambda ruc, codigo: RespuestaAPI(200, {"cdr": "<cdr/>"})

MARCADOS = []
def _marcar_ok(conn, comprobante_id):
    MARCADOS.append(comprobante_id)
    return True
cp.marcar_pdf_enviado = _marcar_ok


def reset():
    MARCADOS.clear()
    cp._desde_id = 0
    _limpiar_estado()
    cp.consultar_comprobante = lambda ruc, codigo: RespuestaAPI(200, {"cdr": "<cdr/>"})
    cp.marcar_pdf_enviado = _marcar_ok


# --- caso 1: subida exitosa -> marca, cuenta, limpia el backoff -------------
reset()
cp.pendientes_pdf = lambda conn, lote, desde_id=0: [_fila("F001-000001")]
cp.subir_pdf_comprobante = lambda *a, **k: {"key": "ok"}
cp.ciclo_pdf()
check(MARCADOS == [_fila("F001-000001")["id"]], "se marca pdf_enviado de la fila subida")

# --- caso 2: marcar_pdf_enviado devuelve False (otra corrida ya la cerró) ---
reset()
cp.pendientes_pdf = lambda conn, lote, desde_id=0: [_fila("F001-000002")]
cp.subir_pdf_comprobante = lambda *a, **k: {"key": "ok"}
cp.marcar_pdf_enviado = lambda conn, cid: False
cp.ciclo_pdf()  # no debe tirar excepción ni contarla dos veces
check(True, "marcar_pdf_enviado=False (idempotencia) no rompe el ciclo")

# --- caso 3: nada se pudo subir habiendo algo pendiente -> backoff de ciclo -
reset()
cp.pendientes_pdf = lambda conn, lote, desde_id=0: [_fila("F001-000003")]
cp.subir_pdf_comprobante = lambda *a, **k: None  # FuelHub core rechazó / sin red
cp.ciclo_pdf()
cp.ciclo_pdf()
cp.ciclo_pdf()
check(_fallos_actuales() == 3, f"una corrida que no sube nada cuenta para el backoff de ciclo entero ({_fallos_actuales()})")

# --- caso 4: facturador-api no lo tiene (404) -> se sube sin CDR, y sin XML si
# la base no lo guardó; si es reciente, se espera ----------------------------
import datetime as _dt4
SIN_API = []
cp.subir_pdf_comprobante = lambda *a, **k: SIN_API.append(a) or {"key": "ok"}
cp.consultar_comprobante = None
for dias, sube in ((60, True), (0, False)):
    reset(); SIN_API.clear()
    fecha = (_dt4.date.today() - _dt4.timedelta(days=dias)).isoformat()
    cp.pendientes_pdf = lambda conn, lote, desde_id=0: [{**_fila("F002-000004", xml=None), "fecha_emision": fecha}]
    cp.consultar_comprobante = lambda ruc, codigo: RespuestaAPI(404, None)
    cp.ciclo_pdf()
    check(len(SIN_API) == len(MARCADOS) == int(sube), f"404 de hace {dias} días: {'se sube' if sube else 'se espera'}")
    check(_fallos_actuales() == 0, f"404 de hace {dias} días: no dispara el backoff")
    if sube:
        check(SIN_API[0][3] == b"PDF" and SIN_API[0][6:] == (None, None), "va solo el PDF, sin XML ni CDR")

# --- caso 5: nota de crédito de factura se sube igual que una factura -------
reset()
cp.pendientes_pdf = lambda conn, lote, desde_id=0: [_fila("FC01-000005", tipo="07")]
cp.subir_pdf_comprobante = lambda *a, **k: {"key": "ok"}
cp.ciclo_pdf()
check(MARCADOS == [_fila("FC01-000005", tipo="07")["id"]], "una nota de crédito de factura también se sube")

# --- caso 6: aceptado, sin CDR en el servidor y fuera del plazo -> PDF + XML -
import datetime as _dt
HOY = _dt.date.today()
def _hace(dias): return (HOY - _dt.timedelta(days=dias)).isoformat()
SUBIDOS = []
def _subir(codigo, ruc, numeracion, pdf, doc, fecha, xml=None, cdr=None):
    SUBIDOS.append((numeracion, xml, cdr))
    return {"key": "ok"}
cp.subir_pdf_comprobante = _subir

reset()
cp.pendientes_pdf = lambda conn, lote, desde_id=0: [{**_fila("F001-000006"), "fecha_emision": _hace(cp.PDF_DIAS_ESPERA_CDR)}]
cp.consultar_comprobante = lambda ruc, codigo: RespuestaAPI(200, {"estado": "aceptado", "cdr": None})
cp.ciclo_pdf()
check(SUBIDOS == [("F001-000006", b"<xml/>", None)], "aceptado sin CDR y fuera del plazo: se sube PDF y XML, sin CDR")
check(len(MARCADOS) == 1, "y se marca pdf_enviado")

# --- caso 7: sin CDR pero reciente, o viejo y no aceptado -> espera, sin backoff
for nombre, dias, est in (("reciente", 0, "aceptado"), ("no aceptado", 30, "error")):
    reset(); SUBIDOS.clear()
    cp.pendientes_pdf = lambda conn, lote, desde_id=0: [{**_fila("F001-000007"), "fecha_emision": _hace(dias)}]
    cp.consultar_comprobante = lambda ruc, codigo: RespuestaAPI(200, {"estado": est, "cdr": None})
    cp.ciclo_pdf()
    check(not SUBIDOS and not MARCADOS, f"sin CDR y {nombre}: no se sube")
    check(_fallos_actuales() == 0, f"sin CDR y {nombre}: esperar no dispara el backoff")

# --- caso 8: un lote entero que no se puede subir no tapa a los siguientes ----
reset(); SUBIDOS.clear()
N = cp.PDF_LOTE_CANTIDAD
COLA = [{**_fila(f"F001-{i:06d}"), "id": i} for i in range(1, N + 4)]
cp.pendientes_pdf = lambda conn, lote, desde_id=0: [f for f in COLA if f["id"] > desde_id][:lote]
cp.consultar_comprobante = lambda ruc, codigo: RespuestaAPI(
    200, {"estado": "aceptado", "cdr": "<cdr/>"} if int(codigo[-6:]) > N else {"estado": "error", "cdr": None})
cp.ciclo_pdf()
check(not SUBIDOS, "primera corrida: el lote trabado no sube nada")
cp.ciclo_pdf()
check([s[0] for s in SUBIDOS] == [f["numeracion_comprobante"] for f in COLA[N:]], "segunda corrida: sube lo que venía detrás")
check(cp._desde_id == 0, "al llegar al final vuelve a empezar la cola")

# --- caso 9: facturador-api caído -> cuenta para el backoff ------------------
reset()
cp.pendientes_pdf = lambda conn, lote, desde_id=0: [_fila("F001-000009")]
cp.consultar_comprobante = lambda ruc, codigo: RespuestaAPI(502, None)
cp.ciclo_pdf()
check(_fallos_actuales() == 1, "facturador-api caído dispara el backoff")

# --- caso 10: xml_envio con algo que no es XML (JSON del proveedor anterior) --
reset(); SUBIDOS.clear()
cp.subir_pdf_comprobante = _subir
cp.pendientes_pdf = lambda conn, lote, desde_id=0: [_fila("F001-000010", xml='{"dato": 1}')]
cp.ciclo_pdf()
check(SUBIDOS == [("F001-000010", None, b"<cdr/>")] and len(MARCADOS) == 1, "xml_envio que no es XML: se sube sin él")

if FALLAS:
    print(str(FALLAS) + ' FALLA(S)')
    sys.exit(1)
print('TODO OK')
