"""KromoScore · /api/partidos?fecha=YYYY-MM-DD
Lee 1 documento (snapshots/<fecha>) y responde con caché de borde: miles de visitas = muy pocas lecturas de Firestore."""
import json
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from comun import get_db, limpiar, ahora, parsear_fecha

FECHA_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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
            fecha = parse_qs(urlparse(self.path).query).get("fecha", [""])[0]
            f = parsear_fecha(fecha) if FECHA_RE.match(fecha) else None
            if f is None:
                return self._json(400, {"ok": False, "error": "Fecha inválida (YYYY-MM-DD)"})
            db = get_db()
            origen, docs, partidos = "snapshot", [], []
            snap = db.collection("snapshots").document(fecha).get()
            if snap.exists:
                partidos = (snap.to_dict() or {}).get("partidos", [])
            else:
                origen = "matches"
                docs = list(db.collection("matches").where("fecha", "==", fecha).limit(500).stream())
                if not docs:
                    origen = "historial"
                    docs = list(db.collection("historial").where("fecha", "==", fecha).limit(500).stream())
                for d in docs:
                    x = d.to_dict() or {}
                    x["id"] = d.id
                    partidos.append(x)
            limpios = []
            for x in partidos:
                x = dict(x)
                x.pop("actualizado_en", None)
                limpios.append(limpiar(x))
            dias = (f - ahora().date()).days
            if abs(dias) <= 1:
                cache = "public, s-maxage=60, stale-while-revalidate=120"
            elif dias < -1 and limpios:
                cache = "public, s-maxage=86400"
            else:
                cache = "public, s-maxage=300"
            return self._json(200, {"ok": True, "fecha": fecha, "origen": origen, "partidos": limpios}, cache=cache)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"})
