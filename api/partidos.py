"""KromoScore · /api/partidos?fecha=YYYY-MM-DD
Lee 1 documento (snapshots/<fecha>) y responde con caché de borde:
miles de visitas = muy pocas lecturas de Firestore (0 llamadas a Gemini)."""
import json
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from comun import get_db, limpiar, ahora, parsear_fecha

FECHA_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_DOCS_FALLBACK = 500


def _leer_coleccion_fecha(db, coleccion, fecha):
    docs = list(
        db.collection(coleccion)
        .where("fecha", "==", fecha)
        .limit(MAX_DOCS_FALLBACK)
        .stream()
    )
    items = []
    for d in docs:
        x = d.to_dict() or {}
        if not x.get("id"):
            x["id"] = d.id
        items.append(x)
    return items


class handler(BaseHTTPRequestHandler):
    def _json(self, code, payload, cache="no-store"):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
            fecha = (qs.get("fecha") or [""])[0].strip()
            f = parsear_fecha(fecha) if FECHA_RE.match(fecha) else None
            if f is None:
                return self._json(400, {"ok": False, "error": "Fecha inválida (YYYY-MM-DD)"})

            db = get_db()
            origen = "snapshot"
            partidos = []
            combinada_dia = None

            snap = db.collection("snapshots").document(fecha).get()
            if snap.exists:
                snap_data = snap.to_dict() or {}
                partidos = snap_data.get("partidos") or []
                combinada_dia = snap_data.get("combinada_dia")
            else:
                origen = "matches"
                partidos = _leer_coleccion_fecha(db, "matches", fecha)
                if not partidos:
                    origen = "historial"
                    partidos = _leer_coleccion_fecha(db, "historial", fecha)

            limpios = []
            for item in partidos:
                copia = dict(item)
                copia.pop("actualizado_en", None)
                limpio_item = limpiar(copia)
                if limpio_item:
                    limpios.append(limpio_item)

            dias = (f - ahora().date()).days
            if abs(dias) <= 1:
                cache = "public, s-maxage=60, stale-while-revalidate=120"
            elif dias < -1 and limpios:
                cache = "public, s-maxage=86400, stale-while-revalidate=3600"
            else:
                cache = "public, s-maxage=300, stale-while-revalidate=60"

            payload = {
                "ok": True,
                "fecha": fecha,
                "origen": origen,
                "total": len(limpios),
                "partidos": limpios,
            }
            if combinada_dia:
                payload["combinada_dia"] = combinada_dia

            return self._json(200, payload, cache=cache)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"})
