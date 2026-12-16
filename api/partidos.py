import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from fuentes import (
    DEPORTE_POR_LIGA,
    NOMBRE_LIGA,
    TZ_VZLA,
    _clave_match,
    _normalizar_texto,
    obtener_partidos_y_contexto,
)

try:
    import firebase_admin
    from firebase_admin import credentials, firestore
except Exception:
    firebase_admin = None
    firestore = None


def _crear_sesion_http() -> requests.Session:
    s = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update({"User-Agent": "KromoScore-Partidos/7.4"})
    return s


HTTP = _crear_sesion_http()

_CACHE_PARTIDOS: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _init_firestore_lectura() -> Optional[Any]:
    if not firebase_admin or not firestore:
        return None
    if firebase_admin._apps:
        return firestore.client()
    sa_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    try:
        if sa_json:
            cred = credentials.Certificate(json.loads(sa_json))
            firebase_admin.initialize_app(cred)
        else:
            firebase_admin.initialize_app()
        return firestore.client()
    except Exception:
        return None


def _leer_partidos_firestore(db: Optional[Any], fecha_ve: str) -> List[Dict[str, Any]]:
    if not db:
        return []
    salida: List[Dict[str, Any]] = []
    try:
        docs = db.collection("matches").where("fecha", "==", fecha_ve).stream()
        for doc in docs:
            d = doc.to_dict() or {}
            d.setdefault("id", doc.id)
            salida.append(d)
    except Exception:
        pass
    return salida


def _leer_historial_firestore(db: Optional[Any], limite: int = 7) -> List[Dict[str, Any]]:
    if not db:
        return []
    filas: List[Dict[str, Any]] = []
    try:
        docs = db.collection("historial").order_by("fecha", direction=firestore.Query.DESCENDING).limit(limite).stream()
        for doc in docs:
            d = doc.to_dict() or {}
            d.setdefault("fecha", doc.id)
            filas.append(d)
    except Exception:
        try:
            for doc in db.collection("historial").stream():
                d = doc.to_dict() or {}
                d.setdefault("fecha", doc.id)
                filas.append(d)
        except Exception:
            pass
    filas.sort(key=lambda x: str(x.get("fecha", "")))
    return filas[-limite:]


def _sanitizar_partido_publico(p: Dict[str, Any]) -> Dict[str, Any]:
    copia = dict(p)
    es_vip = bool(copia.get("es_vip"))
    es_gratis = bool(copia.get("pick_gratis"))
    if es_vip and not es_gratis:
        copia["pick"] = ""
        copia["pick_recomendado"] = ""
        copia["tipo_mercado"] = ""
        copia["marcador_estimado"] = ""
        copia["edge_pct"] = None
        copia["bloqueado_vip"] = True
    else:
        copia["bloqueado_vip"] = False
    return copia


def obtener_payload_partidos(fecha_arg: Optional[str] = None, forzar_refresco: bool = False) -> Dict[str, Any]:
    ahora_ve = datetime.now(TZ_VZLA)
    fecha_ve = fecha_arg or ahora_ve.strftime("%Y-%m-%d")
    clave_cache = f"payload:{fecha_ve}"

    if not forzar_refresco and clave_cache in _CACHE_PARTIDOS:
        ts, cached = _CACHE_PARTIDOS[clave_cache]
        if (time.time() - ts) < 120:
            return cached

    db = _init_firestore_lectura()
    partidos_fs = _leer_partidos_firestore(db, fecha_ve)
    historial_fs = _leer_historial_firestore(db, limite=7)

    if partidos_fs:
        publicos = [_sanitizar_partido_publico(p) for p in partidos_fs]
        payload = {
            "fecha": fecha_ve,
            "total": len(publicos),
            "partidos": publicos,
            "historial": historial_fs,
            "fuente": "firestore",
        }
        _CACHE_PARTIDOS[clave_cache] = (time.time(), payload)
        return payload

    partidos_vivo, _ = obtener_partidos_y_contexto(
        fecha_yyyymmdd=fecha_ve.replace("-", ""),
        incluir_historial_previo=True,
    )

    normalizados: List[Dict[str, Any]] = []
    for idx, p in enumerate(partidos_vivo):
        dep = p.get("deporte") or DEPORTE_POR_LIGA.get(p.get("liga", ""), "Fútbol")
        sin_empate = dep.upper() in ("NBA", "MLB", "LVBP", "NHL", "NFL")
        p_loc = 58 if not sin_empate else 56
        p_emp = 0 if sin_empate else 22
        p_vis = 100 - p_loc - p_emp
        normalizados.append(
            {
                **p,
                "deporte": dep,
                "nombre_liga": p.get("nombre_liga") or NOMBRE_LIGA.get(p.get("liga", ""), p.get("liga", "")),
                "prob_local": p_loc,
                "prob_empate": p_emp,
                "prob_visitante": p_vis,
                "confianza_pct": max(p_loc, p_vis),
                "pick_gratis": idx == 0,
                "es_vip": False,
                "bloqueado_vip": False,
            }
        )

    payload = {
        "fecha": fecha_ve,
        "total": len(normalizados),
        "partidos": normalizados,
        "historial": historial_fs,
        "fuente": "en_vivo_sin_ia",
    }
    _CACHE_PARTIDOS[clave_cache] = (time.time(), payload)
    return payload
