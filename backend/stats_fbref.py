# -*- coding: utf-8 -*-
"""
KromoScore - FBref (xG/xGA para fútbol) - BEST-EFFORT · v2.0
⚠️ FBref está detrás de Cloudflare Bot Management
- El scraping falla ~30-50% de las veces
- Rate limiting agresivo obligatorio (12s entre requests)
- Usar SOLO como enriquecimiento opcional, NUNCA en camino crítico
- Fallback silencioso: si falla, el partido se analiza igual con TheSportsDB/ESPN
- Solo se llama para top 10 partidos (desde main.py)
- v2.0: normalización de nombres con acentos + no eliminar city/united + thread-safe + logging
"""
import os
import time
import random
import re
import logging
import threading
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

TIMEOUT = float(os.environ.get("FBREF_TIMEOUT", "25"))
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
]

_CACHE: Dict[str, Any] = {}
_CACHE_TTL = 21600
_LAST_REQUEST = [0.0]
_MIN_INTERVAL = 12.0
_RATE_LOCK = threading.Lock()
_FILAS_IGNORAR = {"squad", "total", "total squad", "squad total"}


def _get_cached(key: str) -> Optional[Any]:
    c = _CACHE.get(key)
    if c and (time.time() - c["ts"]) < _CACHE_TTL:
        return c["data"]
    return None


def _set_cached(key: str, data: Any):
    _CACHE[key] = {"ts": time.time(), "data": data}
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


def obtener_tabla_xg(liga_key: str) -> Dict[str, Dict[str, float]]:
    if requests is None or BeautifulSoup is None:
        return {}

    url = FBREF_LEAGUES.get(liga_key)
    if not url:
        return {}

    cache_key = f"fbref_{liga_key}"
    cached = _get_cached(cache_key)
    if cached is not None:
        return cached

    _rate_limit()
    headers = {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,/;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    }
    try:
        r = requests.get(url, headers=headers, timeout=TIMEOUT)
        if r.status_code != 200:
            _set_cached(cache_key, {})
            return {}
        soup = BeautifulSoup(r.text, "lxml")
        tablas = soup.find_all("table")
        for tabla in tablas:
            headers_row = tabla.find("thead")
            if not headers_row:
                continue
            h_text = headers_row.get_text(" ", strip=True).lower()
            if "xg" not in h_text or "xga" not in h_text:
                continue
            header_cells = headers_row.find_all("th")
            col_idx = {}
            for idx, cell in enumerate(header_cells):
                txt = cell.get_text(" ", strip=True).lower()
                if txt == "squad":
                    col_idx["squad"] = idx
                elif txt == "xg":
                    col_idx["xg"] = idx
                elif txt == "xga":
                    col_idx["xga"] = idx
            if "squad" not in col_idx or "xg" not in col_idx or "xga" not in col_idx:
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
                try:
                    xg = float(cells[col_idx["xg"]].get_text(" ", strip=True))
                    xga = float(cells[col_idx["xga"]].get_text(" ", strip=True))
                except Exception:
                    continue
                key = _normalizar_nombre(squad)
                if key:
                    resultado[key] = {"xg": xg, "xga": xga, "nombre": squad}
            if resultado:
                _set_cached(cache_key, resultado)
                return resultado
        _set_cached(cache_key, {})
        return {}
    except Exception as ex:
        log.warning(f"⚠️ FBref {liga_key} falló: {ex}")
        _set_cached(cache_key, {})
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
    candidatos = []
    for key, val in tabla.items():
        if eq_norm in key or key in eq_norm:
            candidatos.append((key, val))
    if len(candidatos) == 1:
        return candidatos[0][1]
    if len(candidatos) > 1:
        exacto = [c for c in candidatos if c[0] == eq_norm]
        if exacto:
            return exacto[0][1]
        candidatos.sort(key=lambda x: abs(len(x[0]) - len(eq_norm)))
        return candidatos[0][1]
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
