# -*- coding: utf-8 -*-
"""
KromoScore · /api/partidos · v4.1-sync
============================================================================
Cambios v3.1 → v4.0 (sin quitar nada, solo blindar fugas VIP y sincronizar):
  1. _sanear_partido() FINALIZADO: solo expone pick_recomendado, edge_pct,
     resultado_ia, marcador_real. El resto de análisis queda en /api/vip_historial.
  2. _sanear_partido() VIP bloqueado: tipo_mercado/linea_mercado = "".
     También quita justificacion_vip/seccion6_mercados incluso en pick_gratis.
  3. _leer_combinada_fallback(): oculta pick/mercado/linea_mercado desde la pata 3.
  4. _leer_vip_recomendados(): pick solo si es gratis; resto "🔒 VIP".
  5. do_POST: valida monto_usdt contra plan real, separa nombre/email/telefono,
     lee planes de config(), rate_limit por IP.
  6. _json(): bypass_cache -> Cache-Control: no-store.
  7. _sanear_top5(): filtra edge_pct < 0.
  8. Comentarios explicativos de cada decisión de blindaje.

Sincronización v4.0 → v4.1-sync (alineado con comun v4.2-sync, pago v4.3-legal-sync, vercel v2.5-Hobby-sync):
  9. Evidencia legal via registrar_aceptacion_legal() en do_POST legacy.
 10. Censura de secretos (_censurar / _log_exc) en trazas stderr.
 11. Cabeceras Referrer-Policy: no-referrer y X-Request-Id en respuestas.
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
    from google.cloud.firestore_v1.base_query import FieldFilter
    from comun import (
        ahora,
        config,
        get_db,
        limpiar as _comun_limpiar,
        parsear_fecha,
        plan_por_id,
        exceso_limite,
        ip_hash,
        registrar_aceptacion_legal,
        TERMINOS_VERSION_ACTUAL,
    )
except ImportError:
    get_db = None
    _comun_limpiar = None
    ahora = lambda: dt.datetime.now(dt.timezone(dt.timedelta(hours=-4)))
    parsear_fecha = lambda x: None
    config = lambda: {}
    plan_por_id = lambda x: None
    exceso_limite = lambda *a, **k: False
    ip_hash = lambda h: "desconocida"
    FieldFilter = None
    registrar_aceptacion_legal = None
    TERMINOS_VERSION_ACTUAL = "1.0"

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


def _parse_bool(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "si", "sí", "yes")
    return False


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


def _parsear_fecha_segura(fecha_str):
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
    """
    Lee la combinada del día desde parlays_vip.
    Oculta pick/mercado/linea_mercado desde la pata 3 (solo las 2 primeras son abiertas).
    """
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
        for idx, p in enumerate(patas):
            es_abierta = idx < 2
            base = {
                "game_id": p.get("game_id", ""),
                "sport": p.get("sport", ""),
                "league": p.get("league", ""),
                "partido": f"{p.get('home', '')} vs {p.get('away', '')}",
                "prob": p.get("prob", 0),
                "confianza_ensemble": p.get("confianza_ensemble", "media"),
            }
            if es_abierta:
                base.update({
                    "tipo_mercado": p.get("tipo_mercado", "GANAR"),
                    "mercado": p.get("pick") or p.get("mercado", ""),
                    "linea_mercado": p.get("linea_mercado", ""),
                    "edge_pct": p.get("edge_pct", 0),
                })
            else:
                base.update({
                    "tipo_mercado": "VIP",
                    "mercado": "",
                    "linea_mercado": "",
                    "bloqueada": True,
                })
            jugadas.append(base)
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

    if estado == "FINALIZADO":
        copia["estado"] = "FINALIZADO"
        copia["desbloqueado_post_final"] = True
        copia["verificacion_publica"] = True
        copia["es_vip_bloqueado"] = False
        for campo in CAMPOS_FINALIZADO_PRIVADOS:
            copia.pop(campo, None)
    elif es_vip and not es_pick_gratis:
        for campo in CAMPOS_VIP_PRIVADOS:
            copia.pop(campo, None)
        copia["es_vip_bloqueado"] = True
        copia["tipo_mercado"] = ""
        copia["linea_mercado"] = ""
    else:
        copia["es_vip_bloqueado"] = False
        if es_pick_gratis:
            copia.pop("justificacion_vip", None)
            copia.pop("seccion6_mercados", None)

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
            edge = entry.get("edge_pct")
            if edge is not None and _safe_float(edge, 0.0) < 0:
                continue
            item.update({
                "pick_recomendado": str(entry.get("pick_recomendado") or ""),
                "mercado": str(entry.get("mercado") or "Ganador"),
                "linea_mercado": str(entry.get("linea_mercado") or ""),
                "cuota_mercado": entry.get("cuota_mercado"),
                "edge_pct": edge,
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
    """
    Lee 1 pick por deporte desde matches_vip.
    Solo expone 'pick' si es gratis (pick_gratis o top5_bloqueado=False).
    Para los demás, 'pick' = '🔒 VIP' con bloqueado=True.
    """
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
            es_gratis = bool(d.get("pick_gratis")) or bool(d.get("top5_bloqueado") is False)
            item = {
                "game_id": d.get("game_id") or d.get("id"),
                "sport": d.get("sport", ""),
                "league": d.get("league", ""),
                "home": d.get("home", ""),
                "away": d.get("away", ""),
                "prob": _safe_float(d.get("prob_max"), 0.0),
                "confianza_ensemble": d.get("confianza_ensemble", "media"),
            }
            if es_gratis:
                item["pick"] = pron.get("pick_recomendado", "")
                item["mercado"] = pron.get("mercado", "")
                item["edge_pct"] = d.get("edge_pct")
                item["stake_unidades"] = d.get("stake_unidades", 1)
                item["score_confianza_datos"] = d.get("score_confianza_datos", 0)
            else:
                item["pick"] = "🔒 VIP"
                item["mercado"] = "🔒 VIP"
                item["bloqueado"] = True
            recomendados.append(item)
        recomendados.sort(key=lambda x: (-x["prob"], str(x.get("game_id") or "")))
        return limpiar(recomendados)
    except Exception:
        return []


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

    def _json(self, code, payload, cache="no-store", head_only=False, origen_hdr="snapshot", bypass_cache=False):
        body = json.dumps(payload, ensure_ascii=False, default=_limpiar_fallback).encode("utf-8")
        etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'
        cache_final = "no-store" if bypass_cache else cache

        if not head_only and code == 200 and self.headers.get("If-None-Match") == etag:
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
            self.wfile.write(body)

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._cors_headers()
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, If-None-Match, X-Request-Id")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("X-Request-Id", self._req_id())
            self.end_headers()
        except Exception:
            _log_exc()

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

            acepto_terminos = _parse_bool(d.get("acepto_terminos"))
            if not acepto_terminos:
                return self._json(
                    400,
                    {"ok": False, "error": "Debes aceptar los términos y condiciones para reportar el pago"},
                )

            db = get_db() if callable(get_db) else None
            ip_h = ip_hash(self.headers) if callable(ip_hash) else "desconocida"
            if db is not None and callable(exceso_limite):
                try:
                    if exceso_limite(db, "pago_legacy_ip", ip_h, 5, 3600):
                        return self._json(429, {"ok": False, "error": "Demasiados reportes. Espera 1 hora."})
                except Exception:
                    pass

            cfg = {}
            try:
                cfg = config() or {}
            except Exception:
                cfg = {}
            planes_cfg = cfg.get("planes") or []
            planes_validos = {str(p.get("id", "")).lower(): p for p in planes_cfg if isinstance(p, dict) and p.get("id")}
            if not planes_validos:
                planes_validos = {
                    "1d": {"id": "1d", "nombre": "Plan Diario", "dias": 1, "monto_usdt": 2},
                    "7d": {"id": "7d", "nombre": "Plan Semanal", "dias": 7, "monto_usdt": 5},
                    "30d": {"id": "30d", "nombre": "Plan Mensual", "dias": 30, "monto_usdt": 10},
                }

            plan_id = str(d.get("plan_id") or d.get("plan") or "7d").strip().lower()
            metodo = str(d.get("metodo") or "usdt_bep20").strip().lower()
            referencia = re.sub(r"\s+", " ", str(d.get("referencia") or "").strip()).upper()
            nombre = str(d.get("nombre") or "").strip()[:80]
            email = str(d.get("email") or "").strip()[:120]
            telefono = str(d.get("telefono") or "").strip()[:30]
            contacto_legacy = str(d.get("contacto") or "").strip()[:120]

            if not nombre and contacto_legacy:
                nombre = contacto_legacy
            if not email and not telefono and contacto_legacy:
                email = contacto_legacy

            if plan_id not in planes_validos:
                return self._json(400, {"ok": False, "error": "plan_id inválido"})
            plan = planes_validos[plan_id]
            if metodo not in ("pago_movil", "binance", "usdt_bep20"):
                return self._json(400, {"ok": False, "error": "Método inválido"})
            if not REF_RE.match(referencia):
                return self._json(400, {"ok": False, "error": "Referencia inválida (4-60 letras, números, - _ .)"})
            if len(nombre) < 2 and not email and not telefono:
                return self._json(400, {"ok": False, "error": "Falta nombre, email o teléfono de contacto"})
            if not email and not telefono:
                return self._json(400, {"ok": False, "error": "Falta email o teléfono de contacto"})

            monto_plan = _safe_float(plan.get("monto_usdt"), 0.0)
            monto_enviado = _safe_float(d.get("monto_usdt") or d.get("monto"), 0.0)
            if monto_enviado > 0 and monto_plan > 0 and abs(monto_enviado - monto_plan) > 0.01:
                return self._json(400, {"ok": False, "error": "Monto no coincide con el plan"})

            evidencia_legal = {}
            if callable(registrar_aceptacion_legal):
                terminos_texto = str(
                    os.environ.get("TERMINOS_TEXTO_HASH_SOURCE")
                    or cfg.get("terminos_texto")
                    or f"KromoScore-Terminos-v{TERMINOS_VERSION_ACTUAL}"
                )
                evidencia_legal = registrar_aceptacion_legal(
                    acepto_terminos=acepto_terminos,
                    terminos_texto=terminos_texto,
                    ip_hash_valor=ip_h,
                    user_agent=self.headers.get("User-Agent", ""),
                )

            pago_id = None
            if db is not None:
                try:
                    doc_ref = db.collection("pagos_pendientes").document()
                    doc_ref.set({
                        "plan_id": plan_id,
                        "plan_nombre": plan.get("nombre", plan_id),
                        "dias": int(plan.get("dias", 7) or 7),
                        "monto_usdt": monto_plan,
                        "metodo": metodo,
                        "referencia": referencia,
                        "nombre": nombre,
                        "email": email,
                        "telefono": telefono,
                        "estado": "PENDIENTE",
                        "origen": "partidos_post_legacy",
                        "fecha": dt.datetime.now(dt.timezone.utc).isoformat(),
                        **evidencia_legal,
                    })
                    pago_id = doc_ref.id
                except Exception:
                    _log_exc()

            return self._json(200, {
                "ok": True,
                "pago_id": pago_id or "local",
                "mensaje": "Pago reportado. Un asesor te enviará tu clave VIP en breve.",
                "plan_id": plan_id,
            })
        except json.JSONDecodeError:
            return self._json(400, {"ok": False, "error": "JSON inválido"})
        except Exception:
            _log_exc()
            return self._json(500, {"ok": False, "error": "Error interno"})

    def do_HEAD(self):
        self._handle_read(head_only=True)

    def do_GET(self):
        self._handle_read(head_only=False)

    def _handle_read(self, head_only):
        try:
            qs = parse_qs(urlparse(self.path).query)
            fecha_raw = (qs.get("fecha") or [""])[0].strip()
            bypass_cache = (qs.get("nocache") or ["0"])[0].strip() in ("1", "true", "yes")
            fecha = fecha_raw or ahora().date().isoformat()
            f = _parsear_fecha_segura(fecha)
            if f is None:
                return self._json(
                    400,
                    {"ok": False, "error": "Fecha inválida (YYYY-MM-DD)"},
                    head_only=head_only,
                    origen_hdr="error",
                )

            db = get_db() if callable(get_db) else None
            if db is None:
                return self._json(
                    200,
                    {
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
                    },
                    head_only=head_only,
                    origen_hdr="sin_db",
                )

            cache_key = f"payload_{fecha}"
            cached_payload = _cache_get(cache_key, bypass=bypass_cache)
            hoy_ve = ahora().date()
            dias = (f - hoy_ve).days
            if cached_payload is not None:
                cache_hdr = (
                    "public, s-maxage=60, stale-while-revalidate=120"
                    if abs(dias) <= 1
                    else "public, s-maxage=300, stale-while-revalidate=60"
                )
                return self._json(
                    200,
                    cached_payload,
                    cache=cache_hdr,
                    head_only=head_only,
                    origen_hdr="mem_cache",
                    bypass_cache=bypass_cache,
                )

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

            return self._json(
                200,
                payload,
                cache=cache,
                head_only=head_only,
                origen_hdr=origen,
                bypass_cache=bypass_cache,
            )
        except Exception:
            _log_exc()
            return self._json(
                500,
                {"ok": False, "error": "Error interno"},
                head_only=head_only,
                origen_hdr="error",
            )
