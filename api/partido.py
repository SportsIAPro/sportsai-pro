# -*- coding: utf-8 -*-
"""
KromoScore · /api/partido · v5.1-sync
============================================================================
Ficha individual de un partido (SEO + verificación pública).
GET/HEAD ?id=GAME_ID → devuelve el partido desde Firestore
(matches / historial / historial_vip).

Cambios v4.0 → v5.0 (sin quitar nada, solo añadir blindaje y mejoras):
  1. Cache en memoria (_MEM_CACHE) con TTL 30s + bypass ?nocache=1.
  2. X-Kromo-Origin header (match/historial/historial_vip/mem_cache/error).
  3. bypass_cache param en _json() → Cache-Control: no-store.
  4. verificacion_publica solo si FINALIZADO + resultado_ia presente.
  5. Defaults prob_local/empate/visitante/max=0 si faltan.
  6. Rate limit por IP (60/h) vía comun.exceso_limite.
  7. get_db() con try/except + log específico.
  8. Comentarios explicativos de cada decisión.

Sincronización v5.0 → v5.1-sync (alineado con comun v4.2-sync, partidos v4.1-sync, vercel v2.5-Hobby-sync):
  9. Censura de secretos (_censurar / _log_exc) en trazas stderr.
 10. Eliminación de `_cache_hdr` del payload JSON público.
 11. Cabeceras X-Request-Id y Referrer-Policy: no-referrer.
 12. Manejo de BrokenPipeError / ConnectionResetError al escribir respuesta.
============================================================================
"""
import datetime as dt
import hashlib
import json
import math
import os
import re
import sys
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

API_DIR = os.path.dirname(os.path.realpath(__file__))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

try:
    from comun import get_db, limpiar as _comun_limpiar, exceso_limite, ip_hash
except ImportError:
    get_db = None
    _comun_limpiar = None
    exceso_limite = lambda *a, **k: False
    ip_hash = lambda h: "desconocida"

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",")
    if o.strip()
]

ID_RE = re.compile(r"^[A-Za-z0-9_\-À-ÿ]{3,120}$")
COLECCIONES_VALIDAS = ("matches", "historial", "historial_vip")

CAMPOS_VIP_PRIVADOS = (
    "pick_recomendado",
    "tipo_mercado",
    "linea_mercado",
    "edge_pct",
    "justificacion_vip",
    "justificacion_abierta",
    "seccion6_mercados",
    "prob_pick",
    "cuota_mercado",
    "analisis",
    "marcador_estimado",
    "ensemble_meta",
    "cadena_razonamiento_quant",
)

CAMPOS_FINALIZADO_PRIVADOS = (
    "analisis",
    "justificacion_vip",
    "justificacion_abierta",
    "seccion6_mercados",
    "cadena_razonamiento_quant",
    "ensemble_meta",
    "cuota_mercado",
    "prob_pick",
    "stake_unidades",
)

_MEM_CACHE = {}
_MEM_TTL = 30.0
_RATE_LIMIT_MAX = 60
_RATE_LIMIT_WINDOW = 3600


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


def _log_exc():
    sys.stderr.write(_censurar(traceback.format_exc()))


def _cache_get(key, bypass=False):
    if bypass:
        return None
    entry = _MEM_CACHE.get(key)
    if entry and (time.monotonic() - entry["ts"]) < _MEM_TTL:
        return entry["val"]
    return None


def _cache_set(key, val):
    if len(_MEM_CACHE) > 96:
        _MEM_CACHE.clear()
    _MEM_CACHE[key] = {"ts": time.monotonic(), "val": val}
    return val


def _limpiar_fallback(valor):
    if valor is None or isinstance(valor, (bool, str, int)):
        return valor
    if isinstance(valor, float):
        return None if (math.isnan(valor) or math.isinf(valor)) else valor
    if isinstance(valor, (dt.datetime, dt.date)):
        return valor.isoformat()
    if isinstance(valor, bytes):
        return valor.decode("utf-8", errors="ignore")
    if isinstance(valor, dict):
        return {str(k): _limpiar_fallback(v) for k, v in valor.items()}
    if isinstance(valor, (list, tuple, set)):
        return [_limpiar_fallback(v) for v in valor]
    return str(valor)


def _limpiar_seguro(valor):
    if callable(_comun_limpiar):
        try:
            limpio = _comun_limpiar(valor)
            return _limpiar_fallback(limpio)
        except Exception:
            pass
    return _limpiar_fallback(valor)


def _cache_por_estado(estado):
    est = (estado or "").upper()
    if est == "FINALIZADO":
        return "public, s-maxage=3600, stale-while-revalidate=86400"
    if est == "EN VIVO":
        return "public, s-maxage=20, stale-while-revalidate=40"
    return "public, s-maxage=120, stale-while-revalidate=300"


def _sanear_partido(item, origen="matches"):
    if not isinstance(item, dict):
        return None, False
    origen_seguro = origen if origen in COLECCIONES_VALIDAS else "matches"
    copia = dict(item)
    copia.pop("actualizado_en", None)

    gid = str(copia.get("id") or copia.get("game_id") or "").strip()
    if gid:
        copia["id"] = gid
        copia["game_id"] = gid

    estado = str(copia.get("estado") or "").strip().upper()
    resultado = str(copia.get("resultado_ia") or "").strip().upper()
    if not estado and origen_seguro == "historial_vip" and resultado in ("ACIERTO", "FALLO", "PUSH", "NULO"):
        estado = "FINALIZADO"

    es_vip = bool(copia.get("es_vip")) or (origen_seguro == "historial_vip")
    es_pick_gratis = bool(copia.get("pick_gratis"))
    tiene_campos_vip = any(campo in copia for campo in CAMPOS_VIP_PRIVADOS)
    vip_bloqueado = False

    if estado == "FINALIZADO":
        copia["estado"] = "FINALIZADO"
        copia["desbloqueado_post_final"] = True
        copia["verificacion_publica"] = bool(resultado)
        for campo in CAMPOS_FINALIZADO_PRIVADOS:
            copia.pop(campo, None)
    elif (es_vip and not es_pick_gratis) or (origen_seguro == "historial_vip" and tiene_campos_vip):
        vip_bloqueado = True
        for campo in CAMPOS_VIP_PRIVADOS:
            copia.pop(campo, None)
        copia["tipo_mercado"] = ""
        copia["linea_mercado"] = ""
    else:
        if es_pick_gratis:
            copia.pop("justificacion_vip", None)
            copia.pop("seccion6_mercados", None)

    limpio = _limpiar_seguro(copia)
    if not isinstance(limpio, dict):
        return None, vip_bloqueado

    if estado:
        estado_norm = estado
    elif origen_seguro == "historial_vip":
        estado_norm = "PENDIENTE"
    else:
        estado_norm = "PROGRAMADO"

    limpio["estado_normalizado"] = estado_norm
    limpio["es_finalizado"] = estado == "FINALIZADO"
    limpio["es_vip_bloqueado"] = vip_bloqueado
    if estado == "FINALIZADO":
        limpio["desbloqueado_post_final"] = True
        limpio["verificacion_publica"] = bool(resultado)
    for k in ("prob_local", "prob_empate", "prob_visitante", "prob_max"):
        if k not in limpio:
            limpio[k] = 0
    return limpio, vip_bloqueado


class handler(BaseHTTPRequestHandler):
    def _req_id(self):
        rid = getattr(self, "_rid", None)
        if not rid:
            rid = (self.headers.get("X-Request-Id") or str(uuid.uuid4()))[:64]
            self._rid = rid
        return rid

    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload, cache="public, s-maxage=60, stale-while-revalidate=120", head_only=False, origen_hdr="match", bypass_cache=False):
        payload_limpio = {k: v for k, v in payload.items() if k != "_cache_hdr"} if isinstance(payload, dict) else payload
        body = json.dumps(payload_limpio, ensure_ascii=False, default=_limpiar_fallback).encode("utf-8")
        etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'
        cache_final = "no-store" if bypass_cache else cache

        if not head_only and self.headers.get("If-None-Match") == etag and code == 200:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_final)
            self.send_header("X-Kromo-Origin", origen_hdr)
            self.send_header("X-Request-Id", self._req_id())
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self._cors_headers()
            self.end_headers()
            return

        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_final)
        self.send_header("ETag", etag)
        self.send_header("X-Kromo-Origin", origen_hdr)
        self.send_header("X-Request-Id", self._req_id())
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self._cors_headers()
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match, X-Request-Id")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("X-Request-Id", self._req_id())
            self.end_headers()
        except Exception:
            _log_exc()

    def do_POST(self):
        self._json(405, {"ok": False, "error": "Método no permitido"}, cache="no-store", origen_hdr="error")

    def do_HEAD(self):
        self._handle_read(head_only=True)

    def do_GET(self):
        self._handle_read(head_only=False)

    def _handle_read(self, head_only):
        try:
            qs = parse_qs(urlparse(self.path).query)
            gid = (qs.get("id") or [""])[0].strip()
            bypass_cache = (qs.get("nocache") or ["0"])[0].strip() in ("1", "true", "yes")
            if not gid or not ID_RE.match(gid):
                return self._json(400, {"ok": False, "error": "ID inválido"}, cache="no-store", head_only=head_only, origen_hdr="error")

            try:
                db = get_db() if callable(get_db) else None
            except Exception:
                _log_exc()
                db = None
            if db is None:
                return self._json(503, {"ok": False, "error": "Base de datos no disponible"}, cache="no-store", head_only=head_only, origen_hdr="error")

            if callable(ip_hash) and callable(exceso_limite):
                try:
                    if exceso_limite(db, "partido_ip", ip_hash(self.headers), _RATE_LIMIT_MAX, _RATE_LIMIT_WINDOW):
                        return self._json(429, {"ok": False, "error": "Demasiadas solicitudes"}, cache="no-store", head_only=head_only, origen_hdr="error")
                except Exception:
                    pass

            cache_key = f"partido_{gid}"
            cached = _cache_get(cache_key, bypass=bypass_cache)
            if cached is not None:
                return self._json(200, cached, cache=cached.get("_cache_hdr", "public, s-maxage=60"), head_only=head_only, origen_hdr="mem_cache", bypass_cache=bypass_cache)

            origen = None
            data = None
            for col in COLECCIONES_VALIDAS:
                try:
                    snap = db.collection(col).document(gid).get()
                    if snap.exists:
                        origen = col
                        data = snap.to_dict() or {}
                        break
                except Exception:
                    continue

            if data is None:
                return self._json(404, {"ok": False, "error": "Partido no encontrado"}, cache="no-store", head_only=head_only, origen_hdr="error")

            partido, vip_bloqueado = _sanear_partido(data, origen=origen or "matches")
            if not partido:
                return self._json(404, {"ok": False, "error": "Partido no encontrado"}, cache="no-store", head_only=head_only, origen_hdr="error")

            if origen == "historial_vip" or vip_bloqueado:
                cache = "no-store"
            else:
                cache = _cache_por_estado(partido.get("estado_normalizado", ""))

            payload = {
                "ok": True,
                "origen": origen,
                "partido": partido,
                "_cache_hdr": cache,
            }
            if not (origen == "historial_vip" or vip_bloqueado):
                _cache_set(cache_key, payload)
            return self._json(200, payload, cache=cache, head_only=head_only, origen_hdr=origen or "match", bypass_cache=bypass_cache)
        except Exception:
            _log_exc()
            return self._json(500, {"ok": False, "error": "Error interno"}, cache="no-store", head_only=head_only, origen_hdr="error")
