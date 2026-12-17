# -- coding: utf-8 --
"""
KromoScore - Calibración de probabilidades (ECE + bins + ajuste)
- Guarda cada pronóstico finalizado en Firestore colección calibracion
- Calcula ECE (Expected Calibration Error) por liga
- Ajusta probabilidades futuras según desviación histórica del bin
- Requiere 200+ pronósticos para ser confiable
- Por liga (no por deporte, no global): Champions ≠ Premier ≠ La Liga
"""
import os
import datetime as dt
from typing import Dict, Any, List, Optional
from collections import defaultdict

MIN_MUESTRAS_POR_BIN = 15
MIN_TOTAL_PARA_MOSTRAR = 200  # no mostrar ECE hasta tener 200+ pronósticos


def guardar_calibracion(db, match: Dict[str, Any], vip: Dict[str, Any], acerto: bool):
    """
    Guarda un pronóstico finalizado con su resultado en la colección calibracion.
    Se llama desde main.py cuando un partido finaliza.
    """
    if db is None:
        return
    try:
        db.collection("calibracion").add({
            "match_id": match.get("id") or match.get("game_id"),
            "deporte": match.get("deporte") or match.get("sport"),
            "liga": match.get("liga") or match.get("league"),
            "prob_predicha": vip.get("prob_pick") or vip.get("prob_max"),
            "tipo_mercado": vip.get("tipo_mercado"),
            "linea_mercado": vip.get("linea_mercado"),
            "pick": vip.get("pick_recomendado"),
            "edge_pct": vip.get("edge_pct"),
            "acerto": bool(acerto),
            "fecha": match.get("fecha_utc") or match.get("fecha"),
            "creado_en": dt.datetime.now(dt.timezone.utc).isoformat(),
        })
    except Exception:
        pass


def _leer_calibracion(db, dias: int, deporte: Optional[str] = None,
                       liga: Optional[str] = None) -> List[Dict[str, Any]]:
    """Lee registros de calibración recientes (últimos N días), opcionalmente filtrados."""
    if db is None:
        return []
    try:
        hace = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=dias)
        docs = db.collection("calibracion").stream()
        salida = []
        for d in docs:
            c = d.to_dict() or {}
            if deporte and c.get("deporte") != deporte:
                continue
            if liga and c.get("liga") != liga:
                continue
            fecha_str = c.get("fecha") or c.get("creado_en") or ""
            try:
                fecha = dt.datetime.fromisoformat(fecha_str.replace("Z", "+00:00"))
                if fecha < hace:
                    continue
            except Exception:
                continue
            salida.append(c)
        return salida
    except Exception:
        return []


def _bin_idx(prob: float) -> int:
    """50-53.5 → bin 0, 53.5-57 → bin 1, ..., 80-84 → bin 9."""
    idx = int((prob - 50) / 3.5)
    return max(0, min(9, idx))


def _bin_label(idx: int) -> str:
    low = 50 + idx * 3.5
    high = 50 + (idx + 1) * 3.5
    return f"{low:.1f}-{high:.1f}%"


def calcular_ece(registros: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Calcula ECE y tabla de calibración por bin.
    Retorna {ece, bins: [{bin, n, prob_media, tasa_real, desviacion}], n_total, confiable}.
    """
    if not registros:
        return {"ece": None, "bins": [], "n_total": 0, "confiable": False}

    bins = defaultdict(lambda: {"n": 0, "aciertos": 0, "prob_sum": 0.0})
    total = 0
    for c in registros:
        p = c.get("prob_predicha")
        if p is None:
            continue
        try:
            p = float(p)
        except Exception:
            continue
        if p < 50 or p > 84:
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
        "confiable": total >= MIN_TOTAL_PARA_MOSTRAR,
    }


def calcular_calibracion_por_liga(db, dias: int = 30) -> Dict[str, Any]:
    """
    Calcula calibración por liga (más granular que por deporte).
    Retorna {ligas: {liga: {ece, bins, n_total, confiable}}, global: {...}}.
    """
    registros = _leer_calibracion(db, dias)
    if not registros:
        return {"ligas": {}, "global": {"ece": None, "bins": [], "n_total": 0, "confiable": False}}

    por_liga = defaultdict(list)
    for c in registros:
        liga = c.get("liga") or "Otros"
        por_liga[liga].append(c)

    resultado_ligas = {}
    for liga, regs in por_liga.items():
        resultado_ligas[liga] = calcular_ece(regs)

    return {
        "ligas": resultado_ligas,
        "global": calcular_ece(registros),
    }


def ajustar_prob_por_calibracion(prob_raw: int, calibracion: Dict[str, Any]) -> int:
    """
    Ajusta una probabilidad según la desviación histórica del bin correspondiente.
    - Si históricamente el bin rinde X puntos menos que lo predicho, ajusta a la baja.
    - Aplica factor 0.5 (ajuste conservador) para no reaccionar demasiado.
    - Solo ajusta si el bin tiene >= MIN_MUESTRAS_POR_BIN.
    """
    if not calibracion or not calibracion.get("bins"):
        return prob_raw
    if not calibracion.get("confiable", False):
        return prob_raw

    idx = _bin_idx(float(prob_raw))
    for b in calibracion["bins"]:
        low, high = b["bin"].replace("%", "").split("-")
        try:
            if float(low) <= prob_raw < float(high):
                if b["n"] < MIN_MUESTRAS_POR_BIN:
                    return prob_raw
                desviacion = b["desviacion"]
                ajuste = desviacion * 0.5
                nueva = int(round(prob_raw + ajuste))
                return max(50, min(84, nueva))
        except Exception:
            continue
    return prob_raw


def obtener_calibracion_para_liga(db, liga: str, dias: int = 30) -> Dict[str, Any]:
    """Atajo: obtiene la calibración de una liga específica."""
    if db is None:
        return {"ece": None, "bins": [], "n_total": 0, "confiable": False}
    registros = _leer_calibracion(db, dias, liga=liga)
    return calcular_ece(registros)


def resumen_calibracion_publico(db, dias: int = 30) -> Dict[str, Any]:
    """
    Resumen compacto para mostrar en el frontend (hero).
    Solo retorna ECE si hay suficientes datos (confiable=True).
    """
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
        "por_liga": {liga: {"ece": v.get("ece"), "n": v.get("n_total")}
                     for liga, v in cal.get("ligas", {}).items() if v.get("confiable")},
    }
