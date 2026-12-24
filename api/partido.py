# -*- coding: utf-8 -*-
"""
KromoScore · /api/partido?id=GAME_ID — ficha individual de un partido (SEO + verificación pública).
- GET/HEAD ?id=... → devuelve el partido desde Firestore (matches / historial / historial_vip).
- Blindaje VIP: si es_vip (o origen historial_vip con campos VIP) y no pick_gratis y no está
  FINALIZADO, elimina campos privados.
- Desbloqueo post-finalización: si estado == FINALIZADO, expone verificacion_publica.
- CORS whitelist (ALLOWED_ORIGINS env var), ETag ligero, X-Robots-Tag y caché adaptativa por estado.
- Tolera estados vacíos: nunca devuelve 500 por datos.
- v3.1: agrega `es_vip_bloqueado` en `_sanear_partido` (ya lo tenía en el return final;
  ahora también se expone explícitamente en el dict `limpio` para que el frontend lo consuma).
"""
import datetime as dt
import hashlib
import json
import math
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

API_DIR = os.path.dirname(os.path.realpath(__file__))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

try:
    from comun import get_db, limpiar as _comun_limpiar
except ImportError:
    get_db = None
    _comun_limpiar = None

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",")
    if o.strip()
]

ID_RE = re.compile(r"^[A-Za-z0-9_\-]{3,120}$")
COLECCIONES_VALIDAS = ("matches", "historial", "historial_vip")

CAMPOS_VIP_PRIVADOS = (
    "pick_recomendado",
    "tipo_mercado",
    "linea_mercado",
    "edge_pct",
    "justificacion_vip",
    "seccion6_mercados",
    "justificacion_abierta",
    "prob_pick",
    "cuota_mercado",
    "analisis",
    "marcador_estimado",
    "ensemble_meta",
    "cadena_razonamiento_quant",
)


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


def _cache_por_estado(estado: str) -> str:
    est = (estado or "").upper()
    if est == "FINALIZADO":
        return "public, s-maxage=3600, stale-while-revalidate=86400"
    if est == "EN VIVO":
        return "public, s-maxage=20, stale-while-revalidate=40"
    return "public, s-maxage=120, stale-while-revalidate=300"


def _sanear_partido(item, origen: str = "matches"):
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
    if not estado and origen_seguro == "historial_vip" and copia.get("resultado_ia") in ("ACIERTO", "FALLO", "PUSH", "NULO"):
        estado = "FINALIZADO"

    es_vip = bool(copia.get("es_vip")) or (origen_seguro == "historial_vip")
    es_pick_gratis = bool(copia.get("pick_gratis"))
    tiene_campos_vip = any(campo in copia for campo in CAMPOS_VIP_PRIVADOS)
    vip_bloqueado = False

    if estado == "FINALIZADO":
        copia["estado"] = "FINALIZADO"
        copia["desbloqueado_post_final"] = True
        copia["verificacion_publica"] = True
        for campo in ("ensemble_meta", "cadena_razonamiento_quant", "seccion6_mercados"):
            copia.pop(campo, None)
    elif (es_vip and not es_pick_gratis) or (origen_seguro == "historial_vip" and tiene_campos_vip):
        vip_bloqueado = True
        for campo in CAMPOS_VIP_PRIVADOS:
            copia.pop(campo, None)

    limpio = _limpiar_seguro(copia)
    if not isinstance(limpio, dict):
        return None, vip_bloqueado
    limpio["estado_normalizado"] = estado or "PROGRAMADO"
    limpio["es_finalizado"] = estado == "FINALIZADO"
    limpio["es_vip_bloqueado"] = vip_bloqueado
    if estado == "FINALIZADO":
        limpio["desbloqueado_post_final"] = True
        limpio["verificacion_publica"] = True
    return limpio, vip_bloqueado


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload, cache="public, s-maxage=60, stale-while-revalidate=120", head_only=False):
        body = json.dumps(payload, ensure_ascii=False, default=_limpiar_fallback).encode("utf-8")
        etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'

        if not head_only and self.headers.get("If-None-Match") == etag and code == 200:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self._cors_headers()
            self.end_headers()
            return

        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("ETag", etag)
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self._cors_headers()
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match")
            self.send_header("Access-Control-Max-Age", "86400")
            self.end_headers()
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def do_POST(self):
        self._json(405, {"ok": False, "error": "Método no permitido"}, cache="no-store")

    def do_HEAD(self):
        self._handle_read(head_only=True)

    def do_GET(self):
        self._handle_read(head_only=False)

    def _handle_read(self, head_only: bool):
        try:
            qs = parse_qs(urlparse(self.path).query)
            gid = (qs.get("id") or [""])[0].strip()
            if not gid or not ID_RE.match(gid):
                return self._json(400, {"ok": False, "error": "ID inválido"}, cache="no-store", head_only=head_only)

            if not callable(get_db):
                return self._json(503, {"ok": False, "error": "Base de datos no disponible"}, cache="no-store", head_only=head_only)

            db = get_db()
            if db is None:
                return self._json(503, {"ok": False, "error": "Base de datos no disponible"}, cache="no-store", head_only=head_only)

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
                return self._json(404, {"ok": False, "error": "Partido no encontrado"}, cache="no-store", head_only=head_only)

            partido, vip_bloqueado = _sanear_partido(data, origen=origen or "matches")
            if not partido:
                return self._json(404, {"ok": False, "error": "Partido no encontrado"}, cache="no-store", head_only=head_only)

            cache = "no-store" if (origen == "historial_vip" or vip_bloqueado) else _cache_por_estado(
                partido.get("estado_normalizado", "")
            )
            return self._json(
                200,
                {
                    "ok": True,
                    "origen": origen,
                    "partido": partido,
                },
                cache=cache,
                head_only=head_only,
            )
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"}, cache="no-store", head_only=head_only)
