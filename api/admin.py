"""KromoScore · /api/admin — panel de administración (protegido con ADMIN_KEY)."""
import json
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler

from comun import (
    get_db, config, aprobar_pago, rechazar_pago, nueva_clave, limpiar,
    exceso_limite, ip_hash, seguro_igual
)

CAPTURE_RE = re.compile(r"^data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")
CLAVE_RE = re.compile(r"^KROMO-[A-Z0-9]{10}$")

DEFAULT_ORIGINS = "[https://kromoscore.vercel.app](https://kromoscore.vercel.app)"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Key")
            self.send_header("Access-Control-Max-Age", "86400")
            self.end_headers()
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def do_GET(self):
        self._json(405, {"ok": False, "error": "Método no permitido"})

    def do_POST(self):
        try:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                return self._json(415, {"ok": False, "error": "Content-Type debe ser application/json"})

            clave_env = os.environ.get("ADMIN_KEY", "")
            db = get_db()
            enviada = self.headers.get("X-Admin-Key", "")
            if not clave_env or not seguro_igual(enviada, clave_env):
                if exceso_limite(db, "admin_fail", ip_hash(self.headers), 10, 900):
                    return self._json(429, {"ok": False, "error": "Demasiados intentos"})
                return self._json(401, {"ok": False, "error": "No autorizado"})

            n = int(self.headers.get("Content-Length", 0) or 0)
            if n < 0 or n > 4096:
                return self._json(413 if n > 4096 else 400, {"ok": False, "error": "Solicitud inválida"})
            d = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(d, dict):
                return self._json(400, {"ok": False, "error": "JSON inválido"})

            accion = str(d.get("accion", ""))
            pid = d.get("id", "")

            if accion in ("ping", "config"):
                return self._json(200, {"ok": True, "config": config() if accion == "config" else None})

            if accion == "listar":
                pagos = []
                for doc in db.collection("pagos_pendientes").order_by("fecha", direction="DESCENDING").limit(60).stream():
                    p = doc.to_dict() or {}
                    p["id"] = doc.id
                    p["tiene_capture"] = bool(p.pop("capture", ""))
                    pagos.append(limpiar(p))
                return self._json(200, {"ok": True, "pagos": pagos})

            if accion == "capture":
                if not isinstance(pid, str) or not pid or "/" in pid:
                    return self._json(400, {"ok": False, "error": "ID inválido"})
                snap = db.collection("pagos_pendientes").document(pid).get()
                if not snap.exists:
                    return self._json(404, {"ok": False, "error": "Inexistente"})
                cap = str((snap.to_dict() or {}).get("capture", ""))
                return self._json(200, {"ok": True, "capture": cap if CAPTURE_RE.match(cap) else ""})

            if accion == "aprobar":
                clave, err = aprobar_pago(db, pid, por="panel")
                if err:
                    return self._json(400, {"ok": False, "error": err})
                return self._json(200, {"ok": True, "clave": clave})

            if accion == "rechazar":
                err = rechazar_pago(db, pid, d.get("motivo", "No verificado"), por="panel")
                if err:
                    return self._json(400, {"ok": False, "error": err})
                return self._json(200, {"ok": True})

            if accion == "claves":
                claves = []
                for doc in db.collection("suscriptores_vip").limit(200).stream():
                    c = doc.to_dict() or {}
                    c["clave"] = doc.id
                    claves.append(limpiar(c))
                claves.sort(key=lambda x: str(x.get("creado", "")), reverse=True)
                return self._json(200, {"ok": True, "claves": claves})

            if accion == "crear_clave":
                try:
                    dias = int(d.get("dias", 30))
                except (TypeError, ValueError):
                    return self._json(400, {"ok": False, "error": "Días inválidos"})
                if not 1 <= dias <= 365:
                    return self._json(400, {"ok": False, "error": "Días entre 1 y 365"})
                clave, vence = nueva_clave(db, dias, str(d.get("email", "sin-email"))[:80], origen="admin")
                return self._json(200, {"ok": True, "clave": clave, "vence": vence})

            if accion == "desactivar":
                clave = str(d.get("clave", "")).strip().upper()
                if not CLAVE_RE.match(clave):
                    return self._json(400, {"ok": False, "error": "Clave inválida"})
                ref = db.collection("suscriptores_vip").document(clave)
                if not ref.get().exists:
                    return self._json(404, {"ok": False, "error": "Clave no encontrada"})
                ref.update({"activo": False})
                return self._json(200, {"ok": True})

            return self._json(400, {"ok": False, "error": "Acción desconocida"})
        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "error": "JSON inválido"})
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"})
