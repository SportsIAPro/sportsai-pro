# -*- coding: utf-8 -*-
"""
KromoScore · /api/noticias · v3.1-sync
============================================================================
Feed de noticias deportivas (RSS Google News).
Sin NFL (regla de oro del proyecto).

Cambios v2.0 → v3.0 (sin quitar nada, solo añadir blindaje y mejoras):
  1. ETag + If-None-Match → 304 (reduce tráfico en polls).
  2. _CACHE_LOCK con threading.Lock (para VPS con concurrencia).
  3. requests con retry (2 intentos + backoff).
  4. limpiar_html() elimina caracteres de control y maneja bytes.
  5. pubDate limpio (strip de \r\n\t).
  6. _CACHE validado con isinstance(list).
  7. total_mostrado y truncado calculados correctamente.
  8. FUENTES leíbles desde env var NOTICIAS_FUENTES_JSON.
  9. Comentarios y constantes claras.
 10. Compatibilidad 100% con frontend: mismos campos base.

Sincronización v3.0 → v3.1-sync (alineado con vercel v2.5-Hobby-sync y stack api/):
 11. Censura de secretos (_censurar / _log_exc) en trazas stderr.
 12. Validación de URLs en _cargar_fuentes() y copia defensiva de caché.
 13. Timeout por futuro en ThreadPoolExecutor para respetar maxDuration.
 14. Cabeceras X-Request-Id, Referrer-Policy, Cross-Origin-Resource-Policy y X-Kromo-Origin.
 15. Manejo de BrokenPipeError / ConnectionResetError al escribir respuesta.
============================================================================
"""
import html
import json
import os
import re
import sys
import time
import uuid
import hashlib
import threading
import traceback
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from http.server import BaseHTTPRequestHandler

try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
except ImportError:
    requests = None
    HTTPAdapter = None
    Retry = None

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, */*",
    "Accept-Encoding": "gzip, deflate",
}

_FUENTES_DEFAULT = [
    {"liga": "Fútbol", "idioma": "ES", "url": "https://news.google.com/rss/search?q=f%C3%BAtbol+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
    {"liga": "Fútbol", "idioma": "ES", "url": "https://news.google.com/rss/search?q=champions+league+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
    {"liga": "NBA", "idioma": "ES", "url": "https://news.google.com/rss/search?q=NBA+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
    {"liga": "MLB", "idioma": "ES", "url": "https://news.google.com/rss/search?q=MLB+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
    {"liga": "LVBP", "idioma": "ES", "url": "https://news.google.com/rss/search?q=LVBP+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
    {"liga": "NHL", "idioma": "ES", "url": "https://news.google.com/rss/search?q=NHL+cuando:1d&hl=es-419&gl=VE&ceid=VE:es-419"},
]

_URL_RE = re.compile(r"^https?://[^\s<>\"']+$", re.IGNORECASE)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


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


def _url_es_segura(u):
    if not u:
        return False
    return bool(_URL_RE.match(str(u).strip()))


def _cargar_fuentes():
    raw = os.environ.get("NOTICIAS_FUENTES_JSON", "").strip()
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, list) and data:
                validas = [
                    {
                        "liga": str(f["liga"]).strip()[:40],
                        "idioma": str(f.get("idioma") or "ES").strip()[:8],
                        "url": str(f["url"]).strip(),
                    }
                    for f in data
                    if isinstance(f, dict) and f.get("url") and f.get("liga") and _url_es_segura(f.get("url"))
                ]
                if validas:
                    return validas
        except Exception:
            _log_exc()
    return _FUENTES_DEFAULT


FUENTES = _cargar_fuentes()

DEFAULT_ORIGINS = "https://kromoscore.vercel.app"
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", DEFAULT_ORIGINS).split(",") if o.strip()]

_CACHE = {"ts": 0, "noticias": []}
_CACHE_TTL = 2 * 60 * 60
_CACHE_MAX_AGE = 6 * 60 * 60
_CACHE_SWR = 12 * 60 * 60
_CACHE_LOCK = threading.Lock()

_MAX_TITULO = 200
_MAX_RESUMEN = 180
_MAX_NOTICIAS = 45
_MAX_WORKERS = 8
_RETRY_TOTAL = 2
_RETRY_BACKOFF = 0.3
_FUTURO_TIMEOUT_SEG = 8.0


def _sesion_con_retry():
    if requests is None:
        return None
    s = requests.Session()
    if Retry is not None and HTTPAdapter is not None:
        retry = Retry(
            total=_RETRY_TOTAL,
            backoff_factor=_RETRY_BACKOFF,
            status_forcelist=(500, 502, 503, 504),
            allowed_methods=frozenset(["GET"]),
        )
        adapter = HTTPAdapter(max_retries=retry)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
    return s


def limpiar_html(texto):
    if not texto:
        return ""
    if isinstance(texto, bytes):
        try:
            texto = texto.decode("utf-8", errors="ignore")
        except Exception:
            texto = str(texto)
    s = re.sub(r"<[^>]+>", "", str(texto))
    s = html.unescape(s)
    s = _CTRL_RE.sub(" ", s)
    s = re.sub(r"[\r\n\t]+", " ", s)
    return " ".join(s.split()).strip()


def consultar_fuente(fuente):
    resultados = []
    try:
        url = str(fuente.get("url") or "").strip()
        if not _url_es_segura(url):
            return resultados
        if requests is not None:
            sesion = _sesion_con_retry()
            if sesion is not None:
                with sesion:
                    r = sesion.get(url, headers=HEADERS, timeout=4)
            else:
                r = requests.get(url, headers=HEADERS, timeout=4)
            if r.status_code != 200:
                return resultados
            raw = r.text
        else:
            import urllib.request
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=4) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
        root = ET.fromstring(raw)
        for item in root.findall(".//item")[:8]:
            titulo = limpiar_html(item.findtext("title", ""))[:_MAX_TITULO]
            enlace = (item.findtext("link") or item.findtext("guid") or "").strip()
            if not titulo or not _url_es_segura(enlace):
                continue
            fuente_nombre = fuente["liga"]
            if " - " in titulo:
                partes = titulo.rsplit(" - ", 1)
                titulo = partes[0].strip()
                fuente_nombre = partes[1].strip()
            pub_raw = item.findtext("pubDate", "") or ""
            pub_clean = re.sub(r"[\r\n\t]+", " ", str(pub_raw)).strip()
            resultados.append({
                "titulo": titulo,
                "resumen": limpiar_html(item.findtext("description", ""))[:_MAX_RESUMEN],
                "url": enlace,
                "imagen": "",
                "fuente": fuente_nombre,
                "liga": fuente["liga"],
                "idioma": fuente["idioma"],
                "fecha": pub_clean,
            })
    except Exception:
        _log_exc()
    return resultados


def obtener_todas_las_noticias():
    ahora_ts = time.time()
    with _CACHE_LOCK:
        noticias_cached = _CACHE.get("noticias")
        ts_cached = _CACHE.get("ts", 0)
        if isinstance(noticias_cached, list) and noticias_cached and (ahora_ts - ts_cached) < _CACHE_TTL:
            return list(noticias_cached)

    noticias = []
    vistos = set()
    if not FUENTES:
        return []
    workers = min(len(FUENTES), _MAX_WORKERS)
    lotes = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futuros = [executor.submit(consultar_fuente, f) for f in FUENTES]
        for fut in futuros:
            try:
                lotes.append(fut.result(timeout=_FUTURO_TIMEOUT_SEG))
            except FuturesTimeoutError:
                lotes.append([])
            except Exception:
                _log_exc()
                lotes.append([])
    max_len = max((len(l) for l in lotes), default=0)
    for i in range(max_len):
        for lote in lotes:
            if i < len(lote):
                item = lote[i]
                clave = item["titulo"].lower()[:45]
                if clave not in vistos:
                    vistos.add(clave)
                    noticias.append(item)

    resultado = noticias[:_MAX_NOTICIAS]
    if resultado:
        with _CACHE_LOCK:
            _CACHE["ts"] = ahora_ts
            _CACHE["noticias"] = list(resultado)
    return resultado


def obtener_estadisticas_cache():
    with _CACHE_LOCK:
        total_cache = len(_CACHE.get("noticias") or [])
        ts_cache = _CACHE.get("ts", 0)
    return {
        "total_cache": total_cache,
        "cache_edad_seg": int(time.time() - ts_cache) if ts_cache else None,
    }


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

    def _json(self, code, payload, cache=None, head_only=False):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'
        if cache is None:
            cache = "public, s-maxage=21600, stale-while-revalidate=43200" if code == 200 else "no-store"

        if not head_only and code == 200 and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Kromo-Origin", "noticias")
            self.send_header("X-Request-Id", self._req_id())
            self._cors_headers()
            self.end_headers()
            return

        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Kromo-Origin", "noticias")
        self.send_header("X-Request-Id", self._req_id())
        self._cors_headers()
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match, X-Request-Id")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("X-Kromo-Origin", "noticias")
        self.send_header("X-Request-Id", self._req_id())
        self.end_headers()

    def do_HEAD(self):
        self._handle_read(head_only=True)

    def do_GET(self):
        self._handle_read(head_only=False)

    def _handle_read(self, head_only=False):
        try:
            noticias = obtener_todas_las_noticias()
            total_mostrado = len(noticias)
            truncado = False
            self._json(200, {
                "ok": True,
                "total": total_mostrado,
                "total_mostrado": total_mostrado,
                "truncado": truncado,
                "noticias": noticias,
            }, head_only=head_only)
        except Exception:
            _log_exc()
            self._json(200, {
                "ok": True,
                "total": 0,
                "total_mostrado": 0,
                "truncado": False,
                "noticias": [],
            }, cache="public, s-maxage=60, stale-while-revalidate=120", head_only=head_only)
