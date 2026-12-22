"""El código de producto SUNAT se agrega por ítem en todos los tipos, y no poder leerlo nunca frena el envío."""
import os, sys, logging
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
logging.disable(logging.CRITICAL)

import datetime
import aplicacion.lecturas as lec
import aplicacion.ciclo_generacion as cg


def bd(codigos):
    class BD:
        @staticmethod
        def codigos_sunat(conn, fid):
            if codigos is None:
                raise RuntimeError("Invalid column name 'codigo_sunat'")
            return codigos

        @staticmethod
        def placas(conn, fid):
            return {"cabecera": "V8C932", "items": ["", ""]}
    lec._bd = lambda: BD


def probar(codigos, n=2):
    bd(codigos)
    return [it.get("codigo_sunat") for it in lec.agregar_codigos_sunat(None, 1, [{"descripcion": "X"}] * n)]


assert probar(["15101505", "15101506"]) == ["15101505", "15101506"]
assert probar(["15101505", ""]) == ["15101505", None]          # un producto sin código
assert probar(["1510150", "ABCDEFGH"]) == [None, None]         # mal cargado: se omite
assert probar(["15101505"]) == [None, None]                    # no calzan
assert probar([]) == [None, None] and probar(None) == [None, None]   # sin la columna

# Payload completo: va en facturas, boletas y notas; la placa sigue solo en facturas
cg.obtener_receptor = lambda conn, fid: {}
cg.obtener_items = lambda conn, fid: [{"descripcion": "DIESEL"}, {"descripcion": "ACEITE"}]
bd(["15101505", ""])
for tipo, placa in (("01", "V8C932"), ("03", None), ("07", None)):
    comp = {"factura_id": 1, "tipo_comprobante": tipo, "numeracion_comprobante": "F003-000001",
            "fecha_emision": datetime.datetime(2026, 12, 21), "total": 1, "gravadas": 1, "igv": 0,
            "tipo_moneda": "PEN", "monto_letras": "UNO", "referencia": None}
    items = cg._armar_payload(None, comp)["items"]
    assert [i.get("codigo_sunat") for i in items] == ["15101505", None], tipo
    assert [i.get("placa") for i in items] == [placa, placa], tipo

print("TODO OK")
