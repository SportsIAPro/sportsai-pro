# -*- coding: utf-8 -*-
"""
KromoScore · /sitemap.xml (v2.4)
- Páginas indexables (partidos con análisis de ayer/hoy/mañana).
- Soporta GET y HEAD con ETag ligero (304 Not Modified).
- Deduplicación por URL, orden determinista, validación estricta de fecha en snapshots y fallback seguro.
"""
import datetime as dt
import hashlib
import html
import os
import sys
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
MAX_URLS = 1000


def _normalizar_lastmod(doc_dict, fallback_iso):
    if isinstance(doc_dict, dict):
        act = doc_dict.get("actualizado_en")
        if isinstance(act, dt.datetime):
            return act.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        fecha_raw = doc_dict.get("fecha")
    else:
        fecha_raw = doc_dict
    fecha_partido = str(fecha_raw or "").strip()
    if len(fecha_partido) >= 10 and fecha_partido[4] == "-" and fecha_partido[7] == "-":
        return fecha_partido[:10] + "T00:00:00Z"
    return fallback_iso


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _xml(self, code, cuerpo, cache="no-store", head_only=False):
        body = cuerpo.encode("utf-8")
        etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'

        if not head_only and code == 200 and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self._cors_headers()
            self.end_headers()
            return

        self.send_response(code)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("ETag", etag)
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
        self._xml(405, '<?xml version="1.0" encoding="UTF-8"?><error>method_not_allowed</error>')

    def do_HEAD(self):
        self._handle_read(head_only=True)

    def do_GET(self):
        self._handle_read(head_only=False)

    def _handle_read(self, head_only: bool):
        try:
            cfg = config() if callable(config) else {}
            web = (cfg.get("url_web") or "https://kromoscore.vercel.app").rstrip("/")
            hoy_ve = ahora() if callable(ahora) else dt.datetime.now(dt.timezone(dt.timedelta(hours=-4)))
            fechas = [(hoy_ve + dt.timedelta(days=o)).strftime("%Y-%m-%d") for o in (-1, 0, 1)]
            fechas_set = set(fechas)
            ahora_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            home_loc = f"{web}/"
            entradas = {
                home_loc: (
                    f"<url><loc>{html.escape(home_loc)}</loc>"
                    f"<lastmod>{ahora_iso}</lastmod>"
                    f"<changefreq>hourly</changefreq>"
                    f"<priority>1.0</priority></url>"
                )
            }

            db = get_db() if callable(get_db) else None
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
                        loc_url = web + "/partido/" + quote(gid, safe="-_")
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
                    traceback.print_exc(file=sys.stderr)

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
                                loc_url = web + "/partido/" + quote(gid, safe="-_")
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
                            pass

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
            )
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._xml(500, '<?xml version="1.0" encoding="UTF-8"?><error/>', head_only=head_only)
