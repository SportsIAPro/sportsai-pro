# -*- coding: utf-8 -*-
"""
KromoScore · /api/vip · v5.5-sync (Sincronizado con comun v4.2-sync, pago v4.3-legal-sync, admin v3.5-sync, rules v4.1-sync)
Puerta VIP server-side (valida clave, entrega picks ordenados y combinada).
============================================================================
Cambios v4.2 → v5.0:
  1. Opción A implementada: límite de 2 sesiones concurrentes (5 min TTL).
  2. Subcolección suscriptores_vip/{clave}/sesiones/{session_id}.
  3. session_id UUID v4 generado en backend si no viene en el body.
  4. Acción "cerrar_otras_sesiones" para que el usuario limpie otras sesiones.
  5. Limpieza automática de sesiones expiradas (>5 min) en cada request.
  6. Race condition menor: si 2 requests simultáneos del mismo usuario,
     ninguno se bloquea (ambos comparten session_id si el frontend lo envía).
  7. No se bloquea por IP ni fingerprint (evita falsos positivos).
  8. Firestore rules actualizado: subcolección sesiones privada.

Cambios v5.0 → v5.1 (sincronización con firestore.rules v3.7 y vip_historial v3.4):
  9. Registro de sesión transaccional (@firestore.transactional) para reducir
     la race condition en MAX_SESIONES_ACTIVAS = 2.
 10. Acción interna "verificar_sesion" (con X-Internal-Secret / hmac) para
     conectar VIP_SESSION_VERIFY_URL desde api/vip_historial.py.
 11. Cap defensivo <= 84 en prob_max / prob sin alterar el contrato VIP.

Fusión v5.1 + v5.0 → v5.2:
 12. Conservación íntegra de contratos, headers y manejo de errores de v5.0.
 13. Backoff/control de fallos en `verificar_sesion` para reducir fuerza bruta
     interna ante secretos erróneos.

Sincronización v5.2 → v5.3 → v5.4:
 14. _censurar() en logs/stderr para secretos compartidos del stack.
 15. Referrer-Policy: no-referrer y X-Kromo-Origin: vip alineados con el stack.
 16. req_id en logs de error y auditoría de sesión sin exponer claves.

Sincronización v5.4 → v5.5-sync:
 17. _censurar() ampliado a claves privadas y secretos adicionales del stack.
 18. SESION_TTL_SEG configurable vía SESION_VIP_TTL_SEG (mín. 60s).
 19. Blindaje numérico de `last_seen` y eliminación de traceback duplicado.
============================================================================
"""
import hmac
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from datetime import timedelta
from http.server import BaseHTTPRequestHandler

API_DIR = os.path.dirname(os.path.realpath(__file__))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

try:
    from firebase_admin import firestore
except ImportError:
    firestore = None

try:
    from google.cloud.firestore_v1.base_query import FieldFilter
    from comun import get_db, limpiar, exceso_limite, ip_hash, ahora, parsear_fecha
except ImportError:
    FieldFilter = None
    get_db = None
    limpiar = lambda x: x
    exceso_limite = lambda *args, **kwargs: False
    ip_hash = lambda h: ""
    ahora = None
    parsear_fecha = lambda x: None

log = logging.getLogger("kromo.vip")
if not log.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

CLAVE_RE = re.compile(r"^KROMO-[A-Z0-9]{8,16}$")
MAX_BODY = 2048
MAX_VIP_PICKS = 300
ORDEN_ESTADO = {"EN VIVO": 0, "PROGRAMADO": 1, "FINALIZADO": 2}
CAMPOS_INTERNOS = (
    "actualizado_en",
    "creado_en",
    "intentos_ia",
    "schema_version",
    "analisis_error",
    "leccion_registrada",
    "archivado",
    "_auditoria_log",
)
DEFAULT_ORIGINS = (
    "https://kromoscore.vercel.app,"
    "https://sportsai-pro.vercel.app,"
    "https://sportsai-pro-backend.vercel.app"
)
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",")
    if o.strip()
]

_ACCESO_CACHE = OrderedDict()
_ACCESO_TTL = 600
_ACCESO_MAX = 1024
_ACCESO_LOCK = threading.Lock()

_VERIFY_FAILS = {}
_VERIFY_LOCK = threading.Lock()
_VERIFY_MAX_FAILS = 15
_VERIFY_WINDOW_SEC = 300

RATE_LIMIT_IP_MAX = 80
RATE_LIMIT_IP_WINDOW = 600

MAX_SESIONES_ACTIVAS = 2
try:
    SESION_TTL_SEG = max(60, int(os.environ.get("SESION_VIP_TTL_SEG", "300") or "300"))
except (TypeError, ValueError):
    SESION_TTL_SEG = 300
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{8,64}$")


def _censurar(texto):
    msg = str(texto or "")
    for var in (
        "ADMIN_KEY",
        "INTERNAL_VERIFY_SECRET",
        "VIP_HISTORIAL_TOKEN",
        "VIP_READ_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "WHATSAPP_TOKEN",
        "GEMINI_API_KEY",
        "GROQ_API_KEY",
        "ODDS_API_KEY",
        "APISPORTS_KEY",
        "PAGOS_CONFIG_JSON",
    ):
        val = (os.environ.get(var) or "").strip()
        if val and len(val) >= 6:
            msg = msg.replace(val, "***")
    if "BEGIN PRIVATE KEY" in msg:
        msg = re.sub(
            r"-----BEGIN PRIVATE KEY-----.*?-----END PRIVATE KEY-----",
            "***PRIVATE_KEY***",
            msg,
            flags=re.S,
        )
    return msg


def _last_seen_seguro(sd):
    try:
        val = float((sd or {}).get("last_seen", 0) or 0)
        return val if val == val and abs(val) != float("inf") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _cap_84(val):
    if val is None or isinstance(val, bool):
        return val
    try:
        num = float(val)
    except (TypeError, ValueError):
        return val
    return min(84.0, max(0.0, num))


def _debe_registrar_acceso(clave):
    ahora_ts = time.monotonic()
    with _ACCESO_LOCK:
        entry = _ACCESO_CACHE.get(clave)
        if entry and (ahora_ts - entry) < _ACCESO_TTL:
            _ACCESO_CACHE.move_to_end(clave)
            return False
        _ACCESO_CACHE[clave] = ahora_ts
        _ACCESO_CACHE.move_to_end(clave)
        while len(_ACCESO_CACHE) > _ACCESO_MAX:
            _ACCESO_CACHE.popitem(last=False)
    return True


def _verify_bloqueado(ip_h):
    key = ip_h or "anon"
    now_ts = time.monotonic()
    with _VERIFY_LOCK:
        items = [t for t in _VERIFY_FAILS.get(key, []) if (now_ts - t) < _VERIFY_WINDOW_SEC]
        _VERIFY_FAILS[key] = items
        return len(items) >= _VERIFY_MAX_FAILS


def _registrar_verify_fallo(ip_h):
    key = ip_h or "anon"
    now_ts = time.monotonic()
    with _VERIFY_LOCK:
        items = [t for t in _VERIFY_FAILS.get(key, []) if (now_ts - t) < _VERIFY_WINDOW_SEC]
        items.append(now_ts)
        _VERIFY_FAILS[key] = items


def serializar(doc):
    data = doc.to_dict() or {}
    for campo in CAMPOS_INTERNOS:
        data.pop(campo, None)
    if not data.get("game_id"):
        data["game_id"] = doc.id
    if not data.get("id"):
        data["id"] = data["game_id"]
    if "prob_max" in data and data["prob_max"] is not None:
        data["prob_max"] = _cap_84(data["prob_max"])
    return limpiar(data)


def _prob_segura(x):
    try:
        return float(x.get("prob_max") or 0)
    except (TypeError, ValueError):
        return 0.0


def _ordenar_picks(lista, fecha_hoy, fecha_manana):
    def _rank_fecha(f):
        if f == fecha_hoy:
            return 0
        if f == fecha_manana:
            return 1
        return 2

    return sorted(
        lista,
        key=lambda x: (
            _rank_fecha(str(x.get("fecha", ""))),
            ORDEN_ESTADO.get(str(x.get("estado", "")).upper(), 3),
            -_prob_segura(x),
            str(x.get("league", "")),
            str(x.get("hora", "99:99")),
            str(x.get("game_id", "")),
        ),
    )


def _serializar_parlay(doc, es_historico=False):
    pdata = serializar(doc)
    if not pdata:
        return None
    patas = pdata.get("patas") or []
    if patas and not pdata.get("jugadas"):
        pdata["jugadas"] = [
            {
                "game_id": p.get("game_id", ""),
                "partido": f"{p.get('home', '')} vs {p.get('away', '')}",
                "mercado": p.get("pick") or p.get("mercado", ""),
                "tipo_mercado": p.get("tipo_mercado", ""),
                "linea_mercado": p.get("linea_mercado", ""),
                "prob": _cap_84(p.get("prob", 0)),
                "edge_pct": p.get("edge_pct"),
                "confianza_ensemble": p.get("confianza_ensemble", "media"),
            }
            for p in patas
        ]
    if "prob_combinada" in pdata and "prob_promedio" not in pdata:
        pdata["prob_promedio"] = _cap_84(pdata["prob_combinada"])
    if es_historico:
        pdata["historico_fallback"] = True
    return pdata


def _extraer_clave_headers(headers):
    if headers is None:
        return ""
    for cab in ("X-Vip-Key", "Authorization"):
        val = (headers.get(cab) or "").strip()
        if not val:
            continue
        if cab == "Authorization" and val.lower().startswith("bearer "):
            val = val[7:].strip()
        up = val.upper()
        if CLAVE_RE.match(up):
            return up
    return ""


def _registrar_acceso_vip(db, clave):
    try:
        if not _debe_registrar_acceso(clave):
            return
        payload = {"ultimo_acceso": firestore.SERVER_TIMESTAMP if firestore else None}
        payload = {k: v for k, v in payload.items() if v is not None}
        if payload:
            db.collection("suscriptores_vip").document(clave).set(payload, merge=True)
    except Exception:
        pass


def _sesiones_ref(db, clave):
    return db.collection("suscriptores_vip").document(clave).collection("sesiones")


def _limpiar_sesiones_expiradas(db, clave, ahora_ts):
    try:
        for s in _sesiones_ref(db, clave).stream():
            sd = s.to_dict() or {}
            if (ahora_ts - _last_seen_seguro(sd)) > SESION_TTL_SEG:
                try:
                    s.reference.delete()
                except Exception:
                    pass
    except Exception:
        pass


def _registrar_sesion(db, clave, session_id, ip_h, user_agent, device_fp=""):
    ahora_ts = time.time()
    _limpiar_sesiones_expiradas(db, clave, ahora_ts)
    sesiones_ref = _sesiones_ref(db, clave)

    payload_sesion = {
        "device_fp": str(device_fp or "")[:128],
        "ip_hash": ip_h,
        "user_agent": str(user_agent or "")[:200],
        "last_seen": ahora_ts,
        "created_at": ahora_ts,
    }

    if firestore is not None:
        try:
            @firestore.transactional
            def _txn(tx):
                snaps = list(sesiones_ref.stream(transaction=tx))
                activas = []
                for s in snaps:
                    sd = s.to_dict() or {}
                    if (ahora_ts - _last_seen_seguro(sd)) <= SESION_TTL_SEG:
                        activas.append(s.id)
                ya_registrada = session_id in activas
                if not ya_registrada and len(activas) >= MAX_SESIONES_ACTIVAS:
                    return False, "Clave en uso en otro dispositivo", len(activas)
                doc_ref = sesiones_ref.document(session_id)
                if ya_registrada:
                    tx.set(doc_ref, {
                        "device_fp": payload_sesion["device_fp"],
                        "ip_hash": payload_sesion["ip_hash"],
                        "user_agent": payload_sesion["user_agent"],
                        "last_seen": ahora_ts,
                    }, merge=True)
                    return True, "", len(activas)
                tx.set(doc_ref, payload_sesion, merge=True)
                return True, "", len(activas) + 1

            return _txn(db.transaction())
        except Exception:
            pass

    activas = []
    try:
        for s in sesiones_ref.stream():
            sd = s.to_dict() or {}
            if (ahora_ts - _last_seen_seguro(sd)) <= SESION_TTL_SEG:
                activas.append(s.id)
    except Exception:
        activas = []

    ya_registrada = session_id in activas
    if not ya_registrada and len(activas) >= MAX_SESIONES_ACTIVAS:
        return False, "Clave en uso en otro dispositivo", len(activas)

    try:
        sesiones_ref.document(session_id).set(payload_sesion, merge=True)
    except Exception:
        return False, "No se pudo registrar la sesión", len(activas)

    return True, "", len(activas) + (0 if ya_registrada else 1)


def _cerrar_otras_sesiones(db, clave, session_id_actual):
    try:
        for s in _sesiones_ref(db, clave).stream():
            if s.id != session_id_actual:
                try:
                    s.reference.delete()
                except Exception:
                    pass
        return True
    except Exception:
        return False


def _verificar_sesion_activa(db, clave, session_id, hoy_date):
    if not CLAVE_RE.match(clave) or not SESSION_ID_RE.match(session_id):
        return False, "Formato inválido"
    snap = db.collection("suscriptores_vip").document(clave).get()
    if not snap.exists:
        return False, "Clave inválida"
    sub = snap.to_dict() or {}
    if sub.get("activo") is not True:
        return False, "Clave desactivada"
    vence = parsear_fecha(sub.get("vence"))
    if vence is None or vence < hoy_date:
        return False, "Clave vencida"
    s_snap = _sesiones_ref(db, clave).document(session_id).get()
    if not s_snap.exists:
        return False, "Sesión inexistente"
    sd = s_snap.to_dict() or {}
    if (time.time() - _last_seen_seguro(sd)) > SESION_TTL_SEG:
        return False, "Sesión expirada"
    return True, ""


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _req_id(self):
        rid = getattr(self, "_rid", None)
        if not rid:
            rid = self.headers.get("X-Request-Id", "") or str(uuid.uuid4())
            self._rid = rid[:64]
        return self._rid

    def _json(self, code, payload, head_only=False, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Kromo-Origin", "vip")
        self.send_header("X-Request-Id", self._req_id())
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, str(v))
        self._cors_headers()
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Vip-Key, X-Request-Id, X-Session-Id, X-Internal-Secret")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("X-Request-Id", self._req_id())
            self.end_headers()
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def do_HEAD(self):
        self._json(
            405,
            {"ok": False, "error": "Método no permitido"},
            head_only=True,
            extra_headers={"Allow": "POST, OPTIONS"},
        )

    def do_GET(self):
        self._json(
            405,
            {"ok": False, "error": "Método no permitido"},
            extra_headers={"Allow": "POST, OPTIONS"},
        )

    def do_POST(self):
        try:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                return self._json(415, {"ok": False, "error": "Content-Type debe ser application/json"})

            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                return self._json(400, {"ok": False, "error": "Content-Length inválido"})

            if length < 0:
                return self._json(400, {"ok": False, "error": "Content-Length inválido"})
            if length > MAX_BODY:
                return self._json(413, {"ok": False, "error": "Solicitud demasiado grande"})

            clave_hdr = _extraer_clave_headers(self.headers)
            data = {}
            if length > 0:
                data = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(data, dict):
                    return self._json(400, {"ok": False, "error": "JSON inválido"})

            ip_h = ip_hash(self.headers)
            accion = str(data.get("accion", "")).strip().lower()

            if accion == "verificar_sesion":
                if _verify_bloqueado(ip_h):
                    log.warning("VIP verificar_sesion bloqueado req=%s", self._req_id())
                    return self._json(429, {"ok": False, "vip_activo": False, "error": "Demasiados intentos"})
                secret = (os.environ.get("INTERNAL_VERIFY_SECRET") or "").strip()
                prov = (self.headers.get("X-Internal-Secret") or "").strip()
                if not secret or not prov or not hmac.compare_digest(prov, secret):
                    _registrar_verify_fallo(ip_h)
                    log.warning("VIP verificar_sesion no autorizado req=%s", self._req_id())
                    return self._json(403, {"ok": False, "vip_activo": False, "error": "No autorizado"})
                if not callable(get_db) or not callable(ahora):
                    return self._json(503, {"ok": False, "vip_activo": False, "error": "Servicio no disponible"})
                db = get_db()
                if db is None:
                    return self._json(503, {"ok": False, "vip_activo": False, "error": "Base de datos no disponible"})
                clave_v = str(data.get("clave", "")).strip().upper() or clave_hdr
                sid_v = str(data.get("session_id", "") or self.headers.get("X-Session-Id", "")).strip()
                activa, motivo = _verificar_sesion_activa(db, clave_v, sid_v, ahora().date())
                return self._json(200, {"ok": True, "vip_activo": activa, "motivo": motivo})

            clave = str(data.get("clave", "")).strip().upper() or clave_hdr
            if not CLAVE_RE.match(clave):
                return self._json(400, {"ok": False, "error": "Formato de clave inválido (KROMO-XXXXXXXXXX)"})

            if not callable(get_db) or not callable(ahora):
                return self._json(503, {"ok": False, "error": "Servicio no disponible"})

            db = get_db()
            if db is None:
                return self._json(503, {"ok": False, "error": "Base de datos no disponible"})

            if exceso_limite(db, "vip", ip_h, RATE_LIMIT_IP_MAX, RATE_LIMIT_IP_WINDOW):
                return self._json(
                    429,
                    {"ok": False, "error": "Demasiados intentos. Espera unos minutos."},
                    extra_headers={
                        "Retry-After": "60",
                        "X-RateLimit-Limit": str(RATE_LIMIT_IP_MAX),
                    },
                )

            snap = db.collection("suscriptores_vip").document(clave).get()
            if not snap.exists:
                log.info("VIP clave inválida: %s req=%s", clave[:8], self._req_id())
                time.sleep(0.4)
                return self._json(
                    401,
                    {"ok": False, "error": "Clave inválida"},
                    extra_headers={"WWW-Authenticate": 'VipKey realm="KromoScore"'},
                )

            sub = snap.to_dict() or {}
            if sub.get("activo") is not True:
                log.info("VIP clave desactivada: %s req=%s", clave[:8], self._req_id())
                return self._json(
                    401,
                    {"ok": False, "error": "Clave desactivada"},
                    extra_headers={"WWW-Authenticate": 'VipKey realm="KromoScore"'},
                )

            vence = parsear_fecha(sub.get("vence"))
            if vence is None:
                log.info("VIP clave sin vencimiento: %s req=%s", clave[:8], self._req_id())
                return self._json(
                    401,
                    {"ok": False, "error": "Clave sin fecha de vencimiento"},
                    extra_headers={"WWW-Authenticate": 'VipKey realm="KromoScore"'},
                )

            hoy_dt = ahora()
            if vence < hoy_dt.date():
                log.info("VIP clave vencida: %s (vence %s) req=%s", clave[:8], vence.isoformat(), self._req_id())
                return self._json(
                    401,
                    {"ok": False, "error": "Clave vencida (" + vence.isoformat() + ")"},
                    extra_headers={"WWW-Authenticate": 'VipKey realm="KromoScore"'},
                )

            session_id = str(data.get("session_id", "") or self.headers.get("X-Session-Id", "")).strip()
            if session_id and not SESSION_ID_RE.match(session_id):
                return self._json(400, {"ok": False, "error": "session_id inválido"})
            if not session_id:
                session_id = str(uuid.uuid4())

            device_fp = str(data.get("device_fp", ""))[:128]
            user_agent = self.headers.get("User-Agent", "")

            if accion == "cerrar_otras_sesiones":
                ok_cerrar = _cerrar_otras_sesiones(db, clave, session_id)
                if not ok_cerrar:
                    return self._json(500, {"ok": False, "error": "No se pudieron cerrar las sesiones"})
                log.info("VIP cerrar_otras_sesiones clave=%s req=%s", clave[:8], self._req_id())
                return self._json(200, {
                    "ok": True,
                    "session_id": session_id,
                    "mensaje": "Sesiones cerradas en otros dispositivos",
                })

            sesion_ok, motivo_sesion, total_sesiones = _registrar_sesion(
                db, clave, session_id, ip_h, user_agent, device_fp
            )
            if not sesion_ok:
                log.info("VIP límite de sesiones alcanzado: %s (activas=%d) req=%s", clave[:8], total_sesiones, self._req_id())
                return self._json(
                    403,
                    {
                        "ok": False,
                        "error": (
                            "Tu clave está en uso en otro dispositivo. "
                            "Cierra sesión en el otro dispositivo o espera 5 minutos para que expire. "
                            f"Límite: {MAX_SESIONES_ACTIVAS} dispositivos simultáneos."
                        ),
                        "session_id": session_id,
                        "sesiones_activas": total_sesiones,
                        "max_sesiones": MAX_SESIONES_ACTIVAS,
                    },
                    extra_headers={
                        "X-Kromo-Vip-Sessions": f"{total_sesiones}/{MAX_SESIONES_ACTIVAS}",
                    },
                )

            _registrar_acceso_vip(db, clave)

            fechas = [(hoy_dt + timedelta(days=o)).strftime("%Y-%m-%d") for o in (-1, 0, 1)]
            picks_raw = []
            if FieldFilter is not None:
                picks_raw = [
                    serializar(d)
                    for d in db.collection("matches_vip")
                    .where(filter=FieldFilter("fecha", "in", fechas))
                    .limit(MAX_VIP_PICKS)
                    .stream()
                ]
            picks = _ordenar_picks([p for p in picks_raw if p], fechas[1], fechas[2])

            parlay = None
            for idx, f in enumerate((fechas[1], fechas[2], fechas[0])):
                p = db.collection("parlays_vip").document(f).get()
                if p.exists:
                    parlay = _serializar_parlay(p, es_historico=(idx == 2))
                    break

            return self._json(
                200,
                {
                    "ok": True,
                    "session_id": session_id,
                    "vence": vence.isoformat(),
                    "picks": picks,
                    "parlay": parlay,
                    "sesiones_activas": total_sesiones,
                    "max_sesiones": MAX_SESIONES_ACTIVAS,
                },
                extra_headers={
                    "X-Kromo-Vip-Vence": vence.isoformat(),
                    "X-Kromo-Vip-Sessions": f"{total_sesiones}/{MAX_SESIONES_ACTIVAS}",
                },
            )
        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "error": "JSON inválido"})
        except Exception as ex:
            log.error("VIP error req=%s: %s", self._req_id(), _censurar(ex))
            return self._json(500, {"ok": False, "error": "Error interno. Intenta de nuevo."})
