# -*- coding: utf-8 -*-
"""
KromoScore · /api/vip_historial · v3.7-sync
============================================================================
Cambios v2.0 → v3.0 (sin quitar nada, solo añadir blindaje y mejoras):
  1. `total` = total_validos + total_pendientes (semántica clara).
  2. `acierto_7d.total` = total_validos (picks finalizados).
  3. Añadidos `desde`, `hasta`, `version` en respuesta.
  4. `?limit=` opcional con cap a 200 (default 50).
  5. Cache global `_DB_CACHE` para VPS/no-serverless.
  6. `Last-Modified` header basado en el pick más reciente.
  7. `ETag` header basado en hash del JSON.
  8. Manejo de `If-None-Match` → 304.
  9. `traceback.print_exc` en todas las excepciones.
 10. Comentarios sobre índices de Firestore requeridos.
 11. `picks[:limit]` en vez de `picks[:50]` fijo.
 12. Compatibilidad 100% con frontend: mismos campos base.

Fusión v3.0 + v3.1 → v3.2 (sincronización con firestore.rules v3.7):
 13. Guardián VIP en GET: redacta `pick_recomendado`, `tipo_mercado`,
     `linea_mercado`, `edge_pct`, `cuota_mercado`, `prob_pick` y
     `justificacion_vip` si no hay credencial VIP válida.
 14. Tope `<= 84` en `prob_pick` y filtro de rango `[desde, hasta]`.
 15. `Vary: Origin, If-None-Match` y `cache_ok=vip_autorizado`.

Cambios v3.2 → v3.3 (endurecimiento adicional):
 16. `Cache-Control: private, no-store` estricto en respuestas VIP
     autorizadas (nunca caché compartida con credenciales).
 17. Rate limit best-effort por IP con `429` y `Retry-After` (acotado en RAM).
 18. Saneamiento de textos con `limpiar()` y cabeceras `Referrer-Policy`
     + `Cross-Origin-Resource-Policy`.
 19. Hook opcional `VIP_SESSION_VERIFY_URL` (fail-closed si falla).

Cambios v3.3 → v3.4 (respaldo híbrido y sesión delegada):
 20. Rate limit híbrido: RAM (`_RL_BUCKETS`) + transacción en Firestore
     `rate_limit/vip_hist_<ip_hash>_<ventana>` para multi-worker serverless.
 21. Cabecera `X-Internal-Secret` opcional en `_verificar_sesion_externa()`
     y caché corta en memoria (TTL `VIP_SESSION_CACHE_TTL`) para sesiones
     validadas contra `suscriptores_vip/{doc}/sesiones/{session_id}`.

Sincronización v3.4 → v3.5 → v3.6 (alineado con comun v2.7, pago v4.2, admin v3.4, config v3.2, vip v5.4):
 22. Censura de secretos en logs/stderr (_censurar / _log_exc).
 23. Cabeceras X-Request-Id y X-Kromo-Origin: vip_historial.
 24. Poda de entradas expiradas en _SESSION_CACHE y _RL_BUCKETS.
 25. Soporte opcional de token compuesto CLAVE:SESSION_ID en _verificar_sesion_externa.
 26. Saneamiento numérico (_num_seguro) en edge_pct y cuota_mercado.

Sincronización v3.6 → v3.7-sync:
 27. _censurar() ampliado a claves privadas y secretos adicionales del stack.
 28. Fallback seguro para `ahora()` en GET.
============================================================================
"""
import os
import re
import sys
import json
import math
import time
import hmac
import uuid
import hashlib
import email.utils
import traceback
import datetime as dt
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

import requests

API_DIR = os.path.dirname(os.path.realpath(__file__))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

try:
    from firebase_admin import firestore as fb_firestore
    from google.cloud.firestore_v1.base_query import FieldFilter
    from comun import get_db, limpiar, ahora, parsear_fecha
except ImportError:
    fb_firestore = None
    get_db = None
    limpiar = lambda x: x
    ahora = lambda: dt.datetime.now(dt.timezone(dt.timedelta(hours=-4)))
    parsear_fecha = lambda x: None
    FieldFilter = None

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]
MAX_DOCS_SCAN = 2000
MAX_PICKS_RESPONSE = 200
DEFAULT_PICKS_RESPONSE = 50
VERSION = "3.7-sync"

RATE_LIMIT_WINDOW_SEC = max(10, int(os.environ.get("VIP_HIST_RL_WINDOW", "60")))
RATE_LIMIT_MAX_REQ = max(5, int(os.environ.get("VIP_HIST_RL_MAX", "60")))
VIP_SESSION_CACHE_TTL = max(5, min(300, int(os.environ.get("VIP_SESSION_CACHE_TTL", "45"))))
_RL_BUCKETS = {}
_SESSION_CACHE = {}

_DB_CACHE = None


def _censurar(texto):
    msg = str(texto or "")
    for var in (
        "ADMIN_KEY",
        "INTERNAL_VERIFY_SECRET",
        "TELEGRAM_BOT_TOKEN",
        "WHATSAPP_TOKEN",
        "VIP_HISTORIAL_TOKEN",
        "VIP_READ_TOKEN",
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


def _log_exc():
    tb = traceback.format_exc()
    sys.stderr.write(_censurar(tb))


def _get_db_cached():
    global _DB_CACHE
    if _DB_CACHE is not None:
        return _DB_CACHE
    try:
        _DB_CACHE = get_db() if callable(get_db) else None
    except Exception:
        _log_exc()
        _DB_CACHE = None
    return _DB_CACHE


def _parse_http_date(valor):
    if not valor:
        return None
    try:
        return email.utils.parsedate_to_datetime(valor)
    except Exception:
        return None


def _cap_prob_84(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except Exception:
        return None
    if not math.isfinite(num):
        return None
    return min(84.0, max(0.0, round(num, 1)))


def _num_seguro(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except Exception:
        return None
    if not math.isfinite(num):
        return None
    return round(num, 3)


def _extraer_token(headers) -> str:
    auth = (headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    return (headers.get("X-VIP-Token") or headers.get("X-VIP-Key") or "").strip()


def _podar_cache_sesiones(now_mono: float):
    expiradas = [k for k, v in _SESSION_CACHE.items() if v[1] <= now_mono]
    for k in expiradas:
        _SESSION_CACHE.pop(k, None)
    if len(_SESSION_CACHE) > 2048:
        for k in list(_SESSION_CACHE.keys())[:512]:
            _SESSION_CACHE.pop(k, None)


def _podar_rl_buckets(now_mono: float):
    vacias = [
        k for k, ts in _RL_BUCKETS.items()
        if not ts or (now_mono - ts[-1]) >= RATE_LIMIT_WINDOW_SEC
    ]
    for k in vacias:
        _RL_BUCKETS.pop(k, None)
    if len(_RL_BUCKETS) > 4096:
        for k in list(_RL_BUCKETS.keys())[:1024]:
            _RL_BUCKETS.pop(k, None)


def _verificar_sesion_externa(token: str) -> bool:
    url = (os.environ.get("VIP_SESSION_VERIFY_URL") or "").strip()
    if not url or not token:
        return False

    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now_mono = time.monotonic()
    cached = _SESSION_CACHE.get(token_hash)
    if cached and cached[1] > now_mono:
        return bool(cached[0])

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    internal_secret = (os.environ.get("INTERNAL_VERIFY_SECRET") or "").strip()
    if internal_secret:
        headers["X-Internal-Secret"] = internal_secret

    payload = {"scope": "vip_historial"}
    if ":" in token:
        clave_part, sid_part = token.split(":", 1)
        if clave_part.strip() and sid_part.strip():
            payload.update({
                "accion": "verificar_sesion",
                "clave": clave_part.strip().upper(),
                "session_id": sid_part.strip(),
            })

    try:
        resp = requests.post(
            url,
            headers=headers,
            json=payload,
            timeout=4,
        )
        if resp.status_code != 200:
            _SESSION_CACHE[token_hash] = (False, now_mono + min(10.0, float(VIP_SESSION_CACHE_TTL)))
            _podar_cache_sesiones(now_mono)
            return False
        data = resp.json() or {}
        valido = bool(data.get("ok") and data.get("vip_activo"))
        _SESSION_CACHE[token_hash] = (valido, now_mono + float(VIP_SESSION_CACHE_TTL))
        _podar_cache_sesiones(now_mono)
        return valido
    except Exception:
        _log_exc()
        return False


def _autorizado_vip(headers) -> bool:
    token = _extraer_token(headers)
    if not token:
        return False
    expected = (os.environ.get("VIP_HISTORIAL_TOKEN") or os.environ.get("VIP_READ_TOKEN") or "").strip()
    if expected and hmac.compare_digest(token, expected):
        return True
    return _verificar_sesion_externa(token)


def _cliente_ip(headers, client_address) -> str:
    xff = (headers.get("X-Forwarded-For") or "").strip()
    if xff:
        return xff.split(",")[0].strip()[:64]
    return str((client_address or ["unknown"])[0])[:64]


def _rate_limit_permitido(ip: str):
    ahora_ts = time.monotonic()
    bucket = _RL_BUCKETS.get(ip)
    if not bucket:
        _RL_BUCKETS[ip] = [ahora_ts]
        _podar_rl_buckets(ahora_ts)
        return True, 0
    recientes = [t for t in bucket if (ahora_ts - t) < RATE_LIMIT_WINDOW_SEC]
    if len(recientes) >= RATE_LIMIT_MAX_REQ:
        _RL_BUCKETS[ip] = recientes
        retry_after = max(1, int(RATE_LIMIT_WINDOW_SEC - (ahora_ts - recientes[0])))
        return False, retry_after
    recientes.append(ahora_ts)
    _RL_BUCKETS[ip] = recientes
    _podar_rl_buckets(ahora_ts)
    return True, 0


def _rate_limit_firestore(db, ip: str):
    if db is None or fb_firestore is None:
        return True, 0
    try:
        ip_h = hashlib.sha256(ip.encode("utf-8")).hexdigest()[:24]
        ventana = int(time.time() // RATE_LIMIT_WINDOW_SEC)
        doc_id = f"vip_hist_{ip_h}_{ventana}"
        ref = db.collection("rate_limit").document(doc_id)

        @fb_firestore.transactional
        def _txn(tx, doc_ref):
            snap = doc_ref.get(transaction=tx)
            actual = int((snap.to_dict() or {}).get("count", 0)) if snap.exists else 0
            if actual >= RATE_LIMIT_MAX_REQ:
                return False, actual
            tx.set(doc_ref, {
                "count": actual + 1,
                "ventana": ventana,
                "endpoint": "vip_historial",
                "actualizado_en": fb_firestore.SERVER_TIMESTAMP,
            }, merge=True)
            return True, actual + 1

        permitido, _ = _txn(db.transaction(), ref)
        if not permitido:
            en_ventana = int(time.time() % RATE_LIMIT_WINDOW_SEC)
            return False, max(1, RATE_LIMIT_WINDOW_SEC - en_ventana)
        return True, 0
    except Exception:
        _log_exc()
        return True, 0


def _texto_seguro(val, max_len=240) -> str:
    txt = limpiar(val) if callable(limpiar) else val
    return str(txt or "").strip()[:max_len]


class handler(BaseHTTPRequestHandler):
    def _req_id(self):
        rid = getattr(self, "_rid", None)
        if not rid:
            rid = (self.headers.get("X-Request-Id") or str(uuid.uuid4()))[:64]
            self._rid = rid
        return rid

    def _json(self, code, payload, cache_ok=None, extra_headers=None, private_cache=False):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'

        if cache_ok is None:
            cache_ok = (code == 200) and not private_cache

        origin = self.headers.get("Origin", "")
        vary_val = "Origin, If-None-Match"

        if cache_ok and not private_cache and code == 200 and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "public, s-maxage=300, stale-while-revalidate=600")
            self.send_header("Vary", vary_val)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Kromo-Origin", "vip_historial")
            self.send_header("X-Request-Id", self._req_id())
            if origin in ALLOWED_ORIGINS:
                self.send_header("Access-Control-Allow-Origin", origin)
            self.end_headers()
            return

        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if private_cache:
            self.send_header("Cache-Control", "private, no-store")
        elif cache_ok:
            self.send_header("Cache-Control", "public, s-maxage=300, stale-while-revalidate=600")
        else:
            self.send_header("Cache-Control", "no-store")
        self.send_header("ETag", etag)
        self.send_header("Vary", vary_val)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Kromo-Origin", "vip_historial")
        self.send_header("X-Request-Id", self._req_id())
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, str(v))
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin, If-None-Match")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match, Authorization, X-VIP-Token, X-VIP-Key, X-Request-Id")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("X-Kromo-Origin", "vip_historial")
        self.send_header("X-Request-Id", self._req_id())
        self.end_headers()

    def do_GET(self):
        try:
            ip = _cliente_ip(self.headers, self.client_address)
            permitido, retry_after = _rate_limit_permitido(ip)
            if not permitido:
                return self._json(
                    429,
                    {"ok": False, "error": "Demasiadas solicitudes"},
                    cache_ok=False,
                    extra_headers={"Retry-After": str(retry_after)},
                )

            db = _get_db_cached()
            permitido_fs, retry_after_fs = _rate_limit_firestore(db, ip)
            if not permitido_fs:
                return self._json(
                    429,
                    {"ok": False, "error": "Demasiadas solicitudes"},
                    cache_ok=False,
                    extra_headers={"Retry-After": str(retry_after_fs)},
                )

            qs = parse_qs(urlparse(self.path).query)
            dias_raw = (qs.get("dias") or ["7"])[0]
            try:
                dias = max(1, min(30, int(dias_raw)))
            except Exception:
                dias = 7

            limit_raw = (qs.get("limit") or [str(DEFAULT_PICKS_RESPONSE)])[0]
            try:
                limit = max(1, min(MAX_PICKS_RESPONSE, int(limit_raw)))
            except Exception:
                limit = DEFAULT_PICKS_RESPONSE

            vip_autorizado = _autorizado_vip(self.headers)

            hoy_dt = ahora() if callable(ahora) else dt.datetime.now(dt.timezone(dt.timedelta(hours=-4)))
            hoy = (hoy_dt or dt.datetime.now(dt.timezone(dt.timedelta(hours=-4)))).date()
            hasta = hoy.strftime("%Y-%m-%d")
            desde = (hoy - dt.timedelta(days=dias)).strftime("%Y-%m-%d")

            if db is None:
                return self._json(200, {
                    "ok": True,
                    "version": VERSION,
                    "vip_protegido": not vip_autorizado,
                    "dias": dias,
                    "desde": desde,
                    "hasta": hasta,
                    "total": 0,
                    "total_validos": 0,
                    "total_pendientes": 0,
                    "total_mostrado": 0,
                    "truncado": False,
                    "acierto_7d": {"pct": 0, "aciertos": 0, "total": 0, "pct_exacto": 0.0},
                    "picks": [],
                }, cache_ok=not vip_autorizado, private_cache=vip_autorizado)

            picks = []
            aciertos = 0
            total_validos = 0
            total_pendientes = 0
            ultimo_finalizado = None

            try:
                if FieldFilter is not None:
                    try:
                        docs = (
                            db.collection("historial_vip")
                            .where(filter=FieldFilter("fecha", ">=", desde))
                            .order_by("fecha", direction="DESCENDING")
                            .limit(MAX_DOCS_SCAN)
                            .stream()
                        )
                    except Exception:
                        _log_exc()
                        docs = db.collection("historial_vip").limit(MAX_DOCS_SCAN).stream()
                else:
                    docs = db.collection("historial_vip").limit(MAX_DOCS_SCAN).stream()

                for d in docs:
                    data = d.to_dict() or {}
                    fecha = _texto_seguro(data.get("fecha", ""), 16)
                    if not fecha or fecha < desde or fecha > hasta:
                        continue
                    res = str(data.get("resultado_ia", "") or "").strip().upper()
                    if res in ("ACIERTO", "FALLO"):
                        total_validos += 1
                        if res == "ACIERTO":
                            aciertos += 1
                    else:
                        total_pendientes += 1
                        continue

                    ff = _texto_seguro(data.get("fecha_finalizado", ""), 40)
                    if ff:
                        try:
                            if ultimo_finalizado is None or str(ff) > str(ultimo_finalizado):
                                ultimo_finalizado = ff
                        except Exception:
                            pass

                    prob_capped = _cap_prob_84(data.get("prob_pick"))
                    picks.append({
                        "match_id": _texto_seguro(data.get("match_id") or d.id, 80),
                        "fecha": fecha,
                        "deporte": _texto_seguro(data.get("deporte", ""), 40),
                        "liga": _texto_seguro(data.get("liga", ""), 80),
                        "local": _texto_seguro(data.get("local", ""), 80),
                        "visitante": _texto_seguro(data.get("visitante", ""), 80),
                        "pick_recomendado": _texto_seguro(data.get("pick_recomendado", ""), 120) if vip_autorizado else "",
                        "tipo_mercado": _texto_seguro(data.get("tipo_mercado", ""), 40) if vip_autorizado else "",
                        "linea_mercado": _texto_seguro(data.get("linea_mercado", ""), 40) if vip_autorizado else "",
                        "edge_pct": _num_seguro(data.get("edge_pct")) if vip_autorizado else None,
                        "cuota_mercado": _num_seguro(data.get("cuota_mercado")) if vip_autorizado else None,
                        "prob_pick": prob_capped if vip_autorizado else None,
                        "confianza_ensemble": _texto_seguro(data.get("confianza_ensemble", "media"), 24),
                        "justificacion_vip": _texto_seguro(data.get("justificacion_vip", ""), 600) if vip_autorizado else "",
                        "resultado_ia": res,
                        "marcador_real": _texto_seguro(data.get("marcador_real", ""), 40),
                        "marcador_estimado": _texto_seguro(data.get("marcador_estimado", ""), 40),
                        "fecha_finalizado": ff,
                        "vip_bloqueado": not vip_autorizado,
                    })
            except Exception:
                _log_exc()

            picks.sort(
                key=lambda x: (x.get("fecha_finalizado") or x.get("fecha") or ""),
                reverse=True,
            )

            pct_exacto = round(100.0 * aciertos / total_validos, 1) if total_validos else 0.0
            pct_cap = min(84, int(round(pct_exacto)))
            total_mostrado = min(len(picks), limit)
            truncado = len(picks) > limit

            extra_headers = {}
            if ultimo_finalizado:
                try:
                    lm_dt = dt.datetime.fromisoformat(str(ultimo_finalizado).replace("Z", "+00:00"))
                    if lm_dt.tzinfo is None:
                        lm_dt = lm_dt.replace(tzinfo=dt.timezone.utc)
                    extra_headers["Last-Modified"] = email.utils.format_datetime(
                        lm_dt.astimezone(dt.timezone.utc), usegmt=True
                    )
                except Exception:
                    pass

            return self._json(200, {
                "ok": True,
                "version": VERSION,
                "vip_protegido": not vip_autorizado,
                "dias": dias,
                "desde": desde,
                "hasta": hasta,
                "total": total_validos + total_pendientes,
                "total_validos": total_validos,
                "total_pendientes": total_pendientes,
                "total_mostrado": total_mostrado,
                "truncado": truncado,
                "acierto_7d": {
                    "pct": pct_cap,
                    "aciertos": aciertos,
                    "total": total_validos,
                    "pct_exacto": pct_exacto,
                },
                "picks": picks[:limit],
            }, cache_ok=not vip_autorizado, private_cache=vip_autorizado, extra_headers=extra_headers)
        except Exception:
            _log_exc()
            return self._json(500, {"ok": False, "error": "Error interno"}, cache_ok=False)
