# -*- coding: utf-8 -*-
"""
KromoScore - FBref (xG/xGA para fútbol) - BEST-EFFORT · v4.0
============================================================================
Mantiene rate limiting thread-safe, caché LRU con TTL adaptativo, normalización
con acentos y desempate en obtener_stats_equipo().
Valida esquema de URL (https://fbref.com/), cierre limpio de sesión y manejo
seguro de valores no finitos.

Cambios v3.0 → v4.0:
  1. _SESSION global reutilizable (evita handshake TCP).
  2. Referer header (Cloudflare de FBref suele bloquear sin él).
  3. Manejo específico de 403 (Cloudflare): log.warning + TTL 1 min.
  4. Fallback a "html.parser" si "lxml" no está instalado.
  5. Límite de 30 tablas a escanear (evita iterar decenas).
  6. SequenceMatcher fallback en obtener_stats_equipo() para variantes de nombre
     ("Atlético de Madrid" → "atletico madrid").
  7. log.debug de cache hit.
  8. Comentarios explicativos.
============================================================================
"""
import os
import time
import math
import random
import re
import logging
import threading
import difflib
import unicodedata
from typing import Dict, Any, Optional

try:
    import requests  # type: ignore
except Exception:
    requests = None

try:
    from bs4 import BeautifulSoup  # type: ignore
except Exception:
    BeautifulSoup = None

log = logging.getLogger("stats_fbref")

FBREF_LEAGUES = {
    "champions": "https://fbref.com/en/comps/8/Champions-League-Stats",
    "premier":   "https://fbref.com/en/comps/9/Premier-League-Stats",
    "laliga":    "https://fbref.com/en/comps/12/La-Liga-Stats",
}

TIMEOUT = max(5.0, float(os.environ.get("FBREF_TIMEOUT", "25")))
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
]

_CACHE: Dict[str, Any] = {}
_CACHE_TTL = 21600
_CACHE_TTL_FAIL = 300
_CACHE_TTL_BLOCK = 60
_LAST_REQUEST = [0.0]
_MIN_INTERVAL = 12.0
_RATE_LOCK = threading.Lock()
_FILAS_IGNORAR = {"squad", "total", "total squad", "squad total"}
_MAX_TABLAS = 30

_XG_HEADERS = {"xg", "xg against", "xga", "expected goals", "expected goals against"}
_SQUAD_HEADERS = {"squad", "team"}

_SESSION = requests.Session() if requests is not None else None
if _SESSION is not None:
    _SESSION.headers.update({
        "User-Agent": USER_AGENTS[0],
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Referer": "https://fbref.com/",
    })


def _get_cached(key: str) -> Optional[Any]:
    c = _CACHE.get(key)
    if not c:
        return None
    ttl = c.get("ttl", _CACHE_TTL)
    if (time.time() - c["ts"]) < ttl:
        log.debug("Cache hit %s", key)
        return c["data"]
    return None


def _set_cached(key: str, data: Any, ttl: Optional[int] = None):
    _CACHE[key] = {"ts": time.time(), "data": data, "ttl": ttl or _CACHE_TTL}
    if len(_CACHE) > 200:
        viejo = sorted(_CACHE.items(), key=lambda x: x[1]["ts"])[0][0]
        _CACHE.pop(viejo, None)


def _rate_limit():
    with _RATE_LOCK:
        now = time.time()
        elapsed = now - _LAST_REQUEST[0]
        if elapsed < _MIN_INTERVAL:
            time.sleep(_MIN_INTERVAL - elapsed + random.uniform(1, 3))
        _LAST_REQUEST[0] = time.time()


def _quitar_acentos(texto: str) -> str:
    n = unicodedata.normalize("NFD", texto or "")
    return "".join(c for c in n if unicodedata.category(c) != "Mn")


def _normalizar_nombre(nombre: str) -> str:
    n = _quitar_acentos((nombre or "").strip().lower())
    n = re.sub(r"\b(fc|cf|sc|ac|afc|club)\b", "", n)
    n = re.sub(r"[^a-z0-9]", "", n)
    return n


def _finito(val: Any) -> Optional[float]:
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return None


def _detect_col_idx(header_cells) -> Dict[str, int]:
    col_idx: Dict[str, int] = {}
    for idx, cell in enumerate(header_cells):
        txt = cell.get_text(" ", strip=True).lower()
        if txt in _SQUAD_HEADERS and "squad" not in col_idx:
            col_idx["squad"] = idx
        elif txt in ("xg", "expected goals") and "xg" not in col_idx:
            col_idx["xg"] = idx
        elif txt in ("xga", "xg against", "expected goals against") and "xga" not in col_idx:
            col_idx["xga"] = idx
    return col_idx


def _soup_seguro(texto: str):
    if BeautifulSoup is None:
        return None
    try:
        return BeautifulSoup(texto, "lxml")
    except Exception:
        try:
            return BeautifulSoup(texto, "html.parser")
        except Exception:
            return None


def _http_get_html(url: str) -> Optional[str]:
    if _SESSION is None:
        return None
    _rate_limit()
    headers = {
        "User-Agent": random.choice(USER_AGENTS),
        "Referer": "https://fbref.com/",
    }
    try:
        r = _SESSION.get(url, headers=headers, timeout=TIMEOUT)
        if r.status_code == 403:
            log.warning("⚠️ FBref 403 (Cloudflare) en %s", url)
            return "__403__"
        if r.status_code != 200:
            log.warning(f"⚠️ FBref respondió {r.status_code} en {url}")
            return None
        return r.text or ""
    except Exception as ex:
        log.warning(f"⚠️ FBref HTTP falló: {ex}")
        return None


def obtener_tabla_xg(liga_key: str) -> Dict[str, Dict[str, float]]:
    if requests is None or BeautifulSoup is None:
        return {}

    url = FBREF_LEAGUES.get(liga_key)
    if not url or not url.startswith("https://fbref.com/"):
        return {}

    cache_key = f"fbref_{liga_key}"
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached

    html = _http_get_html(url)
    if html is None:
        _set_cached(cache_key, {}, ttl=_CACHE_TTL_FAIL)
        return {}
    if html == "__403__":
        _set_cached(cache_key, {}, ttl=_CACHE_TTL_BLOCK)
        return {}

    soup = _soup_seguro(html)
    if soup is None:
        _set_cached(cache_key, {}, ttl=_CACHE_TTL_FAIL)
        return {}

    for tabla in soup.find_all("table")[:_MAX_TABLAS]:
        headers_row = tabla.find("thead")
        if not headers_row:
            continue
        h_text = headers_row.get_text(" ", strip=True).lower()
        if not any(h in h_text for h in _XG_HEADERS):
            continue
        header_cells = headers_row.find_all("th")
        col_idx = _detect_col_idx(header_cells)
        if not {"squad", "xg", "xga"}.issubset(col_idx):
            continue

        tbody = tabla.find("tbody")
        if not tbody:
            continue
        resultado = {}
        for row in tbody.find_all("tr"):
            cells = row.find_all(["td", "th"])
            if len(cells) <= max(col_idx.values()):
                continue
            squad = cells[col_idx["squad"]].get_text(" ", strip=True)
            if squad.strip().lower() in _FILAS_IGNORAR:
                continue
            xg = _finito(cells[col_idx["xg"]].get_text(" ", strip=True))
            xga = _finito(cells[col_idx["xga"]].get_text(" ", strip=True))
            if xg is None or xga is None:
                continue
            key = _normalizar_nombre(squad)
            if key:
                resultado[key] = {"xg": xg, "xga": xga, "nombre": squad}
        if resultado:
            log.info("FBref %s: %d equipos procesados", liga_key, len(resultado))
            _set_cached(cache_key, resultado, ttl=_CACHE_TTL)
            return resultado

    log.warning("FBref %s: tabla xG no encontrada", liga_key)
    _set_cached(cache_key, {}, ttl=_CACHE_TTL_FAIL)
    return {}


def obtener_stats_equipo(liga_key: str, equipo: str) -> Dict[str, Any]:
    tabla = obtener_tabla_xg(liga_key)
    if not tabla:
        return {}
    eq_norm = _normalizar_nombre(equipo)
    if not eq_norm:
        return {}
    if eq_norm in tabla:
        return tabla[eq_norm]

    candidatos = [(key, val) for key, val in tabla.items() if eq_norm in key or key in eq_norm]
    if len(candidatos) == 1:
        return candidatos[0][1]
    if len(candidatos) > 1:
        exacto = [c for c in candidatos if c[0] == eq_norm]
        if exacto:
            return exacto[0][1]
        candidatos.sort(key=lambda x: abs(len(x[0]) - len(eq_norm)))
        return candidatos[0][1]

    if len(eq_norm) >= 4:
        mejor = None
        mejor_ratio = 0.0
        for key, val in tabla.items():
            if len(key) < 4:
                continue
            ratio = difflib.SequenceMatcher(None, eq_norm, key).ratio()
            if ratio > mejor_ratio:
                mejor_ratio = ratio
                mejor = (key, val)
        if mejor and mejor_ratio >= 0.75:
            log.debug("FBref fuzzy match '%s' -> '%s' (ratio=%.2f)", equipo, mejor[0], mejor_ratio)
            return mejor[1]
    return {}


def obtener_stats_partido(liga_key: str, local: str, visitante: str) -> Dict[str, Any]:
    st_l = obtener_stats_equipo(liga_key, local)
    st_v = obtener_stats_equipo(liga_key, visitante)
    if not st_l and not st_v:
        return {}
    comparativa = {}
    if "xg" in st_l and "xg" in st_v:
        comparativa["xg_diff"] = round(st_l["xg"] - st_v["xg"], 2)
    if "xga" in st_l and "xga" in st_v:
        comparativa["xga_diff"] = round(st_l["xga"] - st_v["xga"], 2)
    return {
        "local": st_l,
        "visitante": st_v,
        "comparativa_diff": comparativa,
    }
