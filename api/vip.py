"""KromoScore · /api/vip — puerta VIP server-side (valida clave, entrega picks y combinada)."""
import json
import os
import re
import sys
import time
import traceback
from datetime import timedelta
from http.server import BaseHTTPRequestHandler

from comun import get_db, limpiar, exceso_limite, ip_hash, ahora, parsear_fecha

CLAVE_RE = re.compile(r"^KROMO-[A-Z0-9]{10}$")
MAX_BODY = 2048
MAX_VIP_PICKS = 300
DEFAULT_ORIGINS = "https://kromoscore.vercel.app,https://sportsai-pro-backend.vercel.app"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]


def serializar(doc):
    data = doc.to_dict() or {}
    data.pop("actualizado_en", None)
    data.pop("creado_en", None)
    if not data.get("game_id"):
        data["game_id"] = doc.id
    return limpiar(data)


class handler(BaseHTTPRequestHandler):
    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._json(200, {"ok": True})

    def do_GET(self):
        self._json(405, {"ok": False, "error": "Método no permitido"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length > MAX_BODY:
                return self._json(413, {"ok": False, "error": "Solicitud demasiado grande"})
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                return self._json(400, {"ok": False, "error": "JSON inválido"})
            clave = str(data.get("clave", "")).strip().upper()
            if not CLAVE_RE.match(clave):
                return self._json(400, {"ok": False, "error": "Formato de clave inválido (KROMO-XXXXXXXXXX)"})

            db = get_db()
            if exceso_limite(db, "vip", ip_hash(self.headers), 40, 600):
                return self._json(429, {"ok": False, "error": "Demasiados intentos. Espera unos minutos."})

            snap = db.collection("suscriptores_vip").document(clave).get()
            if not snap.exists:
                time.sleep(0.4)
                return self._json(401, {"ok": False, "error": "Clave inválida"})
            sub = snap.to_dict() or {}
            if sub.get("activo") is not True:
                return self._json(401, {"ok": False, "error": "Clave desactivada"})
            vence = parsear_fecha(sub.get("vence"))
            if vence is None:
                return self._json(401, {"ok": False, "error": "Clave sin fecha de vencimiento"})

            hoy_dt = ahora()
            if vence < hoy_dt.date():
                return self._json(401, {"ok": False, "error": "Clave vencida (" + vence.isoformat() + ")"})

            fechas = [(hoy_dt + timedelta(days=o)).strftime("%Y-%m-%d") for o in (-1, 0, 1)]
            picks = [
                serializar(d)
                for d in db.collection("matches_vip")
                .where("fecha", "in", fechas)
                .limit(MAX_VIP_PICKS)
                .stream()
            ]
            parlay = None
            for f in (fechas[1], fechas[2]):
                p = db.collection("parlays_vip").document(f).get()
                if p.exists:
                    parlay = serializar(p)
                    break

            return self._json(200, {"ok": True, "vence": vence.isoformat(), "picks": picks, "parlay": parlay})
        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "error": "JSON inválido"})
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno. Intenta de nuevo."})
