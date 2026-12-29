"""KromoScore · /api/admin — panel de administración (protegido con ADMIN_KEY). · v3.6-sync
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

Fusión v3.0 + v3.1 → v3.2 (sincronizado con api/comun.py v2.7 y api/pago.py v4.2):
 16. Inserción segura de API_DIR en sys.path antes de importar comun.
 17. _censurar() ampliado a INTERNAL_VERIFY_SECRET, TELEGRAM_BOT_TOKEN y WHATSAPP_TOKEN.
 18. Headers Referrer-Policy: no-referrer, X-Kromo-Origin: admin y X-Request-Id en HEAD/OPTIONS/POST.
 19. Marca temporal desactivado_en (SERVER_TIMESTAMP) al desactivar una clave VIP.

Fusión v3.2 + v3.3 → v3.4:
 20. Hash SHA-256 (sin exponer prefijo literal) en admin_fail_key + freno global admin_fail_global.
 21. Soporte de cursor (antes_de) en listar + pushdown de estado + MAX_LISTAR_SCAN (fallback offset intacto).
 22. TTL de caché local de config configurable (ADMIN_CFG_TTL_SEG, default 60s).

Sincronización v3.4 → v3.5-sync (alineado con admin.html y vercel.json):
 23. Validación de pid antes de aprobar/rechazar.
 24. CAPTURE_DATA_RE incluye gif (coincidente con visor de admin.html).
 25. Eliminado traceback.print_exc duplicado en el except final.

Mejoras v3.5-sync → v3.6-sync:
 26. try/except con log contextual en desactivar.
 27. Headers de seguridad consistentes en do_HEAD y do_OPTIONS.
 28. CAPTURE_DATA_RE con relleno base64 estricto (={0,2}).
 29. Campo devueltos en listar para distinguir paginado vs escaneados/total_aprox.
============================================================================
"""
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler

API_DIR = os.path.dirname(os.path.realpath(__file__))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from firebase_admin import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from comun import (
    get_db, config, config_publica, aprobar_pago, rechazar_pago, nueva_clave,
    limpiar, exceso_limite, ip_hash, seguro_igual
)

log = logging.getLogger("kromo.admin")
if not log.handlers:
    logging.basicConfig(level=logging.INFO)

CAPTURE_DATA_RE = re.compile(
    r"^data:image/(?:png|jpeg|jpg|webp|gif);base64,(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$",
    re.IGNORECASE,
)
CAPTURE_URL_RE = re.compile(r"^https://[^\s\"'<>]+$")
CLAVE_RE = re.compile(r"^KROMO-[A-Z0-9]{8,16}$")
EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
MAX_CAPTURE_BYTES = 2 * 1024 * 1024  # 2MB
MAX_LISTAR_SCAN = 400

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]

_DB_CACHE = None
_CFG_CACHE = None
_CFG_TS = 0.0
_CFG_TTL = max(15.0, float(os.environ.get("ADMIN_CFG_TTL_SEG", "60") or "60"))


def _censurar(texto):
    msg = str(texto or "")
    for var in ("ADMIN_KEY", "INTERNAL_VERIFY_SECRET", "TELEGRAM_BOT_TOKEN", "WHATSAPP_TOKEN"):
        val = os.environ.get(var, "").strip()
        if val:
            msg = msg.replace(val, "***")
    return msg


def _safe_equal(a, b):
    a_str = "" if a is None else str(a)
    b_str = "" if b is None else str(b)
    try:
        return seguro_igual(a_str, b_str)
    except (UnicodeEncodeError, AttributeError, TypeError):
        try:
            return seguro_igual(
                a_str.encode("utf-8", errors="replace"),
                b_str.encode("utf-8", errors="replace"),
            )
        except Exception:
            return False


def _ip_ident(headers):
    ip = ip_hash(headers)
    if ip == "desconocida" or len(ip) < 16:
        ua = str(headers.get("User-Agent", "")).strip()[:64]
        return f"ua_{ip_hash({'x-real-ip': ua})}"
    return ip


def _key_fail_ident(enviada):
    if not enviada:
        return "vacio"
    sal = os.environ.get("ADMIN_KEY", "")[:8]
    digest = hashlib.sha256(f"{sal}:{enviada}".encode("utf-8", errors="replace")).hexdigest()
    return f"k_{digest[:16]}"


def _get_db_cached():
    global _DB_CACHE
    if _DB_CACHE is not None:
        return _DB_CACHE
    _DB_CACHE = get_db()
    return _DB_CACHE


def _get_config_cached():
    global _CFG_CACHE, _CFG_TS
    now = time.time()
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


def _pid_valido(pid):
    return isinstance(pid, str) and bool(pid.strip()) and "/" not in pid and len(pid) <= 128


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
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Kromo-Origin", "admin")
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
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Kromo-Origin", "admin")
        self.send_header("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
        self.send_header("X-Request-Id", self._req_id())
        self._cors_headers()
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Key, X-Request-Id")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Kromo-Origin", "admin")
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
                ip_excedido = exceso_limite(db, "admin_fail_ip", _ip_ident(self.headers), 10, 900)
                key_excedido = exceso_limite(db, "admin_fail_key", _key_fail_ident(enviada), 20, 900)
                global_excedido = exceso_limite(db, "admin_fail_global", "all", 60, 900)
                if ip_excedido or key_excedido or global_excedido:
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
                antes_de = str(d.get("antes_de", "") or "").strip()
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
                escaneados = 0
                siguiente_cursor = ""
                try:
                    q = db.collection("pagos_pendientes")
                    if estado_filtro and not antes_de and not buscar:
                        q = q.where(filter=FieldFilter("estado", "==", estado_filtro))
                    q = q.order_by("fecha", direction="DESCENDING")
                    if antes_de:
                        q = q.where(filter=FieldFilter("fecha", "<", antes_de))

                    for doc in q.limit(MAX_LISTAR_SCAN).stream():
                        escaneados += 1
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
                        if not antes_de and len(pagos) >= limite + offset:
                            break
                        if antes_de and len(pagos) >= limite:
                            break

                    pagos_pag = pagos if antes_de else pagos[offset:offset + limite]
                    if pagos_pag:
                        siguiente_cursor = str(pagos_pag[-1].get("fecha", "") or "")
                except Exception as ex:
                    log.error("listar falló: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error listando pagos"})
                return self._json(200, {
                    "ok": True,
                    "pagos": pagos_pag,
                    "devueltos": len(pagos_pag),
                    "total_aprox": len(pagos),
                    "escaneados": escaneados,
                    "siguiente_cursor": siguiente_cursor,
                })

            if accion == "capture":
                if not _pid_valido(pid):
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
                if not _pid_valido(pid):
                    return self._json(400, {"ok": False, "error": "ID inválido"})
                clave = None
                err = None
                try:
                    clave, err = aprobar_pago(db, pid, por="panel")
                except Exception as ex:
                    log.exception("aprobar excepción: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error aprobando el pago"})
                finally:
                    log.info("admin aprobar req=%s pid=%s ok=%s", self._req_id(), pid, bool(clave and not err))
                if err:
                    return self._json(400, {"ok": False, "error": err})
                return self._json(200, {"ok": True, "clave": clave})

            if accion == "rechazar":
                if not _pid_valido(pid):
                    return self._json(400, {"ok": False, "error": "ID inválido"})
                motivo = _limpiar_motivo(d.get("motivo", "No verificado"))
                err = None
                try:
                    err = rechazar_pago(db, pid, motivo, por="panel")
                except Exception as ex:
                    log.exception("rechazar excepción: %s", _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error rechazando el pago"})
                finally:
                    log.info("admin rechazar req=%s pid=%s ok=%s", self._req_id(), pid, err is None)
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
                try:
                    ref = db.collection("suscriptores_vip").document(clave)
                    snap = ref.get()
                    if not snap.exists:
                        return self._json(404, {"ok": False, "error": "Clave no encontrada"})
                    data = snap.to_dict() or {}
                    ref.update({"activo": False, "desactivado_en": firestore.SERVER_TIMESTAMP})
                except Exception as ex:
                    log.exception("desactivar excepción clave=%s: %s", clave, _censurar(ex))
                    return self._json(500, {"ok": False, "error": "Error desactivando la clave"})
                log.info("admin desactivar req=%s clave=%s", self._req_id(), clave)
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
            return self._json(500, {"ok": False, "error": "Error interno"})
