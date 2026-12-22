"""La placa se agrega por ítem en facturas, y no poder leerla nunca frena el envío."""
import os, sys, logging
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
logging.disable(logging.CRITICAL)

import datetime
import aplicacion.lecturas as lec
import aplicacion.ciclo_generacion as cg


def probar(cabecera, por_item, n=None):
    class BD:
        @staticmethod
        def placas(conn, fid):
            return {"cabecera": cabecera, "items": por_item}
    lec._bd = lambda: BD
    items = [{"descripcion": str(i)} for i in range(len(por_item) if n is None else n)]
    return [it.get("placa") for it in lec.agregar_placas(None, 1, items)]


assert probar("AMY888", [""]) == ["AMY888"]                      # despacho directo
assert probar("AMY888", ["", ""]) == ["AMY888", "AMY888"]
assert probar("X1X111", ["V8C932", "", "AMY888"]) == ["V8C932", None, "AMY888"]   # notas
assert probar("v8c-932", [""]) == ["V8C932"] and probar("1234-AB", [""]) == ["1234AB"]
for mala in ("AJT-85", "GALONE", "MAQUINA", "420", "V8C932/AMY888"):
    assert probar(mala, [""]) == [None], mala
assert probar("AMY888", ["GALONE", "V8C932"]) == [None, "V8C932"]
assert probar("", [""]) == [None]                                # sin placa
assert probar("", ["V8C932"], n=2) == [None, None]               # no calzan: sin placa


class BDRota:
    @staticmethod
    def placas(conn, fid):
        raise RuntimeError("Invalid column name 'placa'")
lec._bd = lambda: BDRota
assert lec.agregar_placas(None, 1, [{"descripcion": "A"}]) == [{"descripcion": "A"}]

# Payload completo: solo la factura lleva placa
class BD:
    @staticmethod
    def placas(conn, fid):
        return {"cabecera": "V8C932", "items": [""]}
lec._bd = lambda: BD
cg.obtener_receptor = lambda conn, fid: {}
cg.obtener_items = lambda conn, fid: [{"descripcion": "DIESEL"}]
for tipo, espera in (("01", "V8C932"), ("03", None), ("07", None)):
    comp = {"factura_id": 1, "tipo_comprobante": tipo, "numeracion_comprobante": "F003-000001",
            "fecha_emision": datetime.datetime(2026, 12, 21), "total": 1, "gravadas": 1, "igv": 0,
            "tipo_moneda": "PEN", "monto_letras": "UNO", "referencia": None}
    assert cg._armar_payload(None, comp)["items"][0].get("placa") == espera, tipo

print("TODO OK")
