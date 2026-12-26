# -*- coding: utf-8 -*-
"""
KromoScore · /api/vip_historial · v3.0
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
============================================================================
"""
import os
import sys
import json
import time
import hashlib
import email.utils
import traceback
import datetime as dt
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

API_DIR = os.path.dirname(os.path.realpath(__file__))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

try:
    from google.cloud.firestore_v1.base_query import FieldFilter
    from comun import get_db, limpiar, ahora, parsear_fecha
except ImportError:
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
VERSION = "3.0"

_DB_CACHE = None


def _get_db_cached():
    global _DB_CACHE
    if _DB_CACHE is not None:
        return _DB_CACHE
    try:
        _DB_CACHE = get_db() if callable(get_db) else None
    except Exception:
        traceback.print_exc(file=sys.stderr)
        _DB_CACHE = None
    return _DB_CACHE


def _parse_http_date(valor):
    if not valor:
        return None
    try:
        return email.utils.parsedate_to_datetime(valor)
    except Exception:
        return None


class handler(BaseHTTPRequestHandler):
    def _json(self, code, payload, cache_ok=None, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'

        if cache_ok is None:
            cache_ok = (code == 200)

        if cache_ok and code == 200 and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "public, s-maxage=300, stale-while-revalidate=600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            origin = self.headers.get("Origin", "")
            if origin in ALLOWED_ORIGINS:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.end_headers()
            return

        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if cache_ok:
            self.send_header("Cache-Control", "public, s-maxage=300, stale-while-revalidate=600")
        else:
            self.send_header("Cache-Control", "no-store")
        self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, str(v))
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_GET(self):
        try:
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

            db = _get_db_cached()

            hoy = ahora().date()
            hasta = hoy.strftime("%Y-%m-%d")
            desde = (hoy - dt.timedelta(days=dias)).strftime("%Y-%m-%d")

            if db is None:
                return self._json(200, {
                    "ok": True,
                    "version": VERSION,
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
                })

            picks = []
            aciertos = 0
            total_validos = 0
            total_pendientes = 0
            ultimo_finalizado = None

            try:
                if FieldFilter is not None:
                    try:
                        # Requiere índice compuesto en Firestore para historial_vip.fecha
                        # (single-field index con order_by DESCENDING es automático)
                        docs = (
                            db.collection("historial_vip")
                            .where(filter=FieldFilter("fecha", ">=", desde))
                            .order_by("fecha", direction="DESCENDING")
                            .limit(MAX_DOCS_SCAN)
                            .stream()
                        )
                    except Exception:
                        traceback.print_exc(file=sys.stderr)
                        docs = db.collection("historial_vip").limit(MAX_DOCS_SCAN).stream()
                else:
                    docs = db.collection("historial_vip").limit(MAX_DOCS_SCAN).stream()

                for d in docs:
                    data = d.to_dict() or {}
                    fecha = str(data.get("fecha", ""))
                    if fecha < desde:
                        continue
                    res = str(data.get("resultado_ia", "") or "").strip().upper()
                    if res in ("ACIERTO", "FALLO"):
                        total_validos += 1
                        if res == "ACIERTO":
                            aciertos += 1
                    else:
                        total_pendientes += 1
                        continue

                    ff = data.get("fecha_finalizado", "")
                    if ff:
                        try:
                            if ultimo_finalizado is None or str(ff) > str(ultimo_finalizado):
                                ultimo_finalizado = ff
                        except Exception:
                            pass

                    picks.append({
                        "match_id": data.get("match_id") or d.id,
                        "fecha": fecha,
                        "deporte": data.get("deporte", ""),
                        "liga": data.get("liga", ""),
                        "local": data.get("local", ""),
                        "visitante": data.get("visitante", ""),
                        "pick_recomendado": data.get("pick_recomendado", ""),
                        "tipo_mercado": data.get("tipo_mercado", ""),
                        "linea_mercado": data.get("linea_mercado", ""),
                        "edge_pct": data.get("edge_pct"),
                        "cuota_mercado": data.get("cuota_mercado"),
                        "prob_pick": data.get("prob_pick"),
                        "confianza_ensemble": data.get("confianza_ensemble", "media"),
                        "justificacion_vip": data.get("justificacion_vip", ""),
                        "resultado_ia": res,
                        "marcador_real": data.get("marcador_real", ""),
                        "marcador_estimado": data.get("marcador_estimado", ""),
                        "fecha_finalizado": ff,
                    })
            except Exception:
                traceback.print_exc(file=sys.stderr)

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
            }, extra_headers=extra_headers)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"}, cache_ok=False)
