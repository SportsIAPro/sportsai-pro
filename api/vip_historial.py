# -*- coding: utf-8 -*-
"""
KromoScore · /api/vip_historial (v1.2)
- GET ?dias=7 → últimos N días de picks VIP finalizados
- Optimización: filtra en Firestore por `fecha >= desde` con límite y fallback seguro.
- CORS con whitelist (ALLOWED_ORIGINS env var)
"""
import os
import sys
import json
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
MAX_DOCS_SCAN = 500


class handler(BaseHTTPRequestHandler):
    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "public, s-maxage=300, stale-while-revalidate=600")
        self.send_header("X-Content-Type-Options", "nosniff")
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
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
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

            db = get_db()
            if db is None:
                return self._json(200, {
                    "ok": True,
                    "dias": dias,
                    "total": 0,
                    "acierto_7d": {"pct": 0, "aciertos": 0, "total": 0},
                    "picks": [],
                })

            hoy = ahora().date()
            desde = (hoy - dt.timedelta(days=dias)).strftime("%Y-%m-%d")

            picks = []
            aciertos = 0
            total = 0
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
                        docs = db.collection("historial_vip").limit(MAX_DOCS_SCAN).stream()
                else:
                    docs = db.collection("historial_vip").limit(MAX_DOCS_SCAN).stream()

                for d in docs:
                    data = d.to_dict() or {}
                    fecha = str(data.get("fecha", ""))
                    if fecha < desde:
                        continue
                    total += 1
                    if data.get("resultado_ia") == "ACIERTO":
                        aciertos += 1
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
                        "resultado_ia": data.get("resultado_ia", ""),
                        "marcador_real": data.get("marcador_real", ""),
                        "marcador_estimado": data.get("marcador_estimado", ""),
                        "fecha_finalizado": data.get("fecha_finalizado", ""),
                    })
            except Exception:
                pass

            picks.sort(key=lambda x: x.get("fecha_finalizado", x.get("fecha", "")), reverse=True)
            pct = round(100.0 * aciertos / total, 1) if total else 0

            return self._json(200, {
                "ok": True,
                "dias": dias,
                "total": total,
                "acierto_7d": {
                    "pct": min(84, int(round(pct))),
                    "aciertos": aciertos,
                    "total": total,
                    "pct_exacto": pct,
                },
                "picks": picks[:50],
            })
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"})
