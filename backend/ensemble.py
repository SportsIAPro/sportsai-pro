# -*- coding: utf-8 -*-
"""
KromoScore - Ensemble selectivo Gemini + Groq · v2.2
- Modelo 1: Gemini (Google AI Studio) — gemini-3.5-flash-lite
- Modelo 2: Groq (Llama/GPT OSS) — openai/gpt-oss-120b
- CORREGIDO: Lee y promedia probabilidades anidadas dentro de seccion7_pronostico
  (100% compatible con prompts.py y main.py::validar_y_normalizar).
- Cap 50-84% en probabilidades (regla de oro #2).
- Si un modelo falla, usa el otro (fallback elegante).
- API keys leídas en runtime (no al importar).
"""
import os
import json
import time
import re
import logging
from typing import Dict, Any, Tuple

try:
    import requests  # type: ignore
except Exception:
    requests = None

log = logging.getLogger("ensemble")

CAP_PROB_MIN = 50
CAP_PROB_MAX = 84


def _gemini_key():
    return (os.environ.get("GEMINI_API_KEY") or "").strip()


def _gemini_model():
    return (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()


def _groq_key():
    return (os.environ.get("GROQ_API_KEY") or "").strip()


def _groq_model():
    return (os.environ.get("GROQ_MODEL") or "openai/gpt-oss-120b").strip()


def _pausa():
    return float(os.environ.get("ENSEMBLE_PAUSA", "4.2"))


def _timeout():
    return float(os.environ.get("ENSEMBLE_TIMEOUT", "60"))


def _num(x, default=0.0):
    try:
        return float(x)
    except Exception:
        return default


def _cap(v, lo=CAP_PROB_MIN, hi=CAP_PROB_MAX):
    x = _num(v, 0.0)
    return int(round(max(lo, min(hi, x))))


def _extraer_pronostico(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Extrae el bloque de pronóstico tanto si viene anidado en seccion7_pronostico como plano."""
    if not isinstance(doc, dict):
        return {}
    s7 = doc.get("seccion7_pronostico")
    if isinstance(s7, dict) and s7:
        return s7
    return doc


def _llamar_gemini(prompt: str, system_prompt: str) -> Dict[str, Any]:
    if not _gemini_key() or requests is None:
        return {}
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{_gemini_model()}:generateContent?key={_gemini_key()}"
    )
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "generationConfig": {
            "maxOutputTokens": 2048,
            "responseMimeType": "application/json",
        },
    }
    for intento in range(3):
        try:
            r = requests.post(url, json=body, timeout=_timeout())
            if r.status_code in (401, 403):
                log.error(f"  [Gemini {r.status_code}] API key inválida")
                return {}
            if r.status_code == 429:
                time.sleep(_pausa() * (intento + 1))
                continue
            if r.status_code == 400:
                try:
                    err_msg = r.json().get("error", {}).get("message", "")
                    log.warning(f"  [Gemini 400] {err_msg}")
                except Exception:
                    pass
                time.sleep(2.0)
                continue
            if r.status_code != 200:
                time.sleep(2.0)
                continue
            data = r.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return {}
            texto = (
                candidates[0].get("content", {}).get("parts", [{}])[0].get("text") or ""
            )
            return _parsear_json(texto)
        except Exception as e:
            log.warning(f"  [Gemini excepción] {e}")
            time.sleep(2.0)
    return {}


def _llamar_groq(prompt: str, system_prompt: str) -> Dict[str, Any]:
    if not _groq_key() or requests is None:
        return {}
    headers = {
        "Authorization": f"Bearer {_groq_key()}",
        "Content-Type": "application/json",
    }
    body = {
        "model": _groq_model(),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.3,
        "max_completion_tokens": 2048,
        "top_p": 1,
        "reasoning_effort": "medium",
        "response_format": {"type": "json_object"},
    }
    for intento in range(3):
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json=body,
                timeout=_timeout(),
            )
            if r.status_code == 401:
                log.error("  [Groq 401] API key inválida")
                return {}
            if r.status_code == 429:
                time.sleep(_pausa() * (intento + 1))
                continue
            if r.status_code != 200:
                time.sleep(2.0)
                continue
            data = r.json()
            choices = data.get("choices") or []
            if not choices:
                return {}
            texto = (choices[0].get("message", {}).get("content") or "")
            return _parsear_json(texto)
        except Exception as e:
            log.warning(f"  [Groq excepción] {e}")
            time.sleep(2.0)
    return {}


def _parsear_json(texto: str) -> Dict[str, Any]:
    if not texto:
        return {}
    t = texto.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s*```$", "", t)
    t = re.sub(r"^(?:json)?\s*", "", t, flags=re.IGNORECASE)
    i = t.find("{")
    j = t.rfind("}")
    if i == -1 or j == -1 or j <= i:
        return {}
    try:
        return json.loads(t[i : j + 1])
    except Exception:
        try:
            limpio = re.sub(r",\s*([}\]])", r"\1", t[i : j + 1])
            return json.loads(limpio)
        except Exception:
            try:
                limpio2 = t[i : j + 1].replace("'", '"')
                return json.loads(limpio2)
            except Exception:
                return {}


def _promediar_probs(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    """
    Promedia las respuestas de Gemini (a) y Groq (b) respetando el esquema anidado
    `seccion7_pronostico` requerido por main.py::validar_y_normalizar().
    """
    if not a and not b:
        return {}
    if not a:
        return dict(b)
    if not b:
        return dict(a)

    pa = _extraer_pronostico(a)
    pb = _extraer_pronostico(b)

    pl_a, pl_b = _num(pa.get("prob_local")), _num(pb.get("prob_local"))
    pe_a, pe_b = _num(pa.get("prob_empate")), _num(pb.get("prob_empate"))
    pv_a, pv_b = _num(pa.get("prob_visitante")), _num(pb.get("prob_visitante"))

    pp_a = _num(pa.get("prob_pick")) or max(pl_a, pe_a, pv_a)
    pp_b = _num(pb.get("prob_pick")) or max(pl_b, pe_b, pv_b)

    prob_local = (pl_a + pl_b) / 2.0
    prob_empate = (pe_a + pe_b) / 2.0
    prob_visitante = (pv_a + pv_b) / 2.0
    prob_pick = (pp_a + pp_b) / 2.0

    # Base del modelo con mayor claridad/probabilidad
    base_doc, base_p = (a, pa) if pp_a >= pp_b else (b, pb)

    pick_a = str(pa.get("pick_recomendado") or "").strip()
    pick_b = str(pb.get("pick_recomendado") or "").strip()
    coinciden = bool(pick_a and pick_b and pick_a.lower() == pick_b.lower())

    if coinciden:
        pick_final = pick_a
        mercado_final = pa.get("mercado") or pa.get("tipo_mercado") or pb.get("mercado") or "Ganador"
        linea_final = pa.get("linea_mercado") or pb.get("linea_mercado") or ""
    else:
        pick_final = str(base_p.get("pick_recomendado") or pick_a or pick_b or "Ganador").strip()
        mercado_final = base_p.get("mercado") or base_p.get("tipo_mercado") or "Ganador"
        linea_final = base_p.get("linea_mercado") or ""

    # Construir seccion7_pronostico promediada
    s7_final = dict(base_p)
    s7_final.update({
        "prob_local": _cap(prob_local, 0, CAP_PROB_MAX),
        "prob_empate": _cap(prob_empate, 0, CAP_PROB_MAX) if prob_empate > 0 else 0,
        "prob_visitante": _cap(prob_visitante, 0, CAP_PROB_MAX),
        "prob_pick": _cap(prob_pick, CAP_PROB_MIN, CAP_PROB_MAX),
        "pick_recomendado": pick_final,
        "mercado": mercado_final,
        "linea_mercado": linea_final,
    })

    # Reconstruir documento completo preservando secciones analíticas
    resultado = dict(base_doc)
    resultado["seccion7_pronostico"] = s7_final
    resultado["prob_local"] = s7_final["prob_local"]
    resultado["prob_empate"] = s7_final["prob_empate"]
    resultado["prob_visitante"] = s7_final["prob_visitante"]
    resultado["prob_pick"] = s7_final["prob_pick"]
    resultado["pick_recomendado"] = pick_final
    resultado["mercado"] = mercado_final
    resultado["linea_mercado"] = linea_final

    resultado["_ensemble"] = {
        "modelos": {
            "gemini": {
                "pick": pick_a,
                "prob_pick": round(pp_a, 1),
                "prob_local": round(pl_a, 1),
                "prob_visitante": round(pv_a, 1),
                "mercado": pa.get("mercado") or pa.get("tipo_mercado") or "",
            },
            "groq": {
                "pick": pick_b,
                "prob_pick": round(pp_b, 1),
                "prob_local": round(pl_b, 1),
                "prob_visitante": round(pv_b, 1),
                "mercado": pb.get("mercado") or pb.get("tipo_mercado") or "",
            },
        },
        "coinciden_pick": coinciden,
        "diferencia_prob": round(abs(pp_a - pp_b), 1),
    }
    return resultado


def _calcular_confianza(ensemble_data: Dict[str, Any]) -> str:
    meta = ensemble_data.get("_ensemble", {})
    coinciden = meta.get("coinciden_pick", False)
    diff = meta.get("diferencia_prob", 0)
    if coinciden and diff < 5:
        return "alta"
    if coinciden and diff < 15:
        return "media"
    if not coinciden and diff < 10:
        return "media"
    return "baja"


def analizar_ensemble(
    prompt: str,
    system_prompt: str,
    solo_gemini: bool = False,
) -> Tuple[Dict[str, Any], str]:
    if not prompt or not system_prompt:
        return {}, "sin_datos"
    if not _gemini_key() and not _groq_key():
        return {}, "sin_datos"
    resp_gemini = _llamar_gemini(prompt, system_prompt)
    if solo_gemini:
        if not resp_gemini:
            return {}, "sin_datos"
        resp_gemini["_confianza"] = "media"
        return resp_gemini, "media"
    resp_groq = _llamar_groq(prompt, system_prompt)
    if not resp_gemini and not resp_groq:
        return {}, "sin_datos"
    ensemble = _promediar_probs(resp_gemini, resp_groq)
    confianza = _calcular_confianza(ensemble)
    ensemble["_confianza"] = confianza
    return ensemble, confianza
