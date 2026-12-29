# -*- coding: utf-8 -*-
"""
KromoScore · /sitemap.xml · v4.1-sync
============================================================================
Cambios v3.0 → v4.0 (sin quitar nada, solo añadir blindaje y mejoras):
  1. _normalizar_lastmod() acepta Firestore Timestamp (.to_datetime()).
  2. Cache global de db (_DB_CACHE) y config (_CFG_CACHE) con TTL.
  3. Manejo de If-Modified-Since + Last-Modified (complementa If-None-Match).
  4. Manejo de BrokenPipeError / ConnectionResetError (cliente corta).
  5. Comentarios sobre MAX_URLS y s-maxage.
  6. Función _parse_http_date() para parsear If-Modified-Since.

Sincronización v4.0 → v4.1-sync (alineado con comun v4.2-sync, vercel v2.5-Hobby-sync):
  7. Censura de secretos (_censurar / _log_exc) en trazas stderr.
  8. Normalización UTC en If-Modified-Since para evitar TypeError con naive dt.
  9. Validación defensiva de fecha en fechas_set también en matches.
 10. Cabeceras Referrer-Policy, Cross-Origin-Resource-Policy y X-Kromo-Origin.
============================================================================
"""
import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler
from urllib.parse import quote

API_DIR = os.path.dirname(os.path.realpath(__file__))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

try:
    from google.cloud.firestore_v1.base_query import FieldFilter
    from comun import ahora, config, get_db, limpiar
except ImportError:
    FieldFilter = None
    get_db = None
    config = lambda: {}
    ahora = lambda: dt.datetime.now(dt.timezone(dt.timedelta(hours=-4)))
    limpiar = lambda x: x

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [
    o.strip()
    for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",")
    if o.strip()
]
MAX_URLS = 5000
VENTANA_DIAS = 5  # ayer -2 a mañana +2

_DB_CACHE = None
_CFG_CACHE = None
_CFG_TS = 0.0
_CFG_TTL = 300.0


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


def _get_config_cached():
    global _CFG_CACHE, _CFG_TS
    now = time.time()
    if _CFG_CACHE is not None and (now - _CFG_TS) < _CFG_TTL:
        return _CFG_CACHE
    try:
        _CFG_CACHE = config() if callable(config) else {}
    except Exception:
        _log_exc()
        _CFG_CACHE = {}
    _CFG_TS = now
    return _CFG_CACHE


def _parse_http_date(valor):
    """Parsea If-Modified-Since (RFC 1123). Devuelve datetime UTC o None."""
    if not valor:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(valor)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except Exception:
        return None


def _normalizar_lastmod(doc_dict, fallback_iso):
    """
    Devuelve un lastmod en formato ISO 8601 UTC (YYYY-MM-DDTHH:MM:SSZ).
    - Soporta datetime naive (asume UTC), Firestore Timestamp (.to_datetime()).
    - Capea a `fallback_iso` (ahora) si es futuro.
    - Fallback: `fecha` del partido o `fallback_iso`.
    """
    candidato = None
    if isinstance(doc_dict, dict):
        act = doc_dict.get("actualizado_en")
        if hasattr(act, "to_datetime"):
            try:
                act = act.to_datetime()
            except Exception:
                act = None
        if isinstance(act, dt.datetime):
            try:
                if act.tzinfo is None:
                    act = act.replace(tzinfo=dt.timezone.utc)
                candidato = act.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except Exception:
                candidato = None
        fecha_raw = doc_dict.get("fecha")
    else:
        fecha_raw = doc_dict

    if candidato is None:
        fecha_partido = str(fecha_raw or "").strip()
        if len(fecha_partido) >= 10 and fecha_partido[4] == "-" and fecha_partido[7] == "-":
            candidato = fecha_partido[:10] + "T00:00:00Z"
        else:
            candidato = fallback_iso

    try:
        if candidato > fallback_iso:
            return fallback_iso
    except Exception:
        pass
    return candidato


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Kromo-Origin", "sitemap")
        self.send_header("X-Robots-Tag", "noindex")
        self._cors_headers()
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _xml(self, code, cuerpo, cache="no-store", head_only=False, last_mod_dt=None):
        body = cuerpo.encode("utf-8")
        etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'
        last_modified_hdr = None
        last_mod_utc = None
        if last_mod_dt is not None:
            try:
                last_mod_utc = (
                    last_mod_dt.replace(tzinfo=dt.timezone.utc)
                    if last_mod_dt.tzinfo is None
                    else last_mod_dt.astimezone(dt.timezone.utc)
                )
                last_modified_hdr = email.utils.format_datetime(last_mod_utc, usegmt=True)
            except Exception:
                last_modified_hdr = None

        if not head_only and code == 200:
            if_none_match = self.headers.get("If-None-Match")
            if_modified_since = _parse_http_date(self.headers.get("If-Modified-Since"))
            not_modified = False
            if if_none_match and if_none_match == etag:
                not_modified = True
            elif if_modified_since and last_mod_utc:
                try:
                    if last_mod_utc <= if_modified_since:
                        not_modified = True
                except Exception:
                    pass
            if not_modified:
                self.send_response(304)
                self.send_header("ETag", etag)
                if last_modified_hdr:
                    self.send_header("Last-Modified", last_modified_hdr)
                self.send_header("Cache-Control", cache)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("X-Kromo-Origin", "sitemap")
                self._cors_headers()
                self.end_headers()
                return

        self.send_response(code)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("ETag", etag)
        if last_modified_hdr:
            self.send_header("Last-Modified", last_modified_hdr)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Kromo-Origin", "sitemap")
        if code != 200:
            self.send_header("X-Robots-Tag", "noindex")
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
            self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match, If-Modified-Since")
            self.send_header("Access-Control-Max-Age", "86400")
            self.end_headers()
        except Exception:
            _log_exc()

    def do_POST(self):
        self._json(405, {"ok": False, "error": "Método no permitido"})

    def do_HEAD(self):
        self._handle_read(head_only=True)

    def do_GET(self):
        self._handle_read(head_only=False)

    def _handle_read(self, head_only: bool):
        try:
            cfg = _get_config_cached()
            web = (cfg.get("url_web") or "https://kromoscore.vercel.app").rstrip("/")

            try:
                hoy_ve = ahora() if callable(ahora) else dt.datetime.now(dt.timezone(dt.timedelta(hours=-4)))
            except Exception:
                hoy_ve = dt.datetime.now(dt.timezone(dt.timedelta(hours=-4)))

            fechas = [
                (hoy_ve + dt.timedelta(days=o)).strftime("%Y-%m-%d")
                for o in range(-VENTANA_DIAS // 2, VENTANA_DIAS // 2 + 1)
            ]
            fechas_set = set(fechas)
            ahora_dt = dt.datetime.now(dt.timezone.utc)
            ahora_iso = ahora_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

            home_loc = f"{web}/"
            entradas = {
                home_loc: (
                    f"<url><loc>{html.escape(home_loc)}</loc>"
                    f"<lastmod>{ahora_iso}</lastmod>"
                    f"<changefreq>hourly</changefreq>"
                    f"<priority>1.0</priority></url>"
                )
            }

            db = _get_db_cached()
            encontrados = 0
            if db is not None and FieldFilter is not None:
                try:
                    query = (
                        db.collection("matches")
                        .where(filter=FieldFilter("fecha", "in", fechas))
                        .limit(MAX_URLS)
                    )
                    for d in query.stream():
                        x = d.to_dict() or {}
                        fecha_item = str(x.get("fecha") or "")[:10]
                        if fecha_item and fecha_item not in fechas_set:
                            continue
                        try:
                            prob_max = float(x.get("prob_max", 0) or 0)
                        except Exception:
                            prob_max = 0.0
                        estado = str(x.get("estado") or "").strip().upper()
                        if x.get("analisis_error") or prob_max <= 0 or not estado:
                            continue
                        gid = str(x.get("game_id") or d.id or "").strip()
                        if not gid:
                            continue
                        x_limpio = limpiar(x) if callable(limpiar) else x
                        lastmod = _normalizar_lastmod(x_limpio, ahora_iso)
                        loc_url = web + "/partido/" + quote(gid, safe="-_.")
                        if loc_url not in entradas:
                            freq = "hourly" if estado == "EN VIVO" else "daily"
                            entradas[loc_url] = (
                                f"<url><loc>{html.escape(loc_url)}</loc>"
                                f"<lastmod>{html.escape(lastmod)}</lastmod>"
                                f"<changefreq>{freq}</changefreq>"
                                f"<priority>0.8</priority></url>"
                            )
                            encontrados += 1
                except Exception:
                    _log_exc()

                if encontrados == 0:
                    for f in fechas:
                        try:
                            snap = db.collection("snapshots").document(f).get()
                            if not snap.exists:
                                continue
                            for x in ((snap.to_dict() or {}).get("partidos") or []):
                                if not isinstance(x, dict):
                                    continue
                                try:
                                    prob_max = float(x.get("prob_max", 0) or 0)
                                except Exception:
                                    prob_max = 0.0
                                fecha_item = str(x.get("fecha") or f)[:10]
                                estado = str(x.get("estado") or "").strip().upper()
                                gid = str(x.get("game_id") or x.get("id") or "").strip()
                                if (
                                    not gid
                                    or x.get("analisis_error")
                                    or prob_max <= 0
                                    or not estado
                                    or fecha_item not in fechas_set
                                ):
                                    continue
                                loc_url = web + "/partido/" + quote(gid, safe="-_.")
                                if loc_url not in entradas:
                                    lastmod = _normalizar_lastmod(x, ahora_iso)
                                    freq = "hourly" if estado == "EN VIVO" else "daily"
                                    entradas[loc_url] = (
                                        f"<url><loc>{html.escape(loc_url)}</loc>"
                                        f"<lastmod>{html.escape(lastmod)}</lastmod>"
                                        f"<changefreq>{freq}</changefreq>"
                                        f"<priority>0.8</priority></url>"
                                    )
                        except Exception:
                            _log_exc()

            filas = [entradas[home_loc]] + [
                entradas[k] for k in sorted(entradas.keys()) if k != home_loc
            ][: max(0, MAX_URLS - 1)]

            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                + "\n".join(filas)
                + "\n</urlset>"
            )
            self._xml(
                200,
                xml,
                cache="public, s-maxage=3600, stale-while-revalidate=7200",
                head_only=head_only,
                last_mod_dt=ahora_dt,
            )
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            _log_exc()
            self._xml(500, '<?xml version="1.0" encoding="UTF-8"?><error/>', head_only=head_only)
