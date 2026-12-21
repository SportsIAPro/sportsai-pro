# -*- coding: utf-8 -*-
"""KromoScore · /api/vip (v2.6) — puerta VIP server-side (valida clave, entrega picks ordenados y combinada).
- Mantiene al 100% toda la lógica v2.5 (X-Vip-Key, Bearer, ultimo_acceso, historico_fallback).
- Añade default=str en _json para evitar TypeError de serialización.
- Permite enviar la clave por header (X-Vip-Key / Authorization) incluso con body vacío.
"""
import json
import os
import re
import sys
import time
import traceback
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

CLAVE_RE = re.compile(r"^KROMO-[A-Z0-9]{10}$")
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


def serializar(doc):
    data = doc.to_dict() or {}
    for campo in CAMPOS_INTERNOS:
        data.pop(campo, None)
    if not data.get("game_id"):
        data["game_id"] = doc.id
    if not data.get("id"):
        data["id"] = data["game_id"]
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
                "prob": p.get("prob", 0),
            }
            for p in patas
        ]
    if "prob_combinada" in pdata and "prob_promedio" not in pdata:
        pdata["prob_promedio"] = pdata["prob_combinada"]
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
        payload = {"ultimo_acceso": firestore.SERVER_TIMESTAMP if firestore else None}
        payload = {k: v for k, v in payload.items() if v is not None}
        if payload:
            db.collection("suscriptores_vip").document(clave).set(payload, merge=True)
    except Exception:
        pass


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload, head_only=False):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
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
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Vip-Key")
            self.send_header("Access-Control-Max-Age", "86400")
            self.end_headers()
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def do_HEAD(self):
        self._json(405, {"ok": False, "error": "Método no permitido"}, head_only=True)

    def do_GET(self):
        self._json(405, {"ok": False, "error": "Método no permitido"})

    def do_POST(self):
        try:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                return self._json(415, {"ok": False, "error": "Content-Type debe ser application/json"})

            try:
                length = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                return self._json(400, {"ok": False, "error": "Content-Length inválido"})

            if length < 0 or length > MAX_BODY:
                return self._json(413, {"ok": False, "error": "Solicitud inválida o demasiado grande"})

            clave_hdr = _extraer_clave_headers(self.headers)
            data = {}
            if length > 0:
                data = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(data, dict):
                    return self._json(400, {"ok": False, "error": "JSON inválido"})

            clave = str(data.get("clave", "")).strip().upper() or clave_hdr
            if not CLAVE_RE.match(clave):
                return self._json(400, {"ok": False, "error": "Formato de clave inválido (KROMO-XXXXXXXXXX)"})

            if not callable(get_db) or not callable(ahora):
                return self._json(503, {"ok": False, "error": "Servicio no disponible"})

            db = get_db()
            if db is None:
                return self._json(503, {"ok": False, "error": "Base de datos no disponible"})

            if exceso_limite(db, "vip", ip_hash(self.headers), 40, 600):
                return self._json(429, {"ok": False, "error": "Demasiados intentos. Espera unos minutos."})

            snap = db.collection("suscriptores_vip").document(clave).get()
            if not snap.exists:
                time.sleep(0.4)
                return self._json(401, {"ok": False, "error": "Clave inválida"})

            sub = snap.to_dict() or {}
            if sub.get("activo") is not True:
                return self._json(401, {"ok": False, "error": "Clave desactivada"})

            vence = parsear_fecha(sub.get("vence"))
            if vence is None:
                return self._json(401, {"ok": False, "error": "Clave sin fecha de vencimiento"})

            hoy_dt = ahora()
            if vence < hoy_dt.date():
                return self._json(401, {"ok": False, "error": "Clave vencida (" + vence.isoformat() + ")"})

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

            return self._json(200, {"ok": True, "vence": vence.isoformat(), "picks": picks, "parlay": parlay})
        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "error": "JSON inválido"})
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno. Intenta de nuevo."})
