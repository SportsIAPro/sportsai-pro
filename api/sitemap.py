"""KromoScore · /sitemap.xml — páginas indexables (partidos con análisis de ayer/hoy/mañana)."""
import html
import sys
import traceback
from datetime import timedelta
from http.server import BaseHTTPRequestHandler
from urllib.parse import quote

from google.cloud.firestore_v1.base_query import FieldFilter
from comun import get_db, config, ahora


class handler(BaseHTTPRequestHandler):
    def _xml(self, code, cuerpo, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(cuerpo.encode("utf-8"))

    def do_GET(self):
        try:
            web = (config().get("url_web") or "https://kromoscore.vercel.app").rstrip("/")
            fechas = [(ahora() + timedelta(days=o)).strftime("%Y-%m-%d") for o in (-1, 0, 1)]
            filas = [f"<url><loc>{html.escape(web)}/</loc></url>"]
            for d in get_db().collection("matches").where(filter=FieldFilter("fecha", "in", fechas)).stream():
                x = d.to_dict() or {}
                if x.get("analisis_error") or not float(x.get("prob_max", 0) or 0):
                    continue
                filas.append(
                    f"<url><loc>{html.escape(web + '/partido/' + quote(d.id))}</loc>"
                    f"<lastmod>{html.escape(str(x.get('fecha', '')))}</lastmod></url>"
                )
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                + "\n".join(filas)
                + "\n</urlset>"
            )
            self._xml(200, xml, cache="public, s-maxage=3600")
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._xml(500, '<?xml version="1.0" encoding="UTF-8"?><error/>')
