"""
KromoScore · /api/noticias — Feed de noticias deportivas (RSS Google News)
- Sin NFL (regla de oro del proyecto)
- Caché de borde agresivo (6h) + caché en memoria (2h) → mínimas invocaciones
- CORS con whitelist (ALLOWED_ORIGINS env var)
- Fallback silencioso: si todos los RSS fallan, devuelve [] (el frontend muestra noticias locales de Firestore)
"""
import json
import os
import re
import sys
import time
import traceback
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
}

FUENTES = [
    {"liga": "Fútbol", "idioma": "ES", "url": "https://news.google.com/rss/search?q=f%C3%BAtbol+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
    {"liga": "Fútbol", "idioma": "ES", "url": "https://news.google.com/rss/search?q=champions+league+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
    {"liga": "NBA", "idioma": "ES", "url": "https://news.google.com/rss/search?q=NBA+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
    {"liga": "MLB", "idioma": "ES", "url": "https://news.google.com/rss/search?q=MLB+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
    {"liga": "LVBP", "idioma": "ES", "url": "https://news.google.com/rss/search?q=LVBP+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
    {"liga": "NHL", "idioma": "ES", "url": "https://news.google.com/rss/search?q=NHL+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
]

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]

_CACHE = {"ts": 0, "noticias": []}
_CACHE_TTL = 2 * 60 * 60
_CACHE_MAX_AGE = 6 * 60 * 60
_CACHE_SWR = 12 * 60 * 60


def limpiar_html(texto):
    if not texto:
        return ""
    limpio = re.sub(r"<[^>]+>", "", texto)
    limpio = (limpio.replace("&nbsp;", " ").replace("&amp;", "&")
              .replace("&quot;", '"').replace("&#39;", "'"))
    return " ".join(limpio.split()).strip()


def consultar_fuente(fuente):
    resultados = []
    try:
        req = urllib.request.Request(fuente["url"], headers=HEADERS)
        with urllib.request.urlopen(req, timeout=4) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
        root = ET.fromstring(raw)
        for item in root.findall(".//item")[:8]:
            titulo = limpiar_html(item.findtext("title", ""))
            enlace = (item.findtext("link") or "").strip()
            if not titulo or not enlace:
                continue
            fuente_nombre = fuente["liga"]
            if " - " in titulo:
                partes = titulo.rsplit(" - ", 1)
                titulo = partes[0].strip()
                fuente_nombre = partes[1].strip()
            resultados.append({
                "titulo": titulo,
                "resumen": limpiar_html(item.findtext("description", ""))[:180],
                "url": enlace,
                "imagen": "",
                "fuente": fuente_nombre,
                "liga": fuente["liga"],
                "idioma": fuente["idioma"],
                "fecha": (item.findtext("pubDate") or "").strip(),
            })
    except Exception:
        pass
    return resultados


def obtener_todas_las_noticias():
    ahora_ts = time.time()
    if _CACHE["noticias"] and (ahora_ts - _CACHE["ts"]) < _CACHE_TTL:
        return _CACHE["noticias"]

    noticias = []
    vistos = set()
    if not FUENTES:
        return []
    with ThreadPoolExecutor(max_workers=len(FUENTES)) as executor:
        lotes = list(executor.map(consultar_fuente, FUENTES))
    max_len = max((len(l) for l in lotes), default=0)
    for i in range(max_len):
        for lote in lotes:
            if i < len(lote):
                item = lote[i]
                clave = item["titulo"].lower()[:45]
                if clave not in vistos:
                    vistos.add(clave)
                    noticias.append(item)

    resultado = noticias[:45]
    _CACHE["ts"] = ahora_ts
    _CACHE["noticias"] = resultado
    return resultado


class handler(BaseHTTPRequestHandler):
    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _json(self, code, payload, cache="public, s-maxage=21600, stale-while-revalidate=43200"):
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
            noticias = obtener_todas_las_noticias()
            self._json(200, {"ok": True, "total": len(noticias), "noticias": noticias})
        except Exception:
            traceback.print_exc(file=sys.stderr)
            self._json(200, {"ok": True, "total": 0, "noticias": []},
                       cache="public, s-maxage=60, stale-while-revalidate=120")
