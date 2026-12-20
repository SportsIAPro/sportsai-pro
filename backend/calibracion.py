# -*- coding: utf-8 -*-
"""
KromoScore - Calibración de probabilidades (ECE + bins + ajuste) v2.5
- Idempotente por match_id saneado en Firestore `calibracion`.
- Validación estricta de floats (sin NaN/inf en prob ni edge_pct), normalización
  de fecha YYYY-MM-DD y guardas en ajuste de probabilidad.
"""
import re
import math
import logging
import datetime as dt
from typing import Dict, Any, List, Optional
from collections import defaultdict

from google.cloud.firestore_v1.base_query import FieldFilter

log = logging.getLogger("calibracion")

MIN_MUESTRAS_POR_BIN = 15
MIN_TOTAL_PARA_MOSTRAR = 200
MAX_DOCS_SCAN = 1000


def _normalizar_fecha_str(fecha_val) -> str:
    if not fecha_val:
        return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    s = str(fecha_val).strip()
    if len(s) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s[:10]
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def _float_seguro(val) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return None


def _doc_id_seguro(raw_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", str(raw_id or "").strip())[:120]


def guardar_calibracion(db, match: Dict[str, Any], vip: Dict[str, Any], acerto: bool):
    if db is None or not isinstance(match, dict) or not isinstance(vip, dict):
        return
    try:
        match_id = str(match.get("id") or match.get("game_id") or "").strip()
        if not match_id:
            return
        doc_id = _doc_id_seguro(match_id)
        if not doc_id:
            return

        prob = vip.get("prob_pick") if vip.get("prob_pick") is not None else vip.get("prob_max")
        prob_f = _float_seguro(prob)
        prob_val = round(max(0.0, min(100.0, prob_f)), 2) if prob_f is not None else None

        edge_f = _float_seguro(vip.get("edge_pct"))
        edge_val = round(edge_f, 2) if edge_f is not None else None

        doc = {
            "match_id": match_id,
            "deporte": match.get("deporte") or match.get("sport"),
            "liga": match.get("liga") or match.get("league"),
            "prob_predicha": prob_val,
            "tipo_mercado": vip.get("tipo_mercado") or vip.get("mercado"),
            "linea_mercado": vip.get("linea_mercado"),
            "pick": vip.get("pick_recomendado"),
            "edge_pct": edge_val,
            "acerto": bool(acerto),
            "fecha": _normalizar_fecha_str(match.get("fecha_utc") or match.get("fecha")),
            "creado_en": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        db.collection("calibracion").document(doc_id).set(doc, merge=True)
    except Exception as ex:
        log.warning(f"⚠️ Error guardando calibración: {ex}")


def _parse_fecha_utc(fecha_str):
    if not fecha_str:
        return None
    try:
        s = str(fecha_str).strip()
        if len(s) == 10:
            return dt.datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc)
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


def _leer_calibracion(db, dias: int, deporte: Optional[str] = None,
                      liga: Optional[str] = None) -> List[Dict[str, Any]]:
    if db is None:
        return []
    try:
        dias_seguros = max(1, min(365, int(dias or 30)))
        hace = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=dias_seguros)
        hace_str = hace.strftime("%Y-%m-%d")
        try:
            query = (
                db.collection("calibracion")
                .where(filter=FieldFilter("fecha", ">=", hace_str))
                .order_by("fecha", direction="DESCENDING")
                .limit(MAX_DOCS_SCAN)
            )
            docs = query.stream()
        except Exception:
            docs = db.collection("calibracion").limit(MAX_DOCS_SCAN).stream()
        salida = []
        for d in docs:
            c = d.to_dict() or {}
            if deporte and c.get("deporte") != deporte:
                continue
            if liga and c.get("liga") != liga:
                continue
            fecha = _parse_fecha_utc(c.get("fecha") or c.get("creado_en") or "")
            if fecha and fecha < hace:
                continue
            salida.append(c)
        return salida
    except Exception as ex:
        log.warning(f"⚠️ Error leyendo calibración: {ex}")
        return []


def _bin_idx(prob: float) -> int:
    idx = int((prob - 50) / 3.5)
    return max(0, min(9, idx))


def _bin_label(idx: int) -> str:
    low = 50 + idx * 3.5
    high = 50 + (idx + 1) * 3.5
    return f"{low:.1f}-{high:.1f}%"


def calcular_ece(registros: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not registros:
        return {"ece": None, "bins": [], "n_total": 0, "confiable": False}

    bins = defaultdict(lambda: {"n": 0, "aciertos": 0, "prob_sum": 0.0})
    total = 0
    descartados = 0
    for c in registros:
        p = _float_seguro(c.get("prob_predicha"))
        if p is None or p < 50 or p > 84:
            descartados += 1
            continue
        idx = _bin_idx(p)
        b = bins[idx]
        b["n"] += 1
        b["prob_sum"] += p
        if c.get("acerto"):
            b["aciertos"] += 1
        total += 1

    resultado = []
    ece_num = 0.0
    for idx in sorted(bins.keys()):
        b = bins[idx]
        if b["n"] <= 0:
            continue
        prob_media = b["prob_sum"] / b["n"]
        tasa_real = 100.0 * b["aciertos"] / b["n"]
        desviacion = tasa_real - prob_media
        ece_num += b["n"] * abs(desviacion)
        resultado.append({
            "bin": _bin_label(idx),
            "n": b["n"],
            "prob_media": round(prob_media, 1),
            "tasa_real": round(tasa_real, 1),
            "desviacion": round(desviacion, 1),
        })

    ece = round(ece_num / total, 2) if total else None
    return {
        "ece": ece,
        "bins": resultado,
        "n_total": total,
        "descartados": descartados,
        "confiable": total >= MIN_TOTAL_PARA_MOSTRAR,
    }


def calcular_calibracion_por_liga(db, dias: int = 30) -> Dict[str, Any]:
    registros = _leer_calibracion(db, dias)
    if not registros:
        return {"ligas": {}, "global": {"ece": None, "bins": [], "n_total": 0, "confiable": False}}

    por_liga = defaultdict(list)
    for c in registros:
        liga = c.get("liga") or "Otros"
        por_liga[liga].append(c)

    resultado_ligas = {liga: calcular_ece(regs) for liga, regs in por_liga.items()}
    return {"ligas": resultado_ligas, "global": calcular_ece(registros)}


def ajustar_prob_por_calibracion(prob_raw: int, calibracion: Dict[str, Any]) -> int:
    try:
        prob_val = int(round(float(prob_raw)))
    except Exception:
        return 50
    if not calibracion or not calibracion.get("bins") or not calibracion.get("confiable", False):
        return prob_val

    for b in calibracion["bins"]:
        try:
            partes = re.split(r"\s*-\s*", str(b.get("bin", "")).replace("%", ""))
            if len(partes) != 2:
                continue
            low, high = float(partes[0]), float(partes[1])
            if low <= prob_val < high:
                if int(b.get("n", 0)) < MIN_MUESTRAS_POR_BIN:
                    return prob_val
                ajuste = float(b.get("desviacion", 0.0)) * 0.5
                return max(50, min(84, int(round(prob_val + ajuste))))
        except Exception:
            continue
    return prob_val


def obtener_calibracion_para_liga(db, liga: str, dias: int = 30) -> Dict[str, Any]:
    if db is None or not liga:
        return {"ece": None, "bins": [], "n_total": 0, "confiable": False}
    return calcular_ece(_leer_calibracion(db, dias, liga=liga))


def resumen_calibracion_publico(db, dias: int = 30) -> Dict[str, Any]:
    cal = calcular_calibracion_por_liga(db, dias)
    global_cal = cal.get("global", {})
    if not global_cal.get("confiable"):
        return {
            "mostrar": False,
            "n_total": global_cal.get("n_total", 0),
            "mensaje": f"Calibración pendiente (necesita {MIN_TOTAL_PARA_MOSTRAR} pronósticos, hay {global_cal.get('n_total', 0)})",
        }
    return {
        "mostrar": True,
        "ece": global_cal.get("ece"),
        "n_total": global_cal.get("n_total"),
        "bins": global_cal.get("bins", []),
        "por_liga": {
            liga: {"ece": v.get("ece"), "n": v.get("n_total")}
            for liga, v in cal.get("ligas", {}).items() if v.get("confiable")
        },
    }
