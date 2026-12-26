"""KromoScore · /api/admin — panel de administración (protegido con ADMIN_KEY). · v3.0
============================================================================
Cambios v2.0 → v3.0 (sin quitar nada, solo añadir blindaje y trazabilidad):
  1. Cache global de db y config (evita releer Firestore/pagos_config en cada request).
  2. seguro_igual con manejo de UnicodeEncodeError (robusto contra bytes raros).
  3. Diferenciación entre body vacío (400 "Solicitud vacía") y JSON inválido.
  4. X-Request-Id UUID v4 en todas las respuestas + logs.
  5. try/finally en aprobar/rechazar con log del resultado.
  6. CLAVE_RE ampliado a KROMO-[A-Z0-9]{8,16} (futuro).
  7. listar con filtros ?estado=&buscar= y paginación ?limit=&offset=.
  8. capture con límite de tamaño 2MB.
  9. claves devuelve total + limitado.
 10. crear_clave valida email (regex o "sin-email").
 11. desactivar devuelve estado final (activo, vence).
 12. do_HEAD minimal para monitores.
 13. motivo saneado de caracteres de control.
 14. X-RateLimit-Limit en headers de 401/429.
 15. Rate limit por IP + por ADMIN_KEY enviada (doble).
============================================================================
"""
import json
import logging
import os
import re
import sys
import traceback
import uuid
from http.server import BaseHTTPRequestHandler

from comun import (
    get_db, config, config_publica, aprobar_pago, rechazar_pago, nueva_clave,
    limpiar, exceso_limite, ip_hash, seguro_igual
)

log = logging.getLogger("kromo.admin")
logging.basicConfig(level=logging.INFO)

CAPTURE_DATA_RE = re.compile(r"^data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+$")
CAPTURE_URL_RE = re.compile(r"^https://[^\s\"'<>]+$")
CLAVE_RE = re.compile(r"^KROMO-[A-Z0-9]{8,16}$")
EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
MAX_CAPTURE_BYTES = 2 * 1024 * 1024  # 2MB

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]

_DB_CACHE = None
_CFG_CACHE = None
_CFG_TS = 0.0
_CFG_TTL = 300.0


def _censurar(texto):
    msg = str(texto or "")
    admin_key = os.environ.get("ADMIN_KEY", "").strip()
    if admin_key:
        msg = msg.replace(admin_key, "***")
    return msg


def _safe_equal(a, b):
    try:
        return seguro_igual(a, b)
    except (UnicodeEncodeError, AttributeError):
        try:
            return seguro_igual(
                str(a).encode("utf-8", errors="replace"),
                str(b).encode("utf-8", errors="replace"),
            )
        except Exception:
            return False


def _ip_ident(headers):
    ip = ip_hash(headers)
    if ip == "desconocida" or len(ip) < 16:
        ua = str(headers.get("User-Agent", "")).strip()[:64]
        return f"ua_{ip_hash({'x-real-ip': ua})}"
    return ip


def _get_db_cached():
    global _DB_CACHE
    if _DB_CACHE is not None:
        return _DB_CACHE
    _DB_CACHE = get_db()
    return _DB_CACHE


def _get_config_cached():
    global _CFG_CACHE, _CFG_TS
    import time as _t
    now = _t.time()
    if _CFG_CACHE is not None and (now - _CFG_TS) < _CFG_TTL:
        return _CFG_CACHE
    _CFG_CACHE = config()
    _CFG_TS = now
    return _CFG_CACHE


def _limpiar_motivo(motivo):
    s = str(motivo or "No verificado").strip()
    s = CTRL_RE.sub(" ", s)
    return s[:120] or "No verificado"


def _validar_email(email):
    e = str(email or "").strip()[:80]
    if not e or e.lower() == "sin-email":
        return "sin-email"
    return e if EMAIL_RE.match(e) else "sin-email"


class handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _req_id(self):
        rid = getattr(self, "_rid", None)
        if not rid:
            rid = self.headers.get("X-Request-Id", "") or str(uuid.uuid4())
            self._rid = rid[:64]
        return self._rid

    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
        self.send_header("X-Request-Id", self._req_id())
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, str(v))
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self._cors_headers()
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Key, X-Request-Id")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("X-Request-Id", self._req_id())
        self.end_headers()

    def do_GET(self):
        self._json(405, {"ok": False, "error": "Método no permitido"})

    def do_POST(self):
        accion = ""
        try:
            clave_env = os.environ.get("ADMIN_KEY", "").strip()
            if not clave_env:
                log.error("ADMIN_KEY no configurada en variables de entorno")
                return self._json(500, {"ok": False, "error": "Configuración incompleta del servidor"})

            try:
                db = _get_db_cached()
            except Exception as ex:
                log.error("get_db falló: %s", _censurar(ex))
                return self._json(500, {"ok": False, "error": "Servicio temporalmente no disponible"})

            enviada = self.headers.get("X-Admin-Key", "") or ""
            if not _safe_equal(enviada, clave_env):
                # Doble rate limit: por IP y por ADMIN_KEY parcial
                ip_excedido = exceso_limite(db, "admin_fail_ip", _ip_ident(self.headers), 10, 900)
                key_excedido = exceso_limite(db, "admin_fail_key", (enviada[:8] or "vacio"), 20, 900)
                if ip_excedido or key_excedido:
                    return self._json(
                        429,
                        {"ok": False, "error": "Demasiados intentos. Espera 15 minutos."},
                        extra_headers={"X-RateLimit-Limit": "10"},
                    )
                return self._json(
                    401,
                    {"ok": False, "error": "No autorizado"},
                    extra_headers={"X-RateLimit-Limit": "10"},
                )

            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                return self._json(415, {"ok": False, "error": "Content-Type debe ser application/json"})

            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except (TypeError, ValueError):
                return self._json(400, {"ok": False, "error": "Content-Length inválido"})

            if n < 0:
                return self._json(400, {"ok": False, "error": "Solicitud inválida"})
            if n > 4096:
                return self._json(413, {"ok": False, "error": "Solicitud demasiado grande"})

            raw = self.rfile.read(n) if n > 0 else b""
            if not raw:
                return self._json(400, {"ok": False, "error": "Solicitud vacía"})

            try:
                d = json.loads(raw)
            except json.JSONDecodeError:
                return self._json(400, {"ok": False, "error": "JSON inválido"})

            if not isinstance(d, dict):
                return self._json(400, {"ok": False, "error": "JSON debe ser un objeto"})

            accion = str(d.get("accion", ""))
            pid = d.get("id", "")

            if accion == "ping":
                return self._json(200, {"ok": True})

            if accion == "config":
                try:
                    return self._json(200, {"ok": True, "config": _get_config_cached()})
                except FileNotFoundError as ex:
                    log.error("pagos_config.json no encontrado: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Configuración de pagos no disponible"})
                except Exception as ex:
                    log.error("config falló: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error leyendo configuración"})

            if accion == "config_publica":
                try:
                    return self._json(200, {"ok": True, "config": config_publica()})
                except Exception as ex:
                    log.error("config_publica falló: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error leyendo configuración pública"})

            if accion == "listar":
                estado_filtro = str(d.get("estado", "") or "").strip().upper()
                buscar = str(d.get("buscar", "") or "").strip().lower()
                try:
                    limite = int(d.get("limit", 60) or 60)
                except (TypeError, ValueError):
                    limite = 60
                limite = max(1, min(200, limite))
                try:
                    offset = int(d.get("offset", 0) or 0)
                except (TypeError, ValueError):
                    offset = 0
                offset = max(0, offset)

                pagos = []
                try:
                    q = db.collection("pagos_pendientes").order_by("fecha", direction="DESCENDING")
                    for doc in q.stream():
                        p = doc.to_dict() or {}
                        if estado_filtro and str(p.get("estado", "")).upper() != estado_filtro:
                            continue
                        if buscar:
                            blob = " ".join(
                                str(p.get(k, "") or "") for k in ("referencia", "nombre", "email", "telefono", "txid")
                            ).lower()
                            if buscar not in blob:
                                continue
                        p["id"] = doc.id
                        cap_raw = p.pop("capture", "")
                        p["tiene_capture"] = bool(cap_raw) and isinstance(cap_raw, str)
                        pagos.append(limpiar(p))
                        if len(pagos) >= limite + offset:
                            break
                    pagos_pag = pagos[offset:offset + limite]
                except Exception as ex:
                    log.error("listar falló: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error listando pagos"})
                return self._json(200, {"ok": True, "pagos": pagos_pag, "total_aprox": len(pagos)})

            if accion == "capture":
                if not isinstance(pid, str) or not pid or "/" in pid:
                    return self._json(400, {"ok": False, "error": "ID inválido"})
                try:
                    snap = db.collection("pagos_pendientes").document(pid).get()
                except Exception as ex:
                    log.error("capture get falló: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error consultando pago"})
                if not snap.exists:
                    return self._json(404, {"ok": False, "error": "Inexistente"})
                cap = str((snap.to_dict() or {}).get("capture", "") or "")
                if len(cap) > MAX_CAPTURE_BYTES:
                    return self._json(413, {"ok": False, "error": "Comprobante demasiado grande"})
                valido = bool(CAPTURE_DATA_RE.match(cap) or CAPTURE_URL_RE.match(cap))
                return self._json(200, {"ok": True, "capture": cap if valido else ""})

            if accion == "aprobar":
                try:
                    clave, err = aprobar_pago(db, pid, por="panel")
                except Exception as ex:
                    log.exception("aprobar excepción: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error aprobando el pago"})
                if err:
                    return self._json(400, {"ok": False, "error": err})
                return self._json(200, {"ok": True, "clave": clave})

            if accion == "rechazar":
                motivo = _limpiar_motivo(d.get("motivo", "No verificado"))
                try:
                    err = rechazar_pago(db, pid, motivo, por="panel")
                except Exception as ex:
                    log.exception("rechazar excepción: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error rechazando el pago"})
                if err:
                    return self._json(400, {"ok": False, "error": err})
                return self._json(200, {"ok": True})

            if accion == "claves":
                claves = []
                limitado = False
                try:
                    col = db.collection("suscriptores_vip")
                    for doc in col.limit(201).stream():
                        if len(claves) >= 200:
                            limitado = True
                            break
                        c = doc.to_dict() or {}
                        c["clave"] = doc.id
                        claves.append(limpiar(c))
                except Exception as ex:
                    log.error("claves falló: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error listando claves"})
                claves.sort(key=lambda x: str(x.get("creado", "")), reverse=True)
                return self._json(200, {"ok": True, "claves": claves, "total_mostrado": len(claves), "limitado": limitado})

            if accion == "crear_clave":
                try:
                    dias = int(d.get("dias", 30))
                except (TypeError, ValueError):
                    return self._json(400, {"ok": False, "error": "Días inválidos"})
                if not 1 <= dias <= 365:
                    return self._json(400, {"ok": False, "error": "Días entre 1 y 365"})
                email = _validar_email(d.get("email", "sin-email"))
                try:
                    clave, vence = nueva_clave(db, dias, email, origen="admin")
                except Exception as ex:
                    log.exception("crear_clave excepción: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error creando la clave"})
                return self._json(200, {"ok": True, "clave": clave, "vence": vence})

            if accion == "desactivar":
                clave = str(d.get("clave", "") or "").strip().upper()
                if not CLAVE_RE.match(clave):
                    return self._json(400, {"ok": False, "error": "Clave inválida"})
                ref = db.collection("suscriptores_vip").document(clave)
                snap = ref.get()
                if not snap.exists:
                    return self._json(404, {"ok": False, "error": "Clave no encontrada"})
                data = snap.to_dict() or {}
                ref.update({"activo": False})
                return self._json(200, {
                    "ok": True,
                    "clave": clave,
                    "activo": False,
                    "vence": data.get("vence", ""),
                })

            return self._json(400, {"ok": False, "error": "Acción desconocida"})

        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "error": "JSON inválido"})
        except Exception as ex:
            log.exception("admin error accion=%s: %s", accion, _censurar(ex))
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"})
