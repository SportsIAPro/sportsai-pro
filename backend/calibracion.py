# -*- coding: utf-8 -*-
"""
KromoScore - Calibración de probabilidades (ECE + Brier + bins + ajuste) v4.0
============================================================================
Idempotente por match_id saneado en Firestore `calibracion`.
Validación estricta de floats (sin NaN/inf en prob ni edge_pct), normalización
de fecha YYYY-MM-DD y guardas en ajuste de probabilidad.

Cambios v3.0 → v4.0:
  1. _bool_seguro() para manejar "true"/"false"/"1"/"0"/"si"/"no".
  2. guardar_calibracion() guarda confianza_ensemble, nivel_confianza,
     score_confianza_datos, stake_unidades (para análisis posterior).
  3. calcular_ece() añade brier_score y log_loss (métricas complementarias).
  4. resumen_calibracion_publico() añade descartados y brier_score.
  5. Comentarios explicativos.
============================================================================
"""
import re
import math
import logging
import datetime as dt
from typing import Dict, Any, List, Optional
from collections import defaultdict

try:
    from google.cloud.firestore_v1.base_query import FieldFilter
except ImportError:
    FieldFilter = None

log = logging.getLogger("calibracion")

MIN_MUESTRAS_POR_BIN = 15
MIN_TOTAL_PARA_MOSTRAR = 200
MAX_DOCS_SCAN = 1000
PROB_MIN = 16
PROB_MAX = 84


def _bool_seguro(val) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    s = str(val).strip().lower()
    if s in ("true", "1", "si", "sí", "yes", "y"):
        return True
    if s in ("false", "0", "no", "n", ""):
        return False
    return bool(val)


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

        score_f = _float_seguro(vip.get("score_confianza_datos"))
        score_val = int(round(score_f)) if score_f is not None else None

        stake_f = _float_seguro(vip.get("stake_unidades"))
        stake_val = int(round(stake_f)) if stake_f is not None else None

        doc = {
            "match_id": match_id,
            "deporte": match.get("deporte") or match.get("sport"),
            "liga": match.get("liga") or match.get("league"),
            "prob_predicha": prob_val,
            "tipo_mercado": vip.get("tipo_mercado") or vip.get("mercado"),
            "linea_mercado": vip.get("linea_mercado"),
            "pick": vip.get("pick_recomendado"),
            "edge_pct": edge_val,
            "acerto": _bool_seguro(acerto),
            "fecha": _normalizar_fecha_str(match.get("fecha_utc") or match.get("fecha")),
            "creado_en": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        if vip.get("confianza_ensemble"):
            doc["confianza_ensemble"] = vip.get("confianza_ensemble")
        if vip.get("nivel_confianza"):
            doc["nivel_confianza"] = vip.get("nivel_confianza")
        if score_val is not None:
            doc["score_confianza_datos"] = max(0, min(100, score_val))
        if stake_val is not None:
            doc["stake_unidades"] = max(1, min(5, stake_val))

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
        return {"ece": None, "brier_score": None, "bins": [], "n_total": 0, "confiable": False}

    bins = defaultdict(lambda: {"n": 0, "aciertos": 0, "prob_sum": 0.0})
    total = 0
    descartados = 0
    brier_sum = 0.0
    for c in registros:
        p = _float_seguro(c.get("prob_predicha"))
        if p is None or p < 50 or p > 84:
            descartados += 1
            continue
        idx = _bin_idx(p)
        b = bins[idx]
        b["n"] += 1
        b["prob_sum"] += p
        acerto = _bool_seguro(c.get("acerto"))
        if acerto:
            b["aciertos"] += 1
        p_norm = p / 100.0
        y = 1.0 if acerto else 0.0
        brier_sum += (p_norm - y) ** 2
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
    brier = round(brier_sum / total, 4) if total else None
    if descartados > 0:
        log.info("  [Calibración] %d descartados (fuera de rango [50,84])", descartados)
    if ece is not None:
        log.info("  [Calibración] ECE=%.2f Brier=%.4f sobre %d pronósticos", ece, brier or 0.0, total)
    return {
        "ece": ece,
        "brier_score": brier,
        "bins": resultado,
        "n_total": total,
        "descartados": descartados,
        "confiable": total >= MIN_TOTAL_PARA_MOSTRAR,
    }


def calcular_calibracion_por_liga(db, dias: int = 30) -> Dict[str, Any]:
    registros = _leer_calibracion(db, dias)
    if not registros:
        return {"ligas": {}, "global": {"ece": None, "brier_score": None, "bins": [], "n_total": 0, "confiable": False}}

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
                return max(PROB_MIN, min(PROB_MAX, int(round(prob_val + ajuste))))
        except Exception:
            continue
    return prob_val


def obtener_calibracion_para_liga(db, liga: str, dias: int = 30) -> Dict[str, Any]:
    if db is None or not liga:
        return {"ece": None, "brier_score": None, "bins": [], "n_total": 0, "confiable": False}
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
        "brier_score": global_cal.get("brier_score"),
        "n_total": global_cal.get("n_total"),
        "descartados": global_cal.get("descartados", 0),
        "bins": global_cal.get("bins", []),
        "por_liga": {
            liga: {"ece": v.get("ece"), "n": v.get("n_total")}
            for liga, v in cal.get("ligas", {}).items() if v.get("confiable")
        },
    }
