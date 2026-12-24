# -*- coding: utf-8 -*-
"""
KromoScore · /api/partidos (v3.1)
- GET/HEAD ?fecha=YYYY-MM-DD[&nocache=1] → snapshot del día (blindado VIP + desbloqueo post-final)
- POST → reporte de pago legacy (con validación estricta Content-Type, Content-Length y límites)
- Mejoras v3.1: agrega `es_vip_bloqueado` en `_sanear_partido` para que el frontend
  muestre el badge "🔒 VIP" en tarjetas y modales. Mantiene 100% la lógica anterior.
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
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

API_DIR = os.path.dirname(os.path.realpath(__file__))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

try:
    from google.cloud.firestore_v1.base_query import FieldFilter
    from comun import (
        ahora,
        config,
        get_db,
        limpiar as _comun_limpiar,
        parsear_fecha,
        plan_por_id,
    )
except ImportError:
    get_db = None
    _comun_limpiar = None
    ahora = lambda: dt.datetime.now(dt.timezone(dt.timedelta(hours=-4)))
    parsear_fecha = lambda x: None
    config = lambda: {}
    plan_por_id = lambda x: None
    FieldFilter = None

FECHA_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REF_RE = re.compile(r"^[A-Za-z0-9._\- ]{4,60}$")
MAX_DOCS_FALLBACK = 500
ORDEN_ESTADO = {"EN VIVO": 0, "PROGRAMADO": 1, "FINALIZADO": 2}
DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",")
    if o.strip()
]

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

_MEM_CACHE = {}
_MEM_TTL = 30.0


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


def _safe_float(val, default=0.0):
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return default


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


def limpiar(valor):
    if callable(_comun_limpiar):
        try:
            return _limpiar_fallback(_comun_limpiar(valor))
        except Exception:
            pass
    return _limpiar_fallback(valor)


def _parsear_fecha_segura(fecha_str: str):
    if not FECHA_RE.match(fecha_str or ""):
        return None
    try:
        f = parsear_fecha(fecha_str)
        if f is not None:
            return f
    except Exception:
        pass
    try:
        return dt.datetime.strptime(fecha_str, "%Y-%m-%d").date()
    except Exception:
        return None


def _leer_coleccion_fecha(db, coleccion, fecha):
    if db is None or FieldFilter is None:
        return []
    try:
        docs = list(
            db.collection(coleccion)
            .where(filter=FieldFilter("fecha", "==", fecha))
            .limit(MAX_DOCS_FALLBACK)
            .stream()
        )
    except Exception:
        return []
    items = []
    for d in docs:
        x = d.to_dict() or {}
        if not x.get("id"):
            x["id"] = d.id
        if not x.get("game_id"):
            x["game_id"] = d.id
        items.append(x)
    return items


def _leer_combinada_fallback(db, fecha):
    if db is None:
        return None
    try:
        parlay_snap = db.collection("parlays_vip").document(fecha).get()
        if not parlay_snap.exists:
            return None
        pdata = parlay_snap.to_dict() or {}
        patas = pdata.get("patas") or []
        if not patas:
            return None
        jugadas = []
        for p in patas:
            jugadas.append({
                "game_id": p.get("game_id", ""),
                "sport": p.get("sport", ""),
                "league": p.get("league", ""),
                "partido": f"{p.get('home', '')} vs {p.get('away', '')}",
                "tipo_mercado": p.get("tipo_mercado", "GANAR"),
                "mercado": p.get("pick") or p.get("mercado", ""),
                "linea_mercado": p.get("linea_mercado", ""),
                "prob": p.get("prob", 0),
                "edge_pct": p.get("edge_pct", 0),
                "confianza_ensemble": p.get("confianza_ensemble", "media"),
            })
        return {
            "fecha": fecha,
            "prob_promedio": pdata.get("prob_combinada", 0),
            "prob_producto": pdata.get("prob_producto", 0),
            "jugadas": jugadas,
        }
    except Exception:
        return None


def _sanear_partido(item):
    if not isinstance(item, dict):
        return None
    copia = dict(item)
    copia.pop("actualizado_en", None)
    gid = str(copia.get("id") or copia.get("game_id") or "").strip()
    if gid:
        copia["id"] = gid
        copia["game_id"] = gid

    estado = str(copia.get("estado") or "").strip().upper()
    es_vip = bool(copia.get("es_vip"))
    es_pick_gratis = bool(copia.get("pick_gratis"))
    vip_bloqueado = False

    if estado == "FINALIZADO":
        copia["estado"] = "FINALIZADO"
        copia["desbloqueado_post_final"] = True
        copia["verificacion_publica"] = True
        copia["es_vip_bloqueado"] = False
        for campo in ("ensemble_meta", "cadena_razonamiento_quant", "seccion6_mercados"):
            copia.pop(campo, None)
    elif es_vip and not es_pick_gratis:
        vip_bloqueado = True
        for campo in CAMPOS_VIP_PRIVADOS:
            copia.pop(campo, None)
        copia["es_vip_bloqueado"] = True
    else:
        copia["es_vip_bloqueado"] = False

    if estado == "FINALIZADO":
        copia["es_vip_bloqueado"] = False

    return limpiar(copia)


def _sanear_top5(top5_raw):
    if not isinstance(top5_raw, list):
        return []
    salida = []
    for idx, entry in enumerate(top5_raw[:5], start=1):
        if not isinstance(entry, dict) or entry.get("analisis_error"):
            continue
        bloqueado = bool(entry.get("bloqueado", True))
        item = {
            "game_id": str(entry.get("game_id") or ""),
            "orden": int(entry.get("orden") or idx),
            "bloqueado": bloqueado,
            "sport": str(entry.get("sport") or ""),
            "league": str(entry.get("league") or ""),
            "home": str(entry.get("home") or ""),
            "away": str(entry.get("away") or ""),
            "hora": str(entry.get("hora") or ""),
            "prob_max": _safe_float(entry.get("prob_max"), 0.0),
            "confianza": str(entry.get("confianza") or ""),
        }
        if not bloqueado:
            item.update({
                "pick_recomendado": str(entry.get("pick_recomendado") or ""),
                "mercado": str(entry.get("mercado") or "Ganador"),
                "linea_mercado": str(entry.get("linea_mercado") or ""),
                "cuota_mercado": entry.get("cuota_mercado"),
                "edge_pct": entry.get("edge_pct"),
                "stake_unidades": int(entry.get("stake_unidades") or 1),
            })
        salida.append(item)
    return limpiar(salida)


def _ordenar_partidos(lista):
    return sorted(
        lista,
        key=lambda x: (
            ORDEN_ESTADO.get(str(x.get("estado", "")).upper(), 3),
            str(x.get("league", "")),
            str(x.get("hora", "99:99")),
            str(x.get("id", "")),
        ),
    )


def _leer_tendencia_7d(db, bypass=False):
    if db is None:
        return []
    cached = _cache_get("tendencia_7d", bypass=bypass)
    if cached is not None:
        return cached
    try:
        snap = db.collection("snapshots").document("tendencia_7d").get()
        if snap.exists:
            val = limpiar((snap.to_dict() or {}).get("historial", [])) or []
            return _cache_set("tendencia_7d", val)
    except Exception:
        pass
    return []


def _leer_calibracion(db, bypass=False):
    if db is None:
        return {"mostrar": False, "n_total": 0, "ece": None, "mensaje": "Calibración pendiente"}
    cached = _cache_get("calibracion", bypass=bypass)
    if cached is not None:
        return cached
    try:
        docs = list(db.collection("calibracion").limit(1000).stream())
        if not docs:
            res = {
                "mostrar": False,
                "n_total": 0,
                "ece": None,
                "mensaje": "Calibración pendiente (necesita 200 pronósticos)",
            }
            return _cache_set("calibracion", res)
        total = 0
        aciertos = 0
        bins = {}
        for d in docs:
            c = d.to_dict() or {}
            total += 1
            if c.get("acerto"):
                aciertos += 1
            p = _safe_float(c.get("prob_predicha"), -1.0)
            if 50 <= p <= 84:
                idx = min(9, max(0, int((p - 50) / 3.5)))
                b = bins.setdefault(idx, {"n": 0, "aciertos": 0, "prob_sum": 0.0})
                b["n"] += 1
                b["prob_sum"] += p
                if c.get("acerto"):
                    b["aciertos"] += 1
        if total < 200:
            res = {
                "mostrar": False,
                "n_total": total,
                "ece": None,
                "mensaje": f"Calibración pendiente (necesita 200 pronósticos, hay {total})",
            }
            return _cache_set("calibracion", res)
        ece_num = 0.0
        for b in bins.values():
            if b["n"] <= 0:
                continue
            prob_media = b["prob_sum"] / b["n"]
            tasa_real = 100.0 * b["aciertos"] / b["n"]
            ece_num += b["n"] * abs(tasa_real - prob_media)
        ece = round(ece_num / total, 2) if total else None
        pct = round(100.0 * aciertos / total, 1)
        res = {
            "mostrar": True,
            "n_total": total,
            "aciertos": aciertos,
            "pct_real": pct,
            "ece": ece,
        }
        return _cache_set("calibracion", res)
    except Exception:
        return {"mostrar": False, "n_total": 0, "ece": None, "mensaje": "Calibración pendiente"}


def _leer_vip_recomendados(db, fecha):
    if db is None or FieldFilter is None:
        return []
    try:
        docs = list(db.collection("matches_vip").where(filter=FieldFilter("fecha", "==", fecha)).stream())
        por_deporte = {}
        for d in docs:
            data = d.to_dict() or {}
            if data.get("analisis_error"):
                continue
            liga = (data.get("league") or "").upper()
            if any(k in liga for k in ("CHAMPIONS", "PREMIER", "LIGA")):
                dep = "FUTBOL"
            elif "NBA" in liga:
                dep = "NBA"
            elif "MLB" in liga:
                dep = "MLB"
            elif "LVBP" in liga:
                dep = "LVBP"
            elif "NHL" in liga:
                dep = "NHL"
            else:
                dep = "OTRO"
            pm = _safe_float(data.get("prob_max"), 0.0)
            prev = por_deporte.get(dep)
            prev_pm = _safe_float(prev.get("prob_max"), 0.0) if prev is not None else 0.0
            if dep not in por_deporte or pm > prev_pm:
                por_deporte[dep] = data
        recomendados = []
        for d in por_deporte.values():
            pron = (d.get("analisis") or {}).get("seccion7_pronostico", {}) or {}
            recomendados.append({
                "game_id": d.get("game_id") or d.get("id"),
                "sport": d.get("sport", ""),
                "league": d.get("league", ""),
                "home": d.get("home", ""),
                "away": d.get("away", ""),
                "pick": pron.get("pick_recomendado", ""),
                "mercado": pron.get("mercado", ""),
                "prob": _safe_float(d.get("prob_max"), 0.0),
                "confianza_ensemble": d.get("confianza_ensemble", "media"),
                "edge_pct": d.get("edge_pct"),
                "stake_unidades": d.get("stake_unidades", 1),
                "score_confianza_datos": d.get("score_confianza_datos", 0),
            })
        recomendados.sort(key=lambda x: (-x["prob"], str(x.get("game_id") or "")))
        return limpiar(recomendados)
    except Exception:
        return []


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload, cache="no-store", head_only=False, origen_hdr="snapshot"):
        body = json.dumps(payload, ensure_ascii=False, default=_limpiar_fallback).encode("utf-8")
        etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'

        if not head_only and code == 200 and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.send_header("X-Kromo-Origin", origen_hdr)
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
        self.send_header("X-Kromo-Origin", origen_hdr)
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
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, If-None-Match")
            self.send_header("Access-Control-Max-Age", "86400")
            self.end_headers()
        except Exception:
            traceback.print_exc(file=sys.stderr)

    def do_POST(self):
        try:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                return self._json(415, {"ok": False, "error": "Content-Type debe ser application/json"})
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except ValueError:
                return self._json(400, {"ok": False, "error": "Content-Length inválido"})
            if n <= 0 or n > 4096:
                return self._json(400, {"ok": False, "error": "Body inválido"})
            d = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(d, dict):
                return self._json(400, {"ok": False, "error": "JSON inválido"})

            plan_id = str(d.get("plan_id") or d.get("plan") or "7d").strip().lower()
            monto = _safe_float(d.get("monto_usdt") or d.get("monto"), 0.0)
            metodo = str(d.get("metodo") or "usdt_bep20").strip().lower()
            referencia = re.sub(r"\s+", " ", str(d.get("referencia") or "").strip()).upper()
            contacto = str(d.get("contacto") or "").strip()[:120]

            if plan_id not in ("1d", "7d", "30d"):
                return self._json(400, {"ok": False, "error": "plan_id inválido"})
            plan = plan_por_id(plan_id) if callable(plan_por_id) else None
            if callable(plan_por_id) and plan is None:
                return self._json(400, {"ok": False, "error": "Plan no configurado"})
            if metodo not in ("pago_movil", "binance", "usdt_bep20"):
                return self._json(400, {"ok": False, "error": "Método inválido"})
            if not REF_RE.match(referencia):
                return self._json(400, {"ok": False, "error": "Referencia inválida (4-60 letras, números, - _ .)"})
            if len(contacto) < 3:
                return self._json(400, {"ok": False, "error": "Falta contacto válido (correo o WhatsApp)"})

            db = get_db() if callable(get_db) else None
            pago_id = None
            if db is not None:
                try:
                    doc_ref = db.collection("pagos_pendientes").document()
                    doc_ref.set({
                        "plan_id": plan_id,
                        "plan_nombre": (plan or {}).get("nombre", plan_id),
                        "dias": (plan or {}).get("dias", 7),
                        "monto_usdt": _safe_float((plan or {}).get("monto_usdt"), monto),
                        "metodo": metodo,
                        "referencia": referencia,
                        "contacto": contacto,
                        "estado": "PENDIENTE",
                        "fecha": dt.datetime.now(dt.timezone.utc).isoformat(),
                    })
                    pago_id = doc_ref.id
                except Exception:
                    pass
            return self._json(200, {
                "ok": True,
                "pago_id": pago_id or "local",
                "mensaje": "Pago reportado. Un asesor te enviará tu clave VIP en breve.",
                "plan_id": plan_id,
            })
        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "error": "JSON inválido"})
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"})

    def do_HEAD(self):
        self._handle_read(head_only=True)

    def do_GET(self):
        self._handle_read(head_only=False)

    def _handle_read(self, head_only: bool):
        try:
            qs = parse_qs(urlparse(self.path).query)
            fecha_raw = (qs.get("fecha") or [""])[0].strip()
            bypass_cache = (qs.get("nocache") or ["0"])[0].strip() in ("1", "true", "yes")
            fecha = fecha_raw or ahora().date().isoformat()
            f = _parsear_fecha_segura(fecha)
            if f is None:
                return self._json(400, {"ok": False, "error": "Fecha inválida (YYYY-MM-DD)"}, head_only=head_only, origen_hdr="error")

            db = get_db() if callable(get_db) else None
            if db is None:
                return self._json(200, {
                    "ok": True,
                    "fecha": fecha,
                    "origen": "sin_db",
                    "total": 0,
                    "partidos": [],
                    "top5_picks": [],
                    "combinada_dia": None,
                    "tendencia_7d": [],
                    "calibracion": {"mostrar": False, "n_total": 0, "ece": None},
                    "vip_recomendados": [],
                }, head_only=head_only, origen_hdr="sin_db")

            cache_key = f"payload_{fecha}"
            cached_payload = _cache_get(cache_key, bypass=bypass_cache)
            hoy_ve = ahora().date()
            dias = (f - hoy_ve).days
            if cached_payload is not None:
                cache_hdr = "public, s-maxage=60, stale-while-revalidate=120" if abs(dias) <= 1 else "public, s-maxage=300, stale-while-revalidate=60"
                return self._json(200, cached_payload, cache=cache_hdr, head_only=head_only, origen_hdr="mem_cache")

            origen = "snapshot"
            partidos = []
            combinada_dia = None
            top5_picks = []

            try:
                snap = db.collection("snapshots").document(fecha).get()
            except Exception:
                snap = None

            if snap is not None and snap.exists:
                snap_data = snap.to_dict() or {}
                partidos = snap_data.get("partidos") or []
                combinada_dia = snap_data.get("combinada_dia")
                top5_picks = _sanear_top5(snap_data.get("top5_picks"))
                if not combinada_dia and dias >= 0:
                    combinada_dia = _leer_combinada_fallback(db, fecha)
            else:
                origen = "matches"
                partidos = _leer_coleccion_fecha(db, "matches", fecha)
                if partidos and dias >= 0:
                    combinada_dia = _leer_combinada_fallback(db, fecha)
                if not partidos:
                    origen = "historial"
                    partidos = _leer_coleccion_fecha(db, "historial", fecha)

            limpios = []
            for item in partidos:
                limpio_item = _sanear_partido(item)
                if limpio_item:
                    limpios.append(limpio_item)
            limpios = _ordenar_partidos(limpios)

            if not limpios:
                cache = "public, s-maxage=30, stale-while-revalidate=60"
            elif abs(dias) <= 1:
                cache = "public, s-maxage=60, stale-while-revalidate=120"
            elif dias < -1:
                cache = "public, s-maxage=86400, stale-while-revalidate=3600"
            else:
                cache = "public, s-maxage=300, stale-while-revalidate=60"

            payload = {
                "ok": True,
                "fecha": fecha,
                "origen": origen,
                "total": len(limpios),
                "partidos": limpios,
                "top5_picks": top5_picks,
                "tendencia_7d": _leer_tendencia_7d(db, bypass=bypass_cache),
                "calibracion": _leer_calibracion(db, bypass=bypass_cache),
                "vip_recomendados": _leer_vip_recomendados(db, fecha),
            }
            if combinada_dia:
                combinada_limpia = limpiar(combinada_dia)
                if combinada_limpia:
                    payload["combinada_dia"] = combinada_limpia

            if limpios:
                _cache_set(cache_key, payload)

            return self._json(200, payload, cache=cache, head_only=head_only, origen_hdr=origen)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._json(500, {"ok": False, "error": "Error interno"}, head_only=head_only, origen_hdr="error")
