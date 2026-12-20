"""
KromoScore · /api/partido?id=GAME_ID — ficha individual de un partido (v2.0).
- GET ?id=... → devuelve el partido desde Firestore (matches / historial).
- Blindaje VIP estricto: si es_vip y no pick_gratis y no está FINALIZADO, elimina
  la Cuota Pick, línea, mercado recomendado, edge_pct, justificación y análisis privado.
- Desbloqueo post-finalización: si estado == FINALIZADO, expone verificacion_publica.
- Sincronización de confianza: calcula BAJA (<60%) | MEDIA (60-69%) | ALTA (70-84%) si falta.
- CORS whitelist (ALLOWED_ORIGINS env var).
"""
import json
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from comun import get_db, limpiar

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]

ID_RE = re.compile(r"^[A-Za-z0-9_\-]{3,120}$")

CAMPOS_VIP_PRIVADOS = (
    "pick_recomendado", "tipo_mercado", "mercado", "linea_mercado",
    "edge_pct", "justificacion_vip", "seccion6_mercados",
    "justificacion_abierta", "prob_pick", "cuota_mercado",
    "analisis", "marcador_estimado", "ensemble_meta",
    "cadena_razonamiento_quant", "stake_unidades", "score_confianza_datos",
)


def _etiqueta_confianza(prob_max):
    """Regla única de confianza en todo KromoScore."""
    try:
        pm = float(prob_max or 0)
    except (TypeError, ValueError):
        return ""
    if pm <= 0:
        return ""
    if pm >= 70:
        return "ALTA"
    if pm >= 60:
        return "MEDIA"
    return "BAJA"


def _sanear_partido(item):
    if not isinstance(item, dict):
        return None
    copia = dict(item)
    copia.pop("actualizado_en", None)

    gid = copia.get("id") or copia.get("game_id") or ""
    if gid:
        copia["id"] = gid
        copia["game_id"] = gid

    # Sincronizar etiqueta de confianza BAJA / MEDIA / ALTA
    if not copia.get("confianza") and float(copia.get("prob_max", 0) or 0) > 0:
        copia["confianza"] = _etiqueta_confianza(copia.get("prob_max", 0))

    estado = (copia.get("estado") or "").upper()
    es_vip = bool(copia.get("es_vip"))
    es_pick_gratis = bool(copia.get("pick_gratis"))

    if estado == "FINALIZADO":
        copia["desbloqueado_post_final"] = True
        copia["verificacion_publica"] = True
        for campo in ("ensemble_meta", "cadena_razonamiento_quant", "seccion6_mercados"):
            copia.pop(campo, None)
    elif es_vip and not es_pick_gratis:
        for campo in CAMPOS_VIP_PRIVADOS:
            copia.pop(campo, None)
        copia["bloqueado_vip"] = True
    return limpiar(copia)


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload, cache="public, s-maxage=60, stale-while-revalidate=120"):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_GET(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
            gid = (qs.get("id") or [""])[0].strip()
            if not gid or not ID_RE.match(gid):
                return self._json(400, {"ok": False, "error": "ID inválido"}, cache="no-store")

            db = get_db()
            if db is None:
                return self._json(503, {"ok": False, "error": "Base de datos no disponible"}, cache="no-store")

            snap = db.collection("matches").document(gid).get()
            origen = "matches"
            data = snap.to_dict() if snap.exists else None

            if data is None:
                snap = db.collection("historial").document(gid).get()
                origen = "historial"
                data = snap.to_dict() if snap.exists else None

            if data is None:
                return self._json(404, {"ok": False, "error": "Partido no encontrado"}, cache="no-store")

            data = _sanear_partido(data)
            if not data:
                return self._json(404, {"ok": False, "error": "Partido no encontrado"}, cache="no-store")

            return self._json(200, {
                "ok": True,
                "origen": origen,
                "partido": data,
            })
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"}, cache="no-store")
