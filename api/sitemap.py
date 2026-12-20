"""KromoScore · /sitemap.xml — páginas indexables (partidos con análisis de ayer/hoy/mañana)."""
import html
import os
import sys
import traceback
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler
from urllib.parse import quote

from google.cloud.firestore_v1.base_query import FieldFilter
from comun import get_db, config, ahora, limpiar

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]
MAX_URLS = 1000


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _xml(self, code, cuerpo, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(cuerpo.encode("utf-8"))

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_GET(self):
        try:
            web = (config().get("url_web") or "https://kromoscore.vercel.app").rstrip("/")
            fechas = [(ahora() + timedelta(days=o)).strftime("%Y-%m-%d") for o in (-1, 0, 1)]
            ahora_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            filas = [
                f"<url><loc>{html.escape(web)}/</loc>"
                f"<lastmod>{ahora_iso}</lastmod>"
                f"<changefreq>hourly</changefreq>"
                f"<priority>1.0</priority></url>"
            ]
            db = get_db()
            if db is not None:
                query = (
                    db.collection("matches")
                    .where(filter=FieldFilter("fecha", "in", fechas))
                    .limit(MAX_URLS)
                )
                for d in query.stream():
                    x = d.to_dict() or {}
                    if x.get("analisis_error") or not float(x.get("prob_max", 0) or 0):
                        continue
                    fecha_raw = limpiar(x.get("fecha"))
                    fecha_partido = str(fecha_raw) if fecha_raw else ahora_iso[:10]
                    if len(fecha_partido) >= 10 and fecha_partido[4] == "-" and fecha_partido[7] == "-":
                        lastmod = fecha_partido[:10] + "T00:00:00Z"
                    else:
                        lastmod = ahora_iso
                    filas.append(
                        f"<url><loc>{html.escape(web + '/partido/' + quote(d.id))}</loc>"
                        f"<lastmod>{html.escape(lastmod)}</lastmod>"
                        f"<changefreq>daily</changefreq>"
                        f"<priority>0.8</priority></url>"
                    )
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                + "\n".join(filas)
                + "\n</urlset>"
            )
            self._xml(200, xml, cache="public, s-maxage=3600, stale-while-revalidate=7200")
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._xml(500, '<?xml version="1.0" encoding="UTF-8"?><error/>')
