# -*- coding: utf-8 -*-
"""
KromoScore · backend/main.py · v9.1 (Sincronizado con prompts.py v7.3)
============================================================================
Cambios v9.0 → v9.1 (sin quitar nada, solo añadir sincronización y mejoras):
  1. _validar_datos_para_ia(): chequea fecha, sport, estado (además de nombres).
  2. analizar_partido(): infiere es_vip_hint del prob_max antes de normalizar.
  3. _indice_certeza(): penaliza score_confianza_datos < 50 y nivel_confianza BAJA.
  4. construir_top5_picks(): excluye nivel_confianza BAJA y score < 50.
  5. construir_parlay(): excluye nivel_confianza BAJA y score < 50.
  6. registrar_lecciones_fallos(): guarda tipo_mercado enum en las reglas.
  7. procesar_y_guardar(): loguea desajuste_pick detectado.
  8. lesiones_liga(): cache negativo por 30 min si ESPN falla.
  9. calcular_tendencia_7d(): pondera por n (shrunk hacia 50 si n < 3).
 10. main(): maneja KeyboardInterrupt y SIGTERM.

Cambios v8.0 → v9.0 (heredados):
  · validar_y_normalizar() usa prompts.normalizar_pronostico_json() y validar_respuesta()
  · Propaga tipo_mercado, edge_pct, justificacion_vip, cuota_mercado_estimada,
    prob_implicita, confianza_ensemble, score_confianza_datos, auditoria_coherencia.
  · evaluar_acierto() lee tipo_mercado enum.
  · calcular_ev_y_kelly() acepta cuota_estimada de prompts.
  · analisis_publico_de() ampliado (seccion4, seccion5, cadena_razonamiento).
  · _sincronizar_historial_vip_doc() guarda campos extendidos.
  · archivar_finalizados() copia campos extendidos a historial.
  · _fallback_groq() pasa por normalización + validación.
  · MERCADOS_VALIDOS ampliado con PLAYER_PROP y DOBLE_OPORTUNIDAD.
============================================================================
"""
import os
import re
import sys
import json
import time
import math
import signal
import logging
import argparse
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google import genai
from google.genai import types

BASE_DIR = os.path.dirname(os.path.realpath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
PARENT_DIR = str(Path(__file__).resolve().parent.parent)
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)

try:
    import prompts
    import fuentes
    import ensemble as E
    import calibracion as C
    import stats_nba as SN
    import stats_savant as SS
    import stats_fbref as SF
except ImportError:
    from backend import prompts
    from backend import fuentes
    from backend import ensemble as E
    from backend import calibracion as C
    from backend import stats_nba as SN
    from backend import stats_savant as SS
    from backend import stats_fbref as SF

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("main")

SCHEMA_VERSION = 9
MODELO_IA = (os.environ.get("MODELO_IA") or "gemini-3.5-flash-lite").strip()
VZLA = timezone(timedelta(hours=-4))
MAX_PARTIDOS_IA = max(0, int(os.environ.get("MAX_PARTIDOS_IA", "28")))
SOLO_HOY_IA = (os.environ.get("SOLO_HOY_IA", "1").strip() == "1")
MAX_REINTENTOS = max(1, int(os.environ.get("MAX_REINTENTOS", "2")))
PAUSA_ENTRE_IA = max(0.0, float(os.environ.get("PAUSA_ENTRE_IA", "6.5")))
MAX_GRATIS_POR_DIA = max(0, int(os.environ.get("MAX_GRATIS_POR_DIA", "2")))
MAX_TOP5_PICKS = 5
UMBRAL_GRATIS = float(os.environ.get("UMBRAL_GRATIS", "70"))
UMBRAL_VIP = float(os.environ.get("UMBRAL_VIP", "68"))
UMBRAL_PARLAY = float(os.environ.get("UMBRAL_PARLAY", "68"))
CAP_PROB_MAX = 84

ODDS_API_KEY = (os.environ.get("ODDS_API_KEY") or "").strip()
APISPORTS_KEY = (os.environ.get("APISPORTS_KEY") or "").strip()
GROQ_API_KEY = (os.environ.get("GROQ_API_KEY") or "").strip()
MAX_ENRIQUECIMIENTO_TOP = max(0, int(os.environ.get("MAX_ENRIQUECIMIENTO_TOP", "10")))

REPARTO_FIJO = {
    "LVBP · Venezuela": 2,
    "MLB": 3,
    "Champions League": 5,
    "Premier League": 5,
    "La Liga": 5,
    "NBA": 3,
    "NHL": 3,
}

PRIORIDAD_LIGAS = {
    "MLB": 1,
    "LVBP · Venezuela": 2,
    "LVBP": 2,
    "NBA": 3,
    "Champions League": 4,
    "Premier League": 5,
    "La Liga": 6,
    "NHL": 7,
}

ESPN_LIGAS = {
    "MLB": "baseball/mlb",
    "NHL": "hockey/nhl",
    "NBA": "basketball/nba",
    "Champions League": "soccer/uefa.champions",
    "Premier League": "soccer/eng.1",
    "La Liga": "soccer/esp.1",
}

ESPN_SOLO_MARCADOR = {
    "Bundesliga": "soccer/ger.1",
    "Ligue 1": "soccer/fra.1",
    "Liga MX": "soccer/mex.1",
    "MLS": "soccer/usa.1",
    "Brasileirão": "soccer/bra.1",
    "Liga Argentina": "soccer/arg.1",
    "Copa Libertadores": "soccer/conmebol.libertadores",
    "Eredivisie": "soccer/ned.1",
    "Primeira Liga": "soccer/por.1",
    "Championship": "soccer/eng.2",
    "Liga Venezuela": "soccer/ven.1",
}

ODDS_SPORTS_MAP = {"MLB": "baseball_mlb"}

MERCADOS_VALIDOS = {
    "GANAR", "OVER", "UNDER", "RL", "SPREAD", "BTTS", "HANDICAP",
    "Ganador", "Totales", "Handicap", "Ambos Anotan", "Player Prop",
    "Doble Oportunidad", "PLAYER_PROP", "DOBLE_OPORTUNIDAD",
}

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports/"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

raw_creds = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
if not raw_creds:
    raise RuntimeError("Falta FIREBASE_CREDENTIALS_JSON en variables de entorno")

info = json.loads(raw_creds)
if not isinstance(info, dict):
    raise RuntimeError("FIREBASE_CREDENTIALS_JSON debe ser un objeto JSON")
if isinstance(info.get("private_key"), str):
    info["private_key"] = info["private_key"].replace("\\n", "\n")
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(info))
db = firestore.client()
log.info("✅ Conectado a Firebase")

api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
client = genai.Client(api_key=api_key) if api_key else None
if client:
    log.info(f"✅ Conectado a Gemini IA (modelo={MODELO_IA}, max_ia={MAX_PARTIDOS_IA}, solo_hoy={SOLO_HOY_IA})")
else:
    log.warning("⚠️ GEMINI_API_KEY no configurada (solo --modo vivo o fallback Groq)")

LESIONES_CACHE = {}
SCHEDULE_CACHE = {}
ODDS_CACHE = {}
APISPORTS_CACHE = {}
PREV = {}
VIP_CACHE = {}
LECC = {}
CUOTA_AGOTADA = False
CONTADOR_IA_USADAS = 0


class CuotaGeminiAgotada(Exception):
    pass


def _censurar_secretos(texto):
    msg = str(texto or "")
    for secreto in (ODDS_API_KEY, APISPORTS_KEY, GROQ_API_KEY, api_key):
        if secreto:
            msg = msg.replace(secreto, "***")
    return msg


def _es_error_429(err):
    txt = str(err).upper()
    return "429" in txt or "RESOURCE_EXHAUSTED" in txt or "QUOTA" in txt


def _safe_float(val, default=0.0):
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return default


def _es_futbol(deporte, liga=""):
    txt = f"{deporte or ''} {liga or ''}".upper()
    return any(k in txt for k in ("FÚTBOL", "FUTBOL", "SOCCER", "CHAMPIONS", "LIBERTADORES", "PREMIER", "LIGA"))


def _etiqueta_confianza(prob_max):
    pm = _safe_float(prob_max, 0.0)
    if pm >= 70:
        return "ALTA"
    if pm >= 60:
        return "MEDIA"
    return "BAJA"


def semaforo(pm):
    pm = _safe_float(pm, 0.0)
    return "VERDE" if pm >= 70 else ("AMBAR" if pm >= 60 else "GRIS")


def _http_get_seguro(url, params=None, headers=None, timeout=15, reintentos=2):
    for intento in range(1, reintentos + 1):
        try:
            r = SESSION.get(url, params=params, headers=headers, timeout=timeout)
            return r
        except requests.RequestException as ex:
            if intento == reintentos:
                raise
            time.sleep(0.8 * intento)
            log.debug(f"Reintentando HTTP ({intento}/{reintentos}) {url}: {_censurar_secretos(ex)}")
    return None


def _cuota_americana_a_decimal(cuota):
    if cuota is None or cuota == "":
        return None
    try:
        s = str(cuota).strip().upper().replace("EV", "+100").replace("EVEN", "+100")
        v = float(s)
        if math.isnan(v) or math.isinf(v) or v == 0:
            return None
        if 1.01 <= v <= 15.0 and not s.startswith(("+", "-")):
            return round(v, 3)
        if v >= 100:
            return round(1.0 + v / 100.0, 3)
        if v <= -100:
            return round(1.0 + 100.0 / abs(v), 3)
    except Exception:
        return None
    return None


def calcular_ev_y_kelly(prob_pct, cuota_raw, cuota_estimada=None):
    """
    v9.0: si cuota_estimada viene de prompts.py (round((100/prob)*0.92)),
    usarla como fallback si cuota_raw viene vacío. Así edge_pct nunca queda
    None cuando el LLM calculó una cuota estimada.
    """
    dec = _cuota_americana_a_decimal(cuota_raw)
    if not dec and cuota_estimada:
        dec = _safe_float(cuota_estimada, None)
    if not dec or dec <= 1.0 or prob_pct <= 0:
        return None, 1, None
    p = max(0.01, min(0.84, _safe_float(prob_pct, 0.0) / 100.0))
    ev = (p * dec) - 1.0
    edge_pct = round(ev * 100.0, 2)
    b = dec - 1.0
    q = 1.0 - p
    kelly_full = (b * p - q) / b if b > 0 else 0.0
    kelly_frac = max(0.0, kelly_full * 0.25)
    if edge_pct <= 0:
        stake = 1
    elif kelly_frac >= 0.08:
        stake = 5
    elif kelly_frac >= 0.055:
        stake = 4
    elif kelly_frac >= 0.035:
        stake = 3
    elif kelly_frac >= 0.015:
        stake = 2
    else:
        stake = 1
    return edge_pct, stake, dec


def mapear_estado(status_obj):
    state = (status_obj or {}).get("type", {}).get("state", "pre")
    reloj = (status_obj or {}).get("displayClock", "")
    detalle = (status_obj or {}).get("type", {}).get("shortDetail", "")
    if state == "in":
        return "EN VIVO", (reloj or detalle or "EN VIVO")
    if state == "post":
        return "FINALIZADO", "FIN"
    return "PROGRAMADO", ""


def evaluar_acierto(
    prob_l, prob_v, prob_e, goles_l, goles_v, estado,
    pick_txt="", mercado="", linea="", tipo_mercado=""
):
    """
    v9.0: lee tanto `mercado` legible como `tipo_mercado` enum.
    Si tipo_mercado viene, tiene prioridad sobre el análisis de texto de
    `mercado`/`pick_txt`.
    """
    if estado != "FINALIZADO":
        return "", "GANADOR"
    try:
        gl, gv = int(goles_l), int(goles_v)
    except (ValueError, TypeError):
        return "", "GANADOR"

    m_up = (mercado or "").upper()
    tm_up = (tipo_mercado or "").upper()
    p_low = (pick_txt or "").lower()
    total_real = gl + gv

    # Prioridad 1: tipo_mercado enum (más fiable)
    if tm_up in ("OVER", "UNDER"):
        num_m = re.search(r"(\d+(?:\.\d+)?)", str(linea) or p_low)
        if num_m:
            ln = float(num_m.group(1))
            if tm_up == "OVER":
                return ("ACIERTO" if total_real > ln else "FALLO"), "TOTALES"
            return ("ACIERTO" if total_real < ln else "FALLO"), "TOTALES"

    if tm_up == "BTTS":
        ambos = gl > 0 and gv > 0
        return ("ACIERTO" if ambos else "FALLO"), "AMBOS_ANOTAN"

    if tm_up in ("RL", "SPREAD", "HANDICAP"):
        num_m = re.search(r"([+-]?\d+(?:\.\d+)?)", str(linea) or p_low)
        if num_m:
            ln = float(num_m.group(1))
            es_local = (
                ("local" in p_low) or ("home" in p_low)
                or ("local" in str(linea).lower()) or ("home" in str(linea).lower())
            )
            if es_local:
                return ("ACIERTO" if (gl + ln) > gv else "FALLO"), "HANDICAP"
            return ("ACIERTO" if (gv + ln) > gl else "FALLO"), "HANDICAP"

    # Prioridad 2: fallback a texto (compatibilidad con v8.0)
    if "OVER" in m_up or "UNDER" in m_up or any(k in p_low for k in ("más de", "mas de", "menos de", "over ", "under ")):
        num_m = re.search(r"(\d+(?:\.\d+)?)", p_low or str(linea))
        if num_m:
            ln = float(num_m.group(1))
            if "OVER" in m_up or any(k in p_low for k in ("más de", "mas de", "over")):
                return ("ACIERTO" if total_real > ln else "FALLO"), "TOTALES"
            if "UNDER" in m_up or any(k in p_low for k in ("menos de", "under")):
                return ("ACIERTO" if total_real < ln else "FALLO"), "TOTALES"

    if "BTTS" in m_up or "AMBOS" in m_up or "ambos anotan" in p_low or "btts" in p_low:
        ambos = gl > 0 and gv > 0
        if " no" in p_low or "no " in p_low[:5]:
            return ("ACIERTO" if not ambos else "FALLO"), "AMBOS_ANOTAN"
        return ("ACIERTO" if ambos else "FALLO"), "AMBOS_ANOTAN"

    if any(k in m_up for k in ("RL", "SPREAD", "HANDICAP")) or any(k in p_low for k in ("rl ", "spread", "handicap", "hándicap", "-1.5", "+1.5", "-4.5", "+4.5")):
        num_m = re.search(r"([+-]?\d+(?:\.\d+)?)", p_low or str(linea))
        if num_m:
            ln = float(num_m.group(1))
            es_local = ("local" in p_low) or ("home" in p_low)
            if es_local:
                return ("ACIERTO" if (gl + ln) > gv else "FALLO"), "HANDICAP"
            return ("ACIERTO" if (gv + ln) > gl else "FALLO"), "HANDICAP"

    pm = max(prob_l, prob_v, prob_e)
    if pm <= 0:
        return "", "GANADOR"
    if prob_l == pm and gl > gv:
        return "ACIERTO", "GANADOR"
    if prob_v == pm and gv > gl:
        return "ACIERTO", "GANADOR"
    if prob_e == pm and gl == gv:
        return "ACIERTO", "GANADOR"
    return "FALLO", "GANADOR"


def _obtener_stats_avanzadas(liga, local, visitante, fecha=None):
    """v9.0: acepta `fecha` opcional y la pasa a stats_nba si la firma lo permite."""
    try:
        if liga == "NBA":
            try:
                return SN.obtener_stats_partido(local, visitante, fecha=fecha)
            except TypeError:
                return SN.obtener_stats_partido(local, visitante)
        if liga == "MLB":
            return SS.obtener_stats_partido_mlb(local, visitante)
        if liga in ("Champions League", "Premier League", "La Liga"):
            liga_key = {"Champions League": "champions", "Premier League": "premier", "La Liga": "laliga"}[liga]
            return SF.obtener_stats_partido(liga_key, local, visitante)
    except Exception as ex:
        log.warning(f"⚠️ Stats avanzadas no disponibles ({liga}): {_censurar_secretos(ex)}")
    return {}


def _schedule_finalizados_espn(ruta, team_id):
    clave = f"{ruta}:{team_id}"
    if clave in SCHEDULE_CACHE:
        return SCHEDULE_CACHE[clave]
    finalizados = []
    if team_id:
        try:
            resp = _http_get_seguro(f"{ESPN_BASE}{ruta}/teams/{team_id}/schedule", timeout=12)
            if resp and resp.ok:
                events = (resp.json() or {}).get("events", [])
                for ev in events:
                    st_type = (((ev.get("status") or {}).get("type") or {}).get("state") or "").lower()
                    if st_type != "post":
                        continue
                    comps = ((ev.get("competitions") or [{}])[0]).get("competitors", [])
                    me = next((c for c in comps if str((c.get("team") or {}).get("id", "")) == str(team_id)), None)
                    opp = next((c for c in comps if c is not me), None)
                    if not me or not opp:
                        continue
                    try:
                        s_me = float((me.get("score") or {}).get("value", me.get("score", 0)) or 0)
                        s_opp = float((opp.get("score") or {}).get("value", opp.get("score", 0)) or 0)
                    except Exception:
                        continue
                    res = "W" if s_me > s_opp else ("L" if s_opp > s_me else "D")
                    opp_team = opp.get("team") or {}
                    finalizados.append({
                        "fecha": (ev.get("date") or "")[:10],
                        "rival_id": str(opp_team.get("id", "")),
                        "rival": opp_team.get("displayName", ""),
                        "localia": "LOCAL" if me.get("homeAway") == "home" else "VISITA",
                        "res": res,
                        "a_favor": int(s_me) if s_me.is_integer() else s_me,
                        "en_contra": int(s_opp) if s_opp.is_integer() else s_opp,
                    })
        except Exception:
            pass
    SCHEDULE_CACHE[clave] = finalizados
    return finalizados


def _ultimos_5_y_h2h_espn(ruta, team_id, rival_id="", rival_nombre=""):
    finalizados = _schedule_finalizados_espn(ruta, team_id)
    ultimos_5 = [
        {
            "fecha": j["fecha"],
            "rival": j["rival"],
            "localia": j["localia"],
            "res": j["res"],
            "a_favor": j["a_favor"],
            "en_contra": j["en_contra"],
        }
        for j in finalizados[-5:]
    ]
    h2h = []
    if rival_id or rival_nombre:
        r_low = (rival_nombre or "").lower()
        for j in finalizados:
            coincide_id = rival_id and j["rival_id"] == str(rival_id)
            coincide_nom = r_low and r_low == (j["rival"] or "").lower()
            if coincide_id or coincide_nom:
                h2h.append({
                    "fecha": j["fecha"],
                    "localia_equipo": j["localia"],
                    "resultado": j["res"],
                    "marcador_equipo_vs_rival": f"{j['a_favor']}-{j['en_contra']}",
                })
    dias_descanso = None
    if finalizados:
        try:
            ultima = finalizados[-1]["fecha"]
            hoy = datetime.now(VZLA).strftime("%Y-%m-%d")
            d1 = datetime.strptime(ultima, "%Y-%m-%d")
            d2 = datetime.strptime(hoy, "%Y-%m-%d")
            dias_descanso = max(0, (d2 - d1).days)
        except Exception:
            pass
    return ultimos_5, h2h[-5:], dias_descanso


def _extraer_promedios_stats(c, ultimos_5):
    promedios = {"a_favor_prom": None, "en_contra_prom": None, "stats_destacadas": {}}
    stats_dict = {}
    for s in c.get("statistics", []) or []:
        abrev = s.get("abbreviation") or s.get("name") or ""
        val = s.get("displayValue")
        if abrev and val is not None:
            stats_dict[abrev] = val
    promedios["stats_destacadas"] = dict(list(stats_dict.items())[:12])

    for k_pf, k_pa in (("PTS", "OPP"), ("GF", "GA"), ("PF", "PA"), ("pointsFor", "pointsAgainst")):
        if k_pf in stats_dict:
            try:
                promedios["a_favor_prom"] = float(str(stats_dict[k_pf]).split()[0])
            except Exception:
                pass
        if k_pa in stats_dict:
            try:
                promedios["en_contra_prom"] = float(str(stats_dict[k_pa]).split()[0])
            except Exception:
                pass

    if (promedios["a_favor_prom"] is None or promedios["en_contra_prom"] is None) and ultimos_5:
        n = len(ultimos_5)
        if promedios["a_favor_prom"] is None:
            promedios["a_favor_prom"] = round(sum(x["a_favor"] for x in ultimos_5) / n, 2)
        if promedios["en_contra_prom"] is None:
            promedios["en_contra_prom"] = round(sum(x["en_contra"] for x in ultimos_5) / n, 2)
    return promedios


def resumen_competidor(c, ruta="", incluir_historial=False, rival_id="", rival_nombre=""):
    try:
        team_obj = c.get("team") or {}
        team_id = str(team_obj.get("id", ""))
        nombre = team_obj.get("displayName", "")
        records = {r.get("type"): r.get("summary", "") for r in c.get("records", []) if r.get("summary")}

        dias_descanso = None
        if incluir_historial and ruta and team_id:
            ultimos_5, h2h, dias_descanso = _ultimos_5_y_h2h_espn(ruta, team_id, rival_id=rival_id, rival_nombre=rival_nombre)
        else:
            ultimos_5, h2h = [], []

        promedios = _extraer_promedios_stats(c, ultimos_5)
        forma = "".join(x["res"] for x in ultimos_5) or (c.get("form") or "")
        lideres = [
            f'{cat.get("displayName", "")}: {l.get("athlete", {}).get("displayName", "")} {l.get("displayValue", "")}'
            for cat in c.get("leaders", [])[:4]
            for l in cat.get("leaders", [])[:1]
        ]
        probables = [
            f'{p.get("displayName", "")}: {p.get("athlete", {}).get("displayName", "")} ({p.get("status", {}).get("type", "pendiente")})'
            for p in c.get("probables", [])
        ]
        return {
            "nombre": nombre,
            "record_total": records.get("total", ""),
            "record_local": records.get("home", ""),
            "record_visitante": records.get("road", ""),
            "forma_reciente": forma,
            "ultimos_5_juegos": ultimos_5,
            "promedios_reales": promedios,
            "dias_descanso": dias_descanso,
            "lideres": lideres,
            "titulares_probables": probables,
        }, h2h
    except Exception:
        return {}, []


def resumen_mercado(comp):
    try:
        odds = (comp.get("odds") or [{}])[0]
        if not odds:
            return {}
        ml = odds.get("moneyline", {}) or {}
        return {
            "fuente": "ESPN",
            "proveedor": (odds.get("provider") or {}).get("name", ""),
            "moneyline_local": ((ml.get("home") or {}).get("close") or {}).get("odds", ""),
            "moneyline_visitante": ((ml.get("away") or {}).get("close") or {}).get("odds", ""),
            "spread": odds.get("spread", ""),
            "total_over_under": odds.get("overUnder", ""),
            "detalle": odds.get("details", ""),
        }
    except Exception:
        return {}


def lesiones_liga(ruta):
    """
    v9.1: cachea el resultado de lesiones por ruta (incluye cache negativo).
    Si ESPN falla, se cachea vacío por 30 minutos para no golpear repetidamente.
    """
    if ruta in LESIONES_CACHE:
        cached = LESIONES_CACHE[ruta]
        if isinstance(cached, tuple):
            ts, data = cached
            if (time.time() - ts) < 1800:  # 30 min
                return data
        else:
            return cached

    mapa = {}
    exito = False
    try:
        resp = _http_get_seguro(f"{ESPN_BASE}{ruta}/injuries", timeout=15)
        if resp and resp.ok:
            data = resp.json() or {}
            for team in data.get("injuries", []):
                items = []
                for inj in team.get("injuries", [])[:8]:
                    ath = inj.get("athlete", {}) or {}
                    det = inj.get("details", {}) or {}
                    fantasy = (det.get("fantasyStatus") or {}).get("abbreviation", "")
                    txt = f'{ath.get("displayName", "?")} ({(ath.get("position") or {}).get("abbreviation", "")}) — {fantasy or inj.get("status", "")}'
                    if det.get("detail"):
                        txt += f' — {det.get("type", "")} {det.get("detail", "")}'.strip()
                    if det.get("returnDate"):
                        txt += f' — regreso estimado {det["returnDate"]}'
                    items.append(txt)
                mapa[team.get("displayName", "")] = items
            exito = True
    except Exception as ex:
        log.warning(f"⚠️ Lesiones no disponibles {ruta}: {_censurar_secretos(ex)}")

    if exito:
        LESIONES_CACHE[ruta] = mapa
    else:
        LESIONES_CACHE[ruta] = (time.time(), mapa)
    return mapa


def _consultar_odds_api_liga(liga):
    if not ODDS_API_KEY:
        return []
    sport_key = ODDS_SPORTS_MAP.get(liga)
    if not sport_key:
        return []
    if sport_key in ODDS_CACHE:
        return ODDS_CACHE[sport_key]
    try:
        r = _http_get_seguro(
            f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds",
            params={"apiKey": ODDS_API_KEY, "regions": "us", "markets": "h2h", "oddsFormat": "american"},
            timeout=12,
        )
        if r and r.ok:
            data = r.json() or []
            ODDS_CACHE[sport_key] = data
            return data
    except Exception as ex:
        log.warning(f"⚠️ The Odds API no disponible para {liga}: {_censurar_secretos(ex)}")
    ODDS_CACHE[sport_key] = []
    return []


def _consultar_apisports_mlb_fecha(fecha_str):
    if not APISPORTS_KEY:
        return []
    if fecha_str in APISPORTS_CACHE:
        return APISPORTS_CACHE[fecha_str]
    try:
        r = _http_get_seguro(
            "https://v1.baseball.api-sports.io/games",
            headers={"x-apisports-key": APISPORTS_KEY},
            params={"date": fecha_str},
            timeout=12,
        )
        if r and r.ok:
            data = (r.json() or {}).get("response") or []
            APISPORTS_CACHE[fecha_str] = data
            return data
    except Exception as ex:
        log.warning(f"⚠️ API-Sports MLB no disponible ({fecha_str}): {_censurar_secretos(ex)}")
    APISPORTS_CACHE[fecha_str] = []
    return []


def _norm_eq(nombre):
    return re.sub(r"[^a-z0-9]", "", (nombre or "").lower())


def _escudo_lvbp_seguro(nombre, team_id=None, fallback_tsdb=""):
    fn = getattr(fuentes, "_escudo_lvbp", None)
    if callable(fn):
        try:
            url = fn(nombre, team_id=team_id, fallback_tsdb=fallback_tsdb)
            if url:
                return str(url).strip()
        except Exception:
            pass
    if fallback_tsdb:
        return str(fallback_tsdb).strip()
    if team_id:
        return f"https://www.mlbstatic.com/team-logos/team-cap-on-dark/{team_id}.svg"
    return ""


def obtener_lvbp_mlb(fecha):
    tsdb_lvbp = []
    try:
        tsdb_lvbp = fuentes.lvbp(fecha) or []
    except Exception as ex:
        log.warning(f"⚠️ fuentes.lvbp no disponible ({fecha}): {_censurar_secretos(ex)}")

    partidos = []
    try:
        url = "https://statsapi.mlb.com/api/v1/schedule"
        params = {
            "sportId": 17,
            "leagueId": 135,
            "date": fecha,
            "hydrate": "team,linescore,probablePitcher",
        }
        r = _http_get_seguro(url, params=params, timeout=15)
        if not r or not r.ok:
            status = r.status_code if r else "sin respuesta"
            log.warning(f"⚠️ MLB Stats API LVBP respondió {status}; usando respaldo fuentes.lvbp()")
            return tsdb_lvbp

        data = r.json() or {}
        for fecha_obj in data.get("dates", []):
            for game in fecha_obj.get("games", []):
                try:
                    home = game.get("teams", {}).get("home", {})
                    away = game.get("teams", {}).get("away", {})
                    team_h = home.get("team", {})
                    team_a = away.get("team", {})
                    nombre_h = team_h.get("name", "Local")
                    nombre_a = team_a.get("name", "Visitante")
                    game_id = f"LVBP_{game.get('gamePk', 'x')}"
                    estado_raw = (game.get("status") or {}).get("detailedState", "")
                    if "Final" in estado_raw or "Finalizado" in estado_raw:
                        estado = "FINALIZADO"
                    elif "In Progress" in estado_raw or "En curso" in estado_raw:
                        estado = "EN VIVO"
                    else:
                        estado = "PROGRAMADO"
                    goles_h = home.get("score", "-")
                    goles_a = away.get("score", "-")
                    hora_iso = game.get("gameDate", "")
                    hora_vzla = "TBD"
                    fecha_evento = fecha
                    if hora_iso:
                        try:
                            dt_utc = datetime.fromisoformat(hora_iso.replace("Z", "+00:00"))
                            hora_vzla = dt_utc.astimezone(VZLA).strftime("%I:%M %p")
                            fecha_evento = dt_utc.astimezone(VZLA).strftime("%Y-%m-%d")
                        except Exception:
                            pass

                    match_tsdb = None
                    nh, na = _norm_eq(nombre_h), _norm_eq(nombre_a)
                    for cand in tsdb_lvbp:
                        ch = _norm_eq((cand.get("home") or {}).get("nombre"))
                        ca = _norm_eq((cand.get("away") or {}).get("nombre"))
                        if (nh and ch and (nh in ch or ch in nh)) or (na and ca and (na in ca or ca in na)):
                            match_tsdb = cand
                            break

                    pitcher_h = (home.get("probablePitcher") or {}).get("fullName", "")
                    pitcher_a = (away.get("probablePitcher") or {}).get("fullName", "")
                    datos_l = dict((match_tsdb or {}).get("datos_local") or {})
                    datos_v = dict((match_tsdb or {}).get("datos_visitante") or {})
                    if pitcher_h:
                        datos_l["titulares_probables"] = [f"Lanzador probable: {pitcher_h}"]
                    if pitcher_a:
                        datos_v["titulares_probables"] = [f"Lanzador probable: {pitcher_a}"]

                    escudo_h = _escudo_lvbp_seguro(
                        nombre_h,
                        team_id=team_h.get("id"),
                        fallback_tsdb=((match_tsdb or {}).get("home") or {}).get("escudo", ""),
                    )
                    escudo_a = _escudo_lvbp_seguro(
                        nombre_a,
                        team_id=team_a.get("id"),
                        fallback_tsdb=((match_tsdb or {}).get("away") or {}).get("escudo", ""),
                    )

                    partidos.append({
                        "sport": "LVBP",
                        "league": "LVBP · Venezuela",
                        "game_id": game_id,
                        "solo_marcador": False,
                        "home": {"nombre": nombre_h, "escudo": escudo_h},
                        "away": {"nombre": nombre_a, "escudo": escudo_a},
                        "goles_local": goles_h,
                        "goles_visitante": goles_a,
                        "estado": estado,
                        "minuto": estado_raw,
                        "hora": hora_vzla,
                        "fecha": fecha_evento,
                        "venue": (game.get("venue") or {}).get("name", "Estadio LVBP"),
                        "datos_local": datos_l,
                        "datos_visitante": datos_v,
                        "h2h_reciente": (match_tsdb or {}).get("h2h_reciente") or [],
                    })
                except Exception as ex:
                    log.warning(f"⚠️ LVBP juego saltado: {_censurar_secretos(ex)}")
        return partidos if partidos else tsdb_lvbp
    except Exception as ex:
        log.warning(f"⚠️ MLB Stats API LVBP no disponible: {_censurar_secretos(ex)}; usando respaldo fuentes.lvbp()")
        return tsdb_lvbp


def _enriquecer_top_partidos(partidos):
    hoy_str = datetime.now(VZLA).strftime("%Y-%m-%d")
    candidatos = [
        p for p in partidos
        if not p.get("solo_marcador")
        and p.get("estado") != "FINALIZADO"
        and (not SOLO_HOY_IA or p.get("fecha") == hoy_str)
    ]

    def clave_prioridad(p):
        liga_rank = PRIORIDAD_LIGAS.get(p.get("league", ""), 99)
        es_hoy = 0 if p.get("fecha") == hoy_str else (1 if p.get("fecha") > hoy_str else 2)
        tiene_cuota = 0 if p.get("mercado_apuestas") else 1
        return (es_hoy, liga_rank, tiene_cuota, p.get("game_id", ""))

    candidatos_ordenados = sorted(candidatos, key=clave_prioridad)
    top_ids = {p["game_id"] for p in candidatos_ordenados[:MAX_PARTIDOS_IA]}
    enriquecer_ids = {p["game_id"] for p in candidatos_ordenados[:MAX_ENRIQUECIMIENTO_TOP]}

    degradados = 0
    for p in partidos:
        if not p.get("solo_marcador") and p.get("estado") != "FINALIZADO" and p["game_id"] not in top_ids:
            p["solo_marcador"] = True
            degradados += 1
    if degradados:
        log.info(f"🎯 Top {MAX_PARTIDOS_IA} IA aplicado ({degradados} eventos extra pasan a solo marcador)")

    for p in candidatos_ordenados[:MAX_ENRIQUECIMIENTO_TOP]:
        if p["game_id"] not in enriquecer_ids:
            continue
        liga = p.get("league", "")
        local = p.get("home", {}).get("nombre", "")
        visitante = p.get("away", {}).get("nombre", "")

        if ODDS_API_KEY and liga in ODDS_SPORTS_MAP:
            eventos_odds = _consultar_odds_api_liga(liga)
            h_low = (local or "").lower()
            a_low = (visitante or "").lower()
            for ev in eventos_odds:
                eh = (ev.get("home_team") or "").lower()
                ea = (ev.get("away_team") or "").lower()
                if (h_low and h_low in eh) or (a_low and a_low in ea):
                    bm = (ev.get("bookmakers") or [{}])[0]
                    mercados = {m.get("key", ""): m.get("outcomes", []) for m in bm.get("markets") or []}
                    if mercados:
                        p["mercado_apuestas"] = {
                            **p.get("mercado_apuestas", {}),
                            "fuente_externa": "TheOddsAPI",
                            "casa": bm.get("title", ""),
                            "mercados_externos": mercados,
                        }
                    break

        if APISPORTS_KEY and liga == "MLB":
            resp_list = _consultar_apisports_mlb_fecha(p.get("fecha", hoy_str))
            if resp_list:
                h_last = (local or "").lower().split()[-1] if local else ""
                a_last = (visitante or "").lower().split()[-1] if visitante else ""
                for g_api in resp_list:
                    teams_api = g_api.get("teams") or {}
                    th = ((teams_api.get("home") or {}).get("name") or "").lower()
                    ta = ((teams_api.get("away") or {}).get("name") or "").lower()
                    if (h_last and h_last in th) or (a_last and a_last in ta):
                        p["contexto_apisports_mlb"] = {
                            "estado_api": (g_api.get("status") or {}).get("long", ""),
                            "estadio_api": ((g_api.get("stadium") or {}).get("name") or ""),
                        }
                        break

                stats_av = _obtener_stats_avanzadas(liga, local, visitante, fecha=p.get("fecha"))
        if stats_av:
            p["stats_avanzadas"] = stats_av

    # v9.2: enriquecer MLB con fuentes.mlb() (promedios reales, splits, h2h, lanzador)
    _enriquecer_mlb_fuentes(partidos)

    return partidos


def _enriquecer_mlb_fuentes(partidos):
    """
    v9.2: enriquece los partidos de MLB con datos de fuentes.mlb(fecha):
      - promedios_reales (carreras a favor/contra, % victorias, posición)
      - splits (local vs visita)
      - h2h_reciente (últimos 5 con res_local)
      - lanzador_probable (fullName limpio)
    Mantiene marcador en vivo, cuotas y lesiones de ESPN intactos.
    Si fuentes.mlb() falla, no rompe nada.
    """
    if not partidos:
        return
    fechas_mlb = {}
    for p in partidos:
        if str(p.get("league") or "").upper() != "MLB":
            continue
        if p.get("solo_marcador"):
            continue
        f = p.get("fecha")
        if f:
            fechas_mlb.setdefault(f, []).append(p)
    if not fechas_mlb:
        return

    fn_mlb = getattr(fuentes, "mlb", None)
    if not callable(fn_mlb):
        return

    for fecha_mlb, lista_partidos in fechas_mlb.items():
        try:
            extras = fn_mlb(fecha_mlb) or []
        except Exception as ex:
            log.warning(f"⚠️ fuentes.mlb({fecha_mlb}) falló: {_censurar_secretos(ex)}")
            continue

        indice = {}
        for ex in extras:
            if not isinstance(ex, dict):
                continue
            h_norm = _norm_eq((ex.get("home") or {}).get("nombre", ""))
            a_norm = _norm_eq((ex.get("away") or {}).get("nombre", ""))
            if h_norm and a_norm:
                indice[f"{h_norm}|{a_norm}"] = ex

        for p in lista_partidos:
            h_norm = _norm_eq((p.get("home") or {}).get("nombre", ""))
            a_norm = _norm_eq((p.get("away") or {}).get("nombre", ""))
            clave = f"{h_norm}|{a_norm}"
            ex = indice.get(clave)
            if not ex:
                continue
            dl_ex = ex.get("datos_local") or {}
            dv_ex = ex.get("datos_visitante") or {}
            dl = p.get("datos_local") or {}
            dv = p.get("datos_visitante") or {}

            def _merge_si_falta(dst, src, campos):
                for c in campos:
                    if c in src and (c not in dst or not dst.get(c)):
                        dst[c] = src[c]

            _merge_si_falta(dl, dl_ex, (
                "promedios_reales",
                "splits",
                "promedio_ponderado_reciente",
                "ultimos_5_juegos",
                "forma_reciente",
                "dias_descanso",
                "n_muestra",
                "lanzador_probable",
                "record_total",
                "record_local",
                "record_visitante",
                "estadisticas_equipo",
            ))
            _merge_si_falta(dv, dv_ex, (
                "promedios_reales",
                "splits",
                "promedio_ponderado_reciente",
                "ultimos_5_juegos",
                "forma_reciente",
                "dias_descanso",
                "n_muestra",
                "lanzador_probable",
                "record_total",
                "record_local",
                "record_visitante",
                "estadisticas_equipo",
            ))
            p["datos_local"] = dl
            p["datos_visitante"] = dv
            if not p.get("h2h_reciente") and ex.get("h2h_reciente"):
                p["h2h_reciente"] = ex["h2h_reciente"]


def _aplicar_reparto_fijo(partidos):
    hoy_str = datetime.now(VZLA).strftime("%Y-%m-%d")
    prioritarios = []
    vistos = set()

    for liga_nom, cupo in REPARTO_FIJO.items():
        candidatos_liga = [
            p for p in partidos
            if p.get("league") == liga_nom
            and not p.get("solo_marcador")
            and p.get("estado") != "FINALIZADO"
            and (not SOLO_HOY_IA or p.get("fecha") == hoy_str)
            and p.get("game_id") not in vistos
        ]
        candidatos_liga.sort(key=lambda p: (0 if p.get("mercado_apuestas") else 1, p.get("game_id", "")))
        for p in candidatos_liga[:cupo]:
            prioritarios.append(p)
            vistos.add(p["game_id"])

    restantes = [p for p in partidos if p.get("game_id") not in vistos]
    restantes.sort(key=lambda p: PRIORIDAD_LIGAS.get(p.get("league", ""), 99))
    return prioritarios + restantes


def obtener_partidos():
    hoy = datetime.now(VZLA)
    hoy_str = hoy.strftime("%Y-%m-%d")
    partidos, vistos = [], set()
    ligas = [(n, r, True) for n, r in ESPN_LIGAS.items()] + [(n, r, False) for n, r in ESPN_SOLO_MARCADOR.items()]

    for offset in (-1, 0, 1):
        fecha_dt = hoy + timedelta(days=offset)
        fecha_espn = fecha_dt.strftime("%Y%m%d")
        fecha_consulta = fecha_dt.strftime("%Y-%m-%d")
        log.info(f"📅 Consultando fecha Venezuela: {fecha_consulta}")

        for nombre_liga, ruta, analizar in ligas:
            try:
                resp = _http_get_seguro(f"{ESPN_BASE}{ruta}/scoreboard?dates={fecha_espn}", timeout=15)
                if not resp or not resp.ok:
                    status = resp.status_code if resp else "sin respuesta"
                    log.warning(f"⚠️ HTTP {status} en {nombre_liga} ({fecha_consulta})")
                    continue
                data = resp.json() or {}
                debe_analizar_dia = analizar and (not SOLO_HOY_IA or fecha_consulta == hoy_str)
                lesiones = lesiones_liga(ruta) if debe_analizar_dia else {}
                for e in data.get("events", []):
                    try:
                        deporte = "FÚTBOL" if "soccer" in ruta else nombre_liga.upper()
                        game_id = f'{deporte}_{e.get("id", "x")}'
                        if game_id in vistos:
                            continue
                        vistos.add(game_id)
                        estado, minuto = mapear_estado(e.get("status", {}))
                        if offset < 0 and estado == "PROGRAMADO":
                            continue
                        comp = e["competitions"][0]
                        comps = comp.get("competitors", [])
                        if len(comps) < 2:
                            continue
                        home = next((c for c in comps if c.get("homeAway") == "home"), comps[0])
                        away = next((c for c in comps if c.get("homeAway") == "away"), comps[1])
                        team_h = home.get("team") or {}
                        team_a = away.get("team") or {}
                        id_h, nombre_h = str(team_h.get("id", "")), team_h.get("displayName", "Local")
                        id_a, nombre_a = str(team_a.get("id", "")), team_a.get("displayName", "Visitante")
                        goles_h = "-" if estado == "PROGRAMADO" else int(home.get("score", 0) or 0)
                        goles_a = "-" if estado == "PROGRAMADO" else int(away.get("score", 0) or 0)
                        try:
                            fecha_iso = (e.get("date") or "").strip()
                            if fecha_iso.endswith("Z"):
                                fecha_iso = fecha_iso[:-1] + "+00:00"
                            dt_utc = datetime.fromisoformat(fecha_iso)
                            hora_vzla = dt_utc.astimezone(VZLA).strftime("%I:%M %p")
                            fecha_evento = dt_utc.astimezone(VZLA).strftime("%Y-%m-%d")
                        except Exception:
                            hora_vzla, fecha_evento = "TBD", fecha_consulta
                        analizar_evento = analizar and (not SOLO_HOY_IA or fecha_evento == hoy_str)
                        incluir_hist = analizar_evento and estado != "FINALIZADO" and offset >= 0
                        if analizar_evento:
                            datos_l, h2h_lista = resumen_competidor(
                                home, ruta=ruta, incluir_historial=incluir_hist, rival_id=id_a, rival_nombre=nombre_a
                            )
                            datos_v, _ = resumen_competidor(
                                away, ruta=ruta, incluir_historial=incluir_hist, rival_id=id_h, rival_nombre=nombre_h
                            )
                        else:
                            datos_l, datos_v, h2h_lista = {}, {}, []

                        partidos.append({
                            "sport": deporte,
                            "league": nombre_liga,
                            "game_id": game_id,
                            "solo_marcador": not analizar_evento,
                            "home": {"nombre": nombre_h, "escudo": team_h.get("logo", "")},
                            "away": {"nombre": nombre_a, "escudo": team_a.get("logo", "")},
                            "goles_local": goles_h,
                            "goles_visitante": goles_a,
                            "estado": estado,
                            "minuto": minuto,
                            "hora": hora_vzla,
                            "fecha": fecha_evento,
                            "venue": (comp.get("venue") or {}).get("fullName", "N/A"),
                            "datos_local": datos_l,
                            "datos_visitante": datos_v,
                            "h2h_reciente": h2h_lista,
                            "lesiones_local": lesiones.get(nombre_h, []) if analizar_evento else [],
                            "lesiones_visitante": lesiones.get(nombre_a, []) if analizar_evento else [],
                            "mercado_apuestas": resumen_mercado(comp) if analizar_evento else {},
                        })
                    except Exception as ex:
                        log.warning(f"⚠️ Evento saltado: {_censurar_secretos(ex)}")
            except Exception as ex:
                log.error(f"❌ Error {nombre_liga}: {_censurar_secretos(ex)}")

        try:
            for lv in obtener_lvbp_mlb(fecha_consulta):
                if lv["game_id"] in vistos:
                    continue
                vistos.add(lv["game_id"])
                if SOLO_HOY_IA and lv.get("fecha") != hoy_str:
                    lv["solo_marcador"] = True
                partidos.append(lv)
        except Exception as ex:
            log.warning(f"⚠️ LVBP no disponible: {_censurar_secretos(ex)}")

    partidos = _aplicar_reparto_fijo(partidos)
    partidos = _enriquecer_top_partidos(partidos)
    log.info(f"📊 Total eventos procesados: {len(partidos)}")
    return partidos


def cargar_previos():
    hoy = datetime.now(VZLA)
    fechas = [(hoy + timedelta(days=o)).strftime("%Y-%m-%d") for o in (-1, 0, 1)]
    try:
        for d in db.collection("matches").where(filter=FieldFilter("fecha", "in", fechas)).stream():
            PREV[d.id] = d.to_dict() or {}
        for d in db.collection("matches_vip").where(filter=FieldFilter("fecha", "in", fechas)).stream():
            VIP_CACHE[d.id] = d.to_dict() or {}
        log.info(f"📥 Precargados {len(PREV)} partidos y {len(VIP_CACHE)} VIP de Firestore")
    except Exception as ex:
        log.warning(f"⚠️ No se pudieron precargar previos: {_censurar_secretos(ex)}")


def extraer_json(texto):
    if not texto:
        raise ValueError("Respuesta vacía de Gemini")
    limpio = re.sub(r"^```(?:json)?\s*|\s*```$", "", texto.strip(), flags=re.IGNORECASE).strip()
    try:
        return json.loads(limpio)
    except Exception:
        ini, fin = limpio.find("{"), limpio.rfind("}")
        if ini != -1 and fin > ini:
            return json.loads(limpio[ini:fin + 1])
        raise


def limpiar_insuficientes(obj):
    if isinstance(obj, dict):
        return {k: limpiar_insuficientes(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [limpiar_insuficientes(v) for v in obj]
    if isinstance(obj, str) and obj.strip().lower() in {"datos insuficientes", "sin datos", "no disponible", "n/d"}:
        return ""
    return obj


def _normalizar_mercado(valor):
    txt = str(valor or "").strip()
    if txt in MERCADOS_VALIDOS:
        return txt
    low = txt.lower()
    if "doble" in low:
        return "Doble Oportunidad"
    if any(k in low for k in ("total", "over", "under", "alta", "baja")):
        return "Totales"
    if any(k in low for k in ("handicap", "hándicap", "spread", "runline", "puckline", "rl")):
        return "Handicap"
    if any(k in low for k in ("ambos", "btts")):
        return "Ambos Anotan"
    if any(k in low for k in ("prop", "jugador", "player")):
        return "Player Prop"
    return "Ganador"


def normalizar_probabilidades(pl, pv, pe, deporte, liga="", n_muestra=0):
    con_empate = _es_futbol(deporte, liga)
    if not con_empate:
        pe = 0.0
    vals = [max(0.0, _safe_float(pl, 0.0)), max(0.0, _safe_float(pv, 0.0)), max(0.0, _safe_float(pe, 0.0))]
    total = sum(vals)
    if total <= 0:
        raise ValueError("Probabilidades en cero")
    esc = [v * 100.0 / total for v in vals]

    if n_muestra > 0 and n_muestra < 5:
        reg = 0.15
        for i in range(3):
            esc[i] = esc[i] * (1 - reg) + 50.0 * reg
        total = sum(esc)
        esc = [v * 100.0 / total for v in esc]

    for i in range(3):
        if esc[i] > CAP_PROB_MAX:
            exceso = esc[i] - CAP_PROB_MAX
            esc[i] = CAP_PROB_MAX
            for j in range(3):
                if j != i:
                    esc[j] += exceso / 2.0
    base = [int(v) for v in esc]
    resto = 100 - sum(base)
    orden = sorted(range(3), key=lambda i: esc[i] - base[i], reverse=True)
    for k in range(resto):
        base[orden[k % 3]] += 1
    for i in range(3):
        if base[i] > CAP_PROB_MAX:
            base[i] -= 1
            j = min((k for k in range(3) if k != i), key=lambda k: base[k])
            base[j] += 1
    if not con_empate:
        base[2] = 0
        base[1] = 100 - base[0]
    return base[0], base[1], base[2]


def _validar_datos_para_ia(partido):
    """
    v9.1: valida datos mínimos para invocar al LLM.
    Chequea: equipos, nombres, fecha, sport, estado válido.
    Devuelve (ok, razon).
    """
    if not isinstance(partido, dict):
        return False, "partido_invalido"
    datos = partido.get("datos_local") or {}
    datos_v = partido.get("datos_visitante") or {}
    if not datos and not datos_v:
        return False, "sin_datos_equipos"
    if not (datos.get("nombre") or datos_v.get("nombre")):
        return False, "sin_nombres_equipos"
    if not partido.get("fecha"):
        return False, "sin_fecha"
    if not partido.get("sport"):
        return False, "sin_sport"
    if partido.get("estado") not in ("PROGRAMADO", "EN VIVO", "FINALIZADO"):
        return False, f"estado_invalido_{partido.get('estado')}"
    return True, "ok"


def _mercado_a_enum(mercado, linea=""):
    """Mapea mercado legible a enum interno (tipo_mercado)."""
    m = str(mercado or "").upper()
    l = str(linea or "").upper()
    if "OVER" in l:
        return "OVER"
    if "UNDER" in l:
        return "UNDER"
    if "BTTS" in m or "AMBOS" in m or "BTTS" in l:
        return "BTTS"
    if "RL" in m or "RUNLINE" in m or "PUCKLINE" in m or "RL" in l:
        return "RL"
    if "SPREAD" in m or "HANDICAP" in m:
        return "SPREAD"
    if "DOBLE" in m:
        return "SPREAD"
    if "TOTAL" in m:
        return "OVER"
    return "GANAR"


def validar_y_normalizar(a, deporte, liga="", es_vip=False, datos_input=None):
    """
    v9.0: AHORA usa prompts.normalizar_pronostico_json() y prompts.validar_respuesta().
    Aplica las 10 mejoras de prompts.py v7.2/v7.3.
    """
    if not isinstance(a, dict):
        raise ValueError("Análisis no es un objeto JSON")

    a = limpiar_insuficientes(a)

    try:
        a = prompts.normalizar_pronostico_json(
            a, deporte, es_vip=es_vip, datos_input=datos_input or {}
        )
    except Exception as ex:
        log.warning(f"⚠️ prompts.normalizar_pronostico_json falló: {_censurar_secretos(ex)}; usando fallback local")

    try:
        ok, errores = prompts.validar_respuesta(a)
        if not ok:
            log.warning(f"⚠️ Validación prompts: {errores[:3]}")
    except Exception as ex:
        log.debug(f"validar_respuesta no disponible: {_censurar_secretos(ex)}")

    for clave, defecto in [
        ("cadena_razonamiento_quant", ""),
        ("seccion1_estadisticas", {"local": {}, "visitante": {}}),
        ("seccion2_bajas", {}),
        ("jugadores_clave_evaluacion", []),
        ("seccion3_tendencias", []),
        ("seccion4_diagnostico_tactico", ""),
        ("seccion5_matchup_clave", ""),
        ("seccion6_mercados", {}),
        ("resumen_ejecutivo", ""),
    ]:
        a.setdefault(clave, defecto)

    p = a.get("seccion7_pronostico")
    if not isinstance(p, dict):
        raise ValueError("Falta seccion7_pronostico")

    pl, pv, pe = normalizar_probabilidades(
        _safe_float(p.get("prob_local")),
        _safe_float(p.get("prob_visitante")),
        _safe_float(p.get("prob_empate")),
        deporte,
        liga,
    )
    p["prob_local"], p["prob_visitante"], p["prob_empate"] = pl, pv, pe
    p["prob_max"] = max(pl, pv, pe)
    pm = p["prob_max"]
    p["nivel_confianza"] = _etiqueta_confianza(pm)

    try:
        p["stake_unidades"] = max(1, min(5, int(p.get("stake_unidades") or 1)))
    except Exception:
        p["stake_unidades"] = 1

    try:
        p["score_confianza_datos"] = max(0, min(100, int(p.get("score_confianza_datos") or 0)))
    except Exception:
        p["score_confianza_datos"] = 0

    p["mercado"] = _normalizar_mercado(p.get("mercado"))

    if not str(p.get("pick_recomendado", "")).strip():
        raise ValueError("Falta pick_recomendado")

    if not p.get("tipo_mercado"):
        p["tipo_mercado"] = _mercado_a_enum(p["mercado"], p.get("linea_mercado", ""))
    if not p.get("linea_mercado"):
        p["linea_mercado"] = "ML"
    if p.get("edge_pct") is None:
        p["edge_pct"] = 0.0
    if not p.get("justificacion_vip"):
        p["justificacion_vip"] = p.get("justificacion", "")
    if not p.get("confianza_ensemble"):
        p["confianza_ensemble"] = "media" if pm >= 65 else "baja"

    a["seccion7_pronostico"] = p
    return a


def texto_lecciones(liga):
    if liga not in LECC:
        try:
            doc_id = re.sub(r"[^A-Za-z0-9_.-]", "-", str(liga or ""))[:100]
            snap = db.collection("lecciones_liga").document(doc_id).get()
            LECC[liga] = (snap.to_dict() or {}).get("lecciones", []) if snap.exists else []
        except Exception:
            LECC[liga] = []
    ls = LECC[liga]
    if not ls:
        return ""
    return (
        "\n\n## LECCIONES APRENDIDAS DE TUS FALLOS RECIENTES EN ESTA LIGA (aplícalas solo si los datos lo respaldan)\n"
        + "\n".join(f"- {x}" for x in ls[-8:])
        + "\nRecuerda: responde ÚNICAMENTE con el JSON del esquema."
    )


def _fallback_groq(prompt, partido):
    """
    v9.0: pasa la respuesta de Groq por normalización + validación.
    Si ensemble devuelve string JSON, se parsea; si devuelve dict, se usa directo.
    """
    try:
        resp, confianza = E.analizar_ensemble(prompt, prompts.SUPER_PROMPT, solo_gemini=False)
        if not resp:
            return None, "sin_datos"
        if isinstance(resp, str):
            try:
                resp = json.loads(resp)
            except Exception:
                resp = extraer_json(resp)
        if isinstance(resp, dict):
            resp = limpiar_insuficientes(resp)
        return resp, confianza
    except Exception as ex:
        log.warning(f"⚠️ Fallback Groq falló {partido['game_id']}: {_censurar_secretos(ex)}")
    return None, "sin_datos"


def analizar_partido(partido, usar_ensemble=False):
    """
    v9.1: devuelve (analisis, confianza_ens, auditoria).
    Infiere es_vip_hint del prob_max antes de normalizar (parche 2).
    """
    global CUOTA_AGOTADA, CONTADOR_IA_USADAS
    if CUOTA_AGOTADA:
        raise CuotaGeminiAgotada("Freno automático activo por cuota 429")

    fecha_hoy = datetime.now(VZLA).strftime("%d/%m/%Y")
    datos = {
        k: v
        for k, v in partido.items()
        if k not in ("solo_marcador", "escudo_local", "escudo_visitante")
        and v not in ("", [], {}, None)
    }
    datos["home"] = {"nombre": partido["home"]["nombre"]}
    datos["away"] = {"nombre": partido["away"]["nombre"]}

    ok_datos, razon = _validar_datos_para_ia(partido)
    if not ok_datos:
        log.warning(f"⚠️ Datos insuficientes para IA {partido['game_id']}: {razon}")

    prompt = prompts.construir(partido["sport"], fecha_hoy, datos) + texto_lecciones(partido["league"])

    es_vip_hint = False

    if usar_ensemble and CONTADOR_IA_USADAS < MAX_ENRIQUECIMIENTO_TOP:
        try:
            resp, confianza = E.analizar_ensemble(prompt, prompts.SUPER_PROMPT, solo_gemini=False)
            if not resp:
                raise ValueError("Ensemble vacío")
            if isinstance(resp, str):
                resp = extraer_json(resp)
            _pm_hint = _safe_float((resp.get("seccion7_pronostico") or {}).get("prob_max", 0), 0.0) if isinstance(resp, dict) else 0.0
            _es_vip_hint = _pm_hint >= UMBRAL_VIP
            analisis = validar_y_normalizar(
                resp, partido["sport"], partido.get("league", ""),
                es_vip=_es_vip_hint, datos_input=datos
            )
            CONTADOR_IA_USADAS += 1
            pm = _safe_float(analisis["seccion7_pronostico"].get("prob_max"), 0.0)
            aud = analisis.get("_auditoria_log", {})
            if aud:
                log.info(f"📋 Auditoría {partido['game_id']}: {json.dumps(aud.get('correcciones_aplicadas', {}), ensure_ascii=False)[:200]}")
            log.info(f"✅ ENSEMBLE OK {partido['game_id']} · confianza={confianza} · prob_max={pm}%")
            return analisis, confianza, aud
        except CuotaGeminiAgotada:
            raise
        except Exception as e:
            if _es_error_429(e):
                CUOTA_AGOTADA = True
                raise CuotaGeminiAgotada("Cuota diaria/por minuto agotada (429)")
            log.warning(f"⚠️ Ensemble falló {partido['game_id']}: {_censurar_secretos(e)}")

    if client is None:
        resp_fb, conf_fb = _fallback_groq(prompt, partido)
        if resp_fb:
            _pm_hint = _safe_float((resp_fb.get("seccion7_pronostico") or {}).get("prob_max", 0), 0.0) if isinstance(resp_fb, dict) else 0.0
            _es_vip_hint = _pm_hint >= UMBRAL_VIP
            analisis = validar_y_normalizar(
                resp_fb, partido["sport"], partido.get("league", ""),
                es_vip=_es_vip_hint, datos_input=datos
            )
            aud = analisis.get("_auditoria_log", {})
            log.info(f"✅ FALLBACK GROQ OK {partido['game_id']} · confianza={conf_fb}")
            return analisis, conf_fb, aud
        raise RuntimeError("Falta GEMINI_API_KEY y fallback Groq no disponible")

    config = types.GenerateContentConfig(response_mime_type="application/json")
    for intento in range(1, MAX_REINTENTOS + 1):
        try:
            resp = client.models.generate_content(model=MODELO_IA, contents=prompt, config=config)
            _raw = extraer_json(resp.text)
            _pm_hint = _safe_float((_raw.get("seccion7_pronostico") or {}).get("prob_max", 0), 0.0) if isinstance(_raw, dict) else 0.0
            _es_vip_hint = _pm_hint >= UMBRAL_VIP
            analisis = validar_y_normalizar(
                _raw, partido["sport"], partido.get("league", ""),
                es_vip=_es_vip_hint, datos_input=datos
            )
            aud = analisis.get("_auditoria_log", {})
            if aud:
                log.info(f"📋 Auditoría {partido['game_id']}: {json.dumps(aud.get('correcciones_aplicadas', {}), ensure_ascii=False)[:200]}")
            log.info(f"✅ IA OK {partido['game_id']} (intento {intento}/{MAX_REINTENTOS})")
            return analisis, "media", aud
        except Exception as e:
            if _es_error_429(e):
                resp_fb, conf_fb = _fallback_groq(prompt, partido)
                if resp_fb:
                    _pm_hint = _safe_float((resp_fb.get("seccion7_pronostico") or {}).get("prob_max", 0), 0.0) if isinstance(resp_fb, dict) else 0.0
                    _es_vip_hint = _pm_hint >= UMBRAL_VIP
                    analisis = validar_y_normalizar(
                        resp_fb, partido["sport"], partido.get("league", ""),
                        es_vip=_es_vip_hint, datos_input=datos
                    )
                    aud = analisis.get("_auditoria_log", {})
                    log.info(f"✅ FALLBACK GROQ OK {partido['game_id']} · confianza={conf_fb}")
                    return analisis, conf_fb, aud
                CUOTA_AGOTADA = True
                raise CuotaGeminiAgotada("Cuota diaria/por minuto agotada (429)")
            log.warning(f"⚠️ Intento {intento}/{MAX_REINTENTOS} falló {partido['game_id']}: {_censurar_secretos(e)}")
            if intento < MAX_REINTENTOS:
                time.sleep(4 * intento)
    raise Exception(f"Falló IA {partido['game_id']} tras {MAX_REINTENTOS} intentos")


def analisis_publico_de(analisis):
    """
    v9.0: expone pública la información de contexto.
    Excluye seccion6 (mercados), seccion7 (pick) y justificación VIP.
    """
    if not isinstance(analisis, dict):
        return {}
    claves_publicas = (
        "seccion1_estadisticas",
        "seccion2_bajas",
        "seccion3_tendencias",
        "seccion4_diagnostico_tactico",
        "seccion5_matchup_clave",
        "cadena_razonamiento_quant",
        "jugadores_clave_evaluacion",
        "resumen_ejecutivo",
    )
    return {k: analisis[k] for k in claves_publicas if k in analisis}


def guardar_minimo(partido, schema=0, con_error=False, intentos_ia=0):
    ref = db.collection("matches").document(partido["game_id"])
    snap = ref.get()
    if snap.exists:
        actualizacion = {}
        if con_error:
            actualizacion["analisis_error"] = True
            actualizacion["intentos_ia"] = int(intentos_ia or 0)
        if partido["home"].get("escudo"):
            actualizacion["escudo_local"] = partido["home"]["escudo"]
        if partido["away"].get("escudo"):
            actualizacion["escudo_visitante"] = partido["away"]["escudo"]
        if actualizacion:
            actualizacion["actualizado_en"] = firestore.SERVER_TIMESTAMP
            ref.set(actualizacion, merge=True)
            PREV.setdefault(partido["game_id"], {}).update(
                {k: v for k, v in actualizacion.items() if k != "actualizado_en"}
            )
        return
    doc = {
        "game_id": partido["game_id"],
        "sport": partido["sport"],
        "league": partido["league"],
        "home": partido["home"]["nombre"],
        "away": partido["away"]["nombre"],
        "escudo_local": partido["home"].get("escudo", ""),
        "escudo_visitante": partido["away"].get("escudo", ""),
        "solo_marcador": bool(partido.get("solo_marcador")),
        "hora": partido["hora"],
        "fecha": partido["fecha"],
        "estado": partido["estado"],
        "minuto": partido["minuto"],
        "goles_local": partido["goles_local"],
        "goles_visitante": partido["goles_visitante"],
        "resultado_ia": "",
        "acierto_tipo": "GANADOR",
        "es_vip": False,
        "pick_gratis": False,
        "confianza": "",
        "confianza_ensemble": "",
        "semaforo": "",
        "prob_max": 0,
        "prob_local": 0,
        "prob_empate": 0,
        "prob_visitante": 0,
        "tipo_mercado": "",
        "edge_pct": None,
        "cuota_mercado": None,
        "cuota_mercado_estimada": None,
        "prob_implicita": None,
        "schema_version": schema,
        "analisis_error": bool(con_error),
        "intentos_ia": int(intentos_ia or 0),
        "es_vip_bloqueado": False,
        "desbloqueado_post_final": False,
        "verificacion_publica": False,
    }
    ref.set(dict(doc, actualizado_en=firestore.SERVER_TIMESTAMP))
    PREV[partido["game_id"]] = doc


def _sincronizar_historial_vip_doc(
    gid, m, veredicto, pick_prev="", mercado_prev="", linea_prev="",
    tipo_mercado_prev="", pron_full=None
):
    """
    v9.0: guarda campos extendidos en historial_vip (tipo_mercado enum,
    edge_pct, cuota estimada, prob_implicita, confianza_ensemble,
    justificacion_vip, score_confianza_datos).
    """
    pron = pron_full or ((m.get("analisis") or {}).get("seccion7_pronostico") or {})
    prob_l = _safe_float(m.get("prob_local"), 0.0)
    prob_v = _safe_float(m.get("prob_visitante"), 0.0)
    prob_e = _safe_float(m.get("prob_empate"), 0.0)
    prob_pick = _safe_float(m.get("prob_max"), max(prob_l, prob_v, prob_e))
    pick_txt = pick_prev or pron.get("pick_recomendado", "")
    mercado_txt = mercado_prev or pron.get("mercado", "")
    linea_txt = linea_prev or pron.get("linea_mercado", "")
    tipo_mercado_txt = tipo_mercado_prev or pron.get("tipo_mercado", "") or _mercado_a_enum(mercado_txt, linea_txt)
    just_txt = (pron.get("justificacion_vip") or pron.get("justificacion") or "")[:400]
    marcador = f"{m.get('goles_local', '-')}-{m.get('goles_visitante', '-')}"

    doc_hist_vip = {
        "game_id": gid,
        "match_id": gid,
        "fecha": m.get("fecha", ""),
        "sport": m.get("sport", ""),
        "deporte": m.get("sport", ""),
        "league": m.get("league", ""),
        "liga": m.get("league", ""),
        "home": m.get("home", ""),
        "local": m.get("home", ""),
        "away": m.get("away", ""),
        "visitante": m.get("away", ""),
        "goles_local": m.get("goles_local", "-"),
        "goles_visitante": m.get("goles_visitante", "-"),
        "pick": pick_txt,
        "pick_recomendado": pick_txt,
        "tipo_mercado": tipo_mercado_txt,
        "mercado": mercado_txt,
        "linea_mercado": linea_txt,
        "edge_pct": m.get("edge_pct"),
        "cuota_mercado": m.get("cuota_mercado"),
        "cuota_mercado_estimada": m.get("cuota_mercado_estimada") or pron.get("cuota_mercado_estimada"),
        "prob_implicita": m.get("prob_implicita") or pron.get("prob_implicita"),
        "prob_max": prob_pick,
        "prob_pick": prob_pick,
        "confianza": _etiqueta_confianza(prob_pick),
        "confianza_ensemble": m.get("confianza_ensemble", pron.get("confianza_ensemble", "media")),
        "score_confianza_datos": m.get("score_confianza_datos", pron.get("score_confianza_datos", 0)),
        "justificacion_vip": just_txt,
        "resultado_ia": veredicto,
        "marcador_real": marcador,
        "marcador_estimado": pron.get("marcador_estimado", ""),
        "fecha_finalizado": datetime.now(timezone.utc).isoformat(),
    }
    db.collection("historial_vip").document(gid).set(doc_hist_vip, merge=True)


def aplicar_cambios(doc_ref, prev, base, veredicto, acierto_tipo, es_vip_prev, game_id, partido):
    cambios = {k: v for k, v in base.items() if prev.get(k) != v}
    if veredicto and prev.get("resultado_ia") != veredicto:
        cambios["resultado_ia"] = veredicto
        cambios["acierto_tipo"] = acierto_tipo
    estado_actual = partido.get("estado", "")
    if estado_actual == "FINALIZADO":
        cambios["desbloqueado_post_final"] = True
        cambios["verificacion_publica"] = True
        cambios["es_vip_bloqueado"] = False
    elif es_vip_prev:
        cambios["es_vip_bloqueado"] = bool(not partido.get("pick_gratis") and estado_actual != "FINALIZADO")
    if cambios:
        prev.update(cambios)
        cambios_fs = dict(cambios, actualizado_en=firestore.SERVER_TIMESTAMP)
        doc_ref.set(cambios_fs, merge=True)
        if es_vip_prev:
            db.collection("matches_vip").document(game_id).set(cambios_fs, merge=True)
            VIP_CACHE.setdefault(game_id, {}).update(cambios)
        if partido.get("estado") == "FINALIZADO" and prev.get("archivado"):
            db.collection("historial").document(game_id).set({
                "estado": "FINALIZADO",
                "goles_local": partido["goles_local"],
                "goles_visitante": partido["goles_visitante"],
                "resultado_ia": prev.get("resultado_ia", veredicto),
                "acierto_tipo": prev.get("acierto_tipo", acierto_tipo),
                "desbloqueado_post_final": True,
                "verificacion_publica": True,
                "es_vip_bloqueado": False,
            }, merge=True)
        log.info(f"🔄 {game_id} | {partido['estado']} ({partido['goles_local']}-{partido['goles_visitante']}) {veredicto}")


def procesar_y_guardar(partido, modo):
    """
    v9.1: propaga campos extendidos + loguea desajuste_pick detectado (parche 7).
    """
    game_id = partido["game_id"]
    doc_ref = db.collection("matches").document(game_id)
    prev = PREV.get(game_id)
    if prev is None:
        snap = doc_ref.get()
        prev = snap.to_dict() if snap.exists else None
    existe = prev is not None
    prev = prev or {}
    if existe:
        PREV[game_id] = prev
    es_vip_prev = bool(prev.get("es_vip", False))
    gratis_prev = bool(prev.get("pick_gratis", False))
    intentos_prev = int(prev.get("intentos_ia", 0) or 0)

    base = {
        "estado": partido["estado"],
        "minuto": partido["minuto"],
        "goles_local": partido["goles_local"],
        "goles_visitante": partido["goles_visitante"],
        "fecha": partido["fecha"],
        "hora": partido["hora"],
    }
    if partido["home"].get("escudo"):
        base["escudo_local"] = partido["home"]["escudo"]
    if partido["away"].get("escudo"):
        base["escudo_visitante"] = partido["away"]["escudo"]

    if partido.get("solo_marcador") or modo == "vivo":
        if existe:
            aplicar_cambios(doc_ref, prev, base, "", "GANADOR", False, game_id, partido)
        else:
            guardar_minimo(partido, schema=SCHEMA_VERSION if partido.get("solo_marcador") else 0)
        return False

    prob_l = _safe_float(prev.get("prob_local"), 0.0)
    prob_v = _safe_float(prev.get("prob_visitante"), 0.0)
    prob_e = _safe_float(prev.get("prob_empate"), 0.0)
    pron_prev = ((prev.get("analisis") or {}).get("seccion7_pronostico") or {})
    pick_prev = pron_prev.get("pick_recomendado", "")
    mercado_prev = pron_prev.get("mercado", "")
    linea_prev = pron_prev.get("linea_mercado", "")
    tipo_mercado_prev = pron_prev.get("tipo_mercado", "")
    tiene_vip_doc = False

    if es_vip_prev:
        vp = VIP_CACHE.get(game_id)
        if vp is None:
            vip_snap = db.collection("matches_vip").document(game_id).get()
            if vip_snap.exists:
                vp = vip_snap.to_dict() or {}
                VIP_CACHE[game_id] = vp
        if vp:
            tiene_vip_doc = bool(vp.get("analisis"))
            if not (prob_l or prob_v or prob_e) or not pick_prev:
                prob_l, prob_v, prob_e = (_safe_float(vp.get(k), 0.0) for k in ("prob_local", "prob_visitante", "prob_empate"))
                pron_vip = ((vp.get("analisis") or {}).get("seccion7_pronostico") or {})
                pick_prev = pick_prev or pron_vip.get("pick_recomendado", "")
                mercado_prev = mercado_prev or pron_vip.get("mercado", "")
                linea_prev = linea_prev or pron_vip.get("linea_mercado", "")
                tipo_mercado_prev = tipo_mercado_prev or pron_vip.get("tipo_mercado", "")

    veredicto, acierto_tipo = evaluar_acierto(
        prob_l, prob_v, prob_e,
        partido["goles_local"], partido["goles_visitante"],
        partido["estado"], pick_prev, mercado_prev, linea_prev,
        tipo_mercado=tipo_mercado_prev,
    )

    if partido["estado"] == "FINALIZADO" and veredicto in ("ACIERTO", "FALLO"):
        try:
            C.guardar_calibracion(
                db, prev,
                {"prob_pick": max(prob_l, prob_v, prob_e), "tipo_mercado": mercado_prev,
                 "pick_recomendado": pick_prev, "edge_pct": prev.get("edge_pct")},
                veredicto == "ACIERTO",
            )
        except Exception:
            pass
        if es_vip_prev and not gratis_prev:
            try:
                vp_full = VIP_CACHE.get(game_id) or {}
                pron_full = ((vp_full.get("analisis") or prev.get("analisis") or {}).get("seccion7_pronostico") or {})
                base_hist = {
                    **prev,
                    "estado": "FINALIZADO",
                    "goles_local": partido["goles_local"],
                    "goles_visitante": partido["goles_visitante"],
                    "fecha": partido["fecha"],
                    "home": partido["home"]["nombre"],
                    "away": partido["away"]["nombre"],
                    "sport": partido["sport"],
                    "league": partido["league"],
                }
                _sincronizar_historial_vip_doc(
                    game_id, base_hist, veredicto,
                    pick_prev=pick_prev, mercado_prev=mercado_prev,
                    linea_prev=linea_prev, tipo_mercado_prev=tipo_mercado_prev,
                    pron_full=pron_full
                )
            except Exception:
                pass

    if existe:
        aplicar_cambios(doc_ref, prev, base, veredicto, acierto_tipo, es_vip_prev, game_id, partido)
        ya_analizado = (
            bool(prev.get("analisis"))
            or (es_vip_prev and tiene_vip_doc)
            or (_safe_float(prev.get("prob_max"), 0.0) > 0 and prev.get("schema_version") == SCHEMA_VERSION)
        )
        if ya_analizado and not prev.get("analisis_error"):
            return False
        if prev.get("analisis_error") and intentos_prev >= 2:
            return False
        necesita = (
            modo == "full"
            and partido["estado"] != "FINALIZADO"
            and (not ya_analizado or prev.get("analisis_error"))
        )
        if not necesita:
            return False
    else:
        if partido["estado"] == "FINALIZADO":
            guardar_minimo(partido, schema=SCHEMA_VERSION)
            return False

    if CUOTA_AGOTADA or MAX_PARTIDOS_IA == 0:
        if not existe:
            guardar_minimo(partido, schema=SCHEMA_VERSION if MAX_PARTIDOS_IA == 0 else 0)
        return False

    try:
        usar_ensemble = (CONTADOR_IA_USADAS < MAX_ENRIQUECIMIENTO_TOP)
        analisis, confianza_ens, auditoria = analizar_partido(partido, usar_ensemble=usar_ensemble)
    except CuotaGeminiAgotada:
        if not existe:
            guardar_minimo(partido, schema=0, con_error=False, intentos_ia=intentos_prev)
        raise
    except Exception:
        guardar_minimo(partido, schema=SCHEMA_VERSION, con_error=True, intentos_ia=intentos_prev + 1)
        raise

    nuevo_intento = intentos_prev + 1
    p = analisis["seccion7_pronostico"]
    prob_l, prob_v, prob_e = _safe_float(p["prob_local"]), _safe_float(p["prob_visitante"]), _safe_float(p["prob_empate"])
    pm = max(prob_l, prob_v, prob_e)

    try:
        cal_liga = C.obtener_calibracion_para_liga(db, partido["league"])
        if cal_liga and cal_liga.get("confiable"):
            pm_ajustado = C.ajustar_prob_por_calibracion(int(pm), cal_liga)
            if pm_ajustado != int(pm):
                log.info(f"📊 Calibración ajustó {game_id}: {pm}% → {pm_ajustado}%")
                pm = pm_ajustado
    except Exception:
        pass

    conf = _etiqueta_confianza(pm)
    p["nivel_confianza"] = conf
    es_vip = conf == "ALTA" or pm >= UMBRAL_VIP

    mercado_rec = p.get("mercado") or "Ganador"
    cuota_estimada = p.get("cuota_mercado_estimada")
    prob_implicita = p.get("prob_implicita")
    edge_pct = p.get("edge_pct")

    if mercado_rec == "Ganador":
        mercado_info = partido.get("mercado_apuestas") or {}
        cuota_raw = mercado_info.get("moneyline_local") if prob_l >= prob_v else mercado_info.get("moneyline_visitante")
        edge_kelly, stake_kelly, cuota_dec = calcular_ev_y_kelly(pm, cuota_raw, cuota_estimada)
        if edge_kelly is not None:
            edge_pct = edge_kelly
        stake_final = stake_kelly if cuota_dec else p.get("stake_unidades", 1)
    else:
        stake_final = p.get("stake_unidades", 1)
        cuota_dec = cuota_estimada

    if edge_pct is None and cuota_estimada:
        edge_pct, stake_calc, cuota_dec2 = calcular_ev_y_kelly(pm, None, cuota_estimada)
        if stake_calc:
            stake_final = stake_calc
        if cuota_dec2:
            cuota_dec = cuota_dec2

    if edge_pct is not None and edge_pct < 0:
        stake_final = 1

    _audit_coherencia = analisis.get("auditoria_coherencia") or {}
    if _audit_coherencia.get("desajuste_pick_detectado"):
        log.warning(f"⚠️ Desajuste pick-mercado detectado en {game_id}: tipo={p.get('tipo_mercado')} pick={p.get('pick_recomendado')}")

    datos_publicos = {
        "game_id": game_id,
        "sport": partido["sport"],
        "league": partido["league"],
        "home": partido["home"]["nombre"],
        "away": partido["away"]["nombre"],
        "escudo_local": partido["home"].get("escudo", ""),
        "escudo_visitante": partido["away"].get("escudo", ""),
        "solo_marcador": False,
        **base,
        "resultado_ia": veredicto,
        "acierto_tipo": acierto_tipo,
        "es_vip": es_vip,
        "pick_gratis": gratis_prev,
        "confianza": conf,
        "confianza_ensemble": confianza_ens or p.get("confianza_ensemble", "media"),
        "semaforo": semaforo(pm),
        "prob_max": pm,
        "prob_local": prob_l,
        "prob_empate": prob_e,
        "prob_visitante": prob_v,
        "tipo_mercado": p.get("tipo_mercado", ""),
        "stake_unidades": stake_final,
        "score_confianza_datos": p.get("score_confianza_datos", 0),
        "edge_pct": edge_pct,
        "cuota_mercado": cuota_dec,
        "cuota_mercado_estimada": cuota_estimada,
        "prob_implicita": prob_implicita,
        "analisis_publico": analisis_publico_de(analisis),
        "schema_version": SCHEMA_VERSION,
        "analisis_error": False,
        "intentos_ia": nuevo_intento,
        "es_vip_bloqueado": bool(es_vip and not gratis_prev and partido["estado"] != "FINALIZADO"),
        "desbloqueado_post_final": partido["estado"] == "FINALIZADO",
        "verificacion_publica": partido["estado"] == "FINALIZADO",
        "auditoria_coherencia": analisis.get("auditoria_coherencia", {}),
        "actualizado_en": firestore.SERVER_TIMESTAMP,
    }
    datos_completos = dict(
        datos_publicos,
        analisis=analisis,
        marcador_estimado=p.get("marcador_estimado", ""),
        justificacion_vip=p.get("justificacion_vip", ""),
        _auditoria_log=analisis.get("_auditoria_log", {}),
    )

    if es_vip and not gratis_prev:
        doc_ref.set(datos_publicos)
        db.collection("matches_vip").document(game_id).set(datos_completos)
        VIP_CACHE[game_id] = {k: v for k, v in datos_completos.items() if k != "actualizado_en"}
        log.info(f"👑 VIP {game_id} ({pm}% · {conf} | EV={edge_pct} | tipo={p.get('tipo_mercado')})")
    else:
        doc_ref.set(datos_completos)
        if es_vip_prev and not es_vip:
            db.collection("matches_vip").document(game_id).delete()
            VIP_CACHE.pop(game_id, None)
        log.info(f"💾 ABIERTO {game_id} ({pm}% · {conf} | EV={edge_pct})")

    PREV[game_id] = {
        k: v
        for k, v in (datos_publicos if (es_vip and not gratis_prev) else datos_completos).items()
        if k != "actualizado_en"
    }
    return True


def _indice_certeza(d):
    """
    v9.1: penaliza edge_pct < 0, score_confianza_datos < 50,
    desajuste_pick detectado y nivel_confianza == 'BAJA'.
    """
    prob = _safe_float(d.get("prob_max"), 0.0)
    edge = _safe_float(d.get("edge_pct"), 0.0)
    score_datos = _safe_float(d.get("score_confianza_datos"), 50.0)

    # v9.0: edge negativo -> excluir del top
    if edge < 0:
        return 0.01

    # v9.1: score de datos < 50 -> penalización fuerte
    penalty_score = -0.15 if score_datos < 50 else 0.0

    # v9.1: nivel_confianza BAJA -> excluir del top
    if (d.get("nivel_confianza") or "").upper() == "BAJA":
        return 0.02

    racha = 0.0
    u5 = ((d.get("analisis") or {}).get("seccion1_estadisticas") or {})
    forma_l = str(u5.get("local", {}).get("forma_reciente", "") or "")
    if forma_l.startswith(("G", "W")):
        racha = 1.0
    elif forma_l.startswith(("E", "D")):
        racha = 0.5

    sc_norm = score_datos / 100.0
    bonus_ev = min(0.05, edge / 200.0)

    desajuste = (d.get("auditoria_coherencia") or {}).get("desajuste_pick_detectado", False)
    penalty_desajuste = -0.05 if desajuste else 0.0

    return round(
        0.50 * (prob / 100.0)
        + 0.30 * racha
        + 0.20 * sc_norm
        + bonus_ev
        + penalty_desajuste
        + penalty_score,
        4,
    )


def construir_top5_picks(fecha):
    """
    v9.1: excluye picks con edge_pct < 0, nivel_confianza BAJA y score < 50.
    """
    docs_vip = [
        d.to_dict() or {}
        for d in db.collection("matches_vip").where(filter=FieldFilter("fecha", "==", fecha)).stream()
    ]
    docs_vip = [
        d for d in docs_vip
        if d.get("analisis")
        and _safe_float(d.get("prob_max"), 0.0) >= UMBRAL_VIP
        and _safe_float(d.get("edge_pct"), 0.0) >= 0
        and (d.get("confianza") or "").upper() != "BAJA"
        and _safe_float(d.get("score_confianza_datos"), 50.0) >= 50
    ]
    ordenados = sorted(docs_vip, key=_indice_certeza, reverse=True)[:MAX_TOP5_PICKS]

    top5_publico = []
    for idx, d in enumerate(ordenados):
        gid = d["game_id"]
        es_abierto = idx < MAX_GRATIS_POR_DIA
        pron = (d.get("analisis") or {}).get("seccion7_pronostico", {}) or {}
        pm = _safe_float(d.get("prob_max"), 0.0)
        conf = _etiqueta_confianza(pm)

        if es_abierto:
            extra = {
                "pick_gratis": True,
                "top5_orden": idx + 1,
                "top5_bloqueado": False,
                "analisis": d.get("analisis", {}),
                "marcador_estimado": d.get("marcador_estimado", ""),
                "cuota_mercado": d.get("cuota_mercado"),
                "cuota_mercado_estimada": d.get("cuota_mercado_estimada"),
                "edge_pct": d.get("edge_pct"),
                "tipo_mercado": d.get("tipo_mercado") or pron.get("tipo_mercado", ""),
                "justificacion_vip": d.get("justificacion_vip") or pron.get("justificacion_vip", ""),
            }
            db.collection("matches").document(gid).set(extra, merge=True)
            db.collection("matches_vip").document(gid).set({"pick_gratis": True, "top5_orden": idx + 1}, merge=True)
            PREV.setdefault(gid, {}).update(extra)
            top5_publico.append({
                "game_id": gid,
                "orden": idx + 1,
                "bloqueado": False,
                "sport": d.get("sport", ""),
                "league": d.get("league", ""),
                "home": d.get("home", ""),
                "away": d.get("away", ""),
                "hora": d.get("hora", ""),
                "prob_max": pm,
                "confianza": conf,
                "pick_recomendado": pron.get("pick_recomendado", ""),
                "mercado": pron.get("mercado", "Ganador"),
                "tipo_mercado": d.get("tipo_mercado") or pron.get("tipo_mercado", ""),
                "linea_mercado": pron.get("linea_mercado", ""),
                "cuota_mercado": d.get("cuota_mercado"),
                "cuota_mercado_estimada": d.get("cuota_mercado_estimada"),
                "edge_pct": d.get("edge_pct"),
                "stake_unidades": d.get("stake_unidades", 1),
            })
        else:
            db.collection("matches").document(gid).set({"top5_orden": idx + 1, "top5_bloqueado": True}, merge=True)
            PREV.setdefault(gid, {}).update({"top5_orden": idx + 1, "top5_bloqueado": True})
            top5_publico.append({
                "game_id": gid,
                "orden": idx + 1,
                "bloqueado": True,
                "sport": d.get("sport", ""),
                "league": d.get("league", ""),
                "home": d.get("home", ""),
                "away": d.get("away", ""),
                "hora": d.get("hora", ""),
                "prob_max": pm,
                "confianza": conf,
            })
    log.info(f"🏆 TOP 5 PICKS DEL DÍA {fecha}: {len([x for x in top5_publico if not x['bloqueado']])} abiertos / {len([x for x in top5_publico if x['bloqueado']])} VIP bloqueados")
    return top5_publico


def elegir_picks_gratis(fecha):
    return construir_top5_picks(fecha)


def construir_parlay(fecha):
    """
    v9.1: prioriza por confianza_ensemble=alta y edge_pct real.
    Excluye edge_pct < 0, nivel_confianza BAJA y score < 50.
    """
    docs = [
        d.to_dict() or {}
        for d in db.collection("matches_vip").where(filter=FieldFilter("fecha", "==", fecha)).stream()
    ]
    docs_validos = [
        d for d in docs
        if _safe_float(d.get("prob_max"), 0.0) >= UMBRAL_PARLAY
        and d.get("analisis")
        and _safe_float(d.get("edge_pct"), 0.0) >= 0
        and (d.get("confianza") or "").upper() != "BAJA"
        and _safe_float(d.get("score_confianza_datos"), 50.0) >= 50
    ]

    def _score_parlay(d):
        base = _indice_certeza(d)
        ce = (d.get("confianza_ensemble") or "").lower()
        bonus_ce = 0.05 if ce == "alta" else (0.02 if ce == "media" else 0.0)
        edge = _safe_float(d.get("edge_pct"), 0.0)
        bonus_edge = min(0.03, edge / 300.0)
        return base + bonus_ce + bonus_edge

    ordenados = sorted(docs_validos, key=_score_parlay, reverse=True)
    if len(ordenados) < 2:
        return None

    def deporte_key(d):
        liga = (d.get("league") or "").upper()
        if any(k in liga for k in ("CHAMPIONS", "PREMIER", "LIGA")):
            return "FUTBOL"
        if "NBA" in liga:
            return "NBA"
        if "MLB" in liga:
            return "MLB"
        if "LVBP" in liga or "VENEZUELA" in liga:
            return "LVBP"
        if "NHL" in liga:
            return "NHL"
        return d.get("sport", "OTRO")

    seleccionados, vistos = [], set()
    for dep in ("FUTBOL", "NBA", "MLB", "LVBP", "NHL"):
        cand = [d for d in ordenados if deporte_key(d) == dep and d["game_id"] not in vistos]
        if cand:
            seleccionados.append(cand[0])
            vistos.add(cand[0]["game_id"])
        if len(seleccionados) >= 5:
            break

    for d in ordenados:
        if len(seleccionados) >= 5:
            break
        if d["game_id"] not in vistos:
            seleccionados.append(d)
            vistos.add(d["game_id"])

    if len(seleccionados) < 2:
        return None

    patas, probs = [], []
    for d in seleccionados:
        pron = (d.get("analisis") or {}).get("seccion7_pronostico", {}) or {}
        prob_val = _safe_float(d.get("prob_max"), 0.0)
        patas.append({
            "game_id": d["game_id"],
            "sport": d.get("sport", ""),
            "league": d.get("league", ""),
            "home": d.get("home", ""),
            "away": d.get("away", ""),
            "mercado": pron.get("mercado") or "Ganador",
            "tipo_mercado": d.get("tipo_mercado") or pron.get("tipo_mercado", ""),
            "linea_mercado": pron.get("linea_mercado", ""),
            "pick": pron.get("pick_recomendado", ""),
            "prob": prob_val,
            "confianza": _etiqueta_confianza(prob_val),
            "confianza_ensemble": d.get("confianza_ensemble", "media"),
            "edge_pct": d.get("edge_pct"),
            "cuota_mercado": d.get("cuota_mercado"),
            "cuota_mercado_estimada": d.get("cuota_mercado_estimada"),
        })
        probs.append(prob_val)

    prob_media = round(sum(probs) / len(patas))
    prob_producto = 1.0
    for pr in probs:
        prob_producto *= (pr / 100.0)
    prob_producto_pct = round(prob_producto * 100, 1)

    parlay_doc = {
        "fecha": fecha,
        "patas": patas,
        "prob_combinada": prob_media,
        "prob_producto": prob_producto_pct,
    }
    db.collection("parlays_vip").document(fecha).set({
        **parlay_doc,
        "creado_en": firestore.SERVER_TIMESTAMP,
    })
    log.info(f"🎰 COMBINADA DEL DÍA {fecha}: {len(patas)} patas (prom {prob_media}%, prod {prob_producto_pct}%)")
    return parlay_doc


def calcular_tendencia_7d():
    """
    v9.1: si n < 3, se hace shrink hacia 50% para no inflar tendencia con
    días de pocos partidos finalizados.
    """
    try:
        hoy = datetime.now(VZLA).date()
        fechas = [(hoy - timedelta(days=6 - i)).strftime("%Y-%m-%d") for i in range(7)]
        stats = {f: {"aciertos": 0, "total": 0} for f in fechas}

        for col in ("historial", "matches"):
            try:
                docs = db.collection(col).where(filter=FieldFilter("fecha", "in", fechas)).stream()
                vistos = set()
                for d in docs:
                    m = d.to_dict() or {}
                    gid = m.get("game_id") or d.id
                    if gid in vistos:
                        continue
                    vistos.add(gid)
                    f = str(m.get("fecha", ""))[:10]
                    res = m.get("resultado_ia", "")
                    if f in stats and res in ("ACIERTO", "FALLO"):
                        stats[f]["total"] += 1
                        if res == "ACIERTO":
                            stats[f]["aciertos"] += 1
            except Exception:
                pass

        result = []
        for f in fechas:
            total = stats[f]["total"]
            aciertos = stats[f]["aciertos"]
            if total == 0:
                pct = 0
            elif total < 3:
                pct = min(84, int(round(((aciertos + 0.5) / (total + 1)) * 100)))
            else:
                pct = min(84, int(round(100.0 * aciertos / total)))
            result.append({
                "fecha": f"{f[8:10]}/{f[5:7]}",
                "pct": pct,
                "n": total,
            })
        return result
    except Exception:
        return []


def registrar_lecciones_fallos():
    por_liga = {}
    for gid, m in PREV.items():
        if m.get("estado") != "FINALIZADO" or m.get("resultado_ia") != "FALLO":
            continue
        if m.get("leccion_registrada") or m.get("leccion_hecha"):
            continue
        liga = m.get("league") or ""
        if not liga:
            continue
        tipo = m.get("acierto_tipo") or "GANADOR"
        tipo_mercado = m.get("tipo_mercado") or ""
        pm = int(_safe_float(m.get("prob_max"), 0.0))
        marcador = f"{m.get('goles_local', '-')}-{m.get('goles_visitante', '-')}"
        if tipo == "TOTALES":
            regla = f"En {liga}, exigir mayor margen estadístico en líneas de Totales ({tipo_mercado or 'OVER/UNDER'}) tras desvío ({m.get('home')} vs {m.get('away')} {marcador})."
        elif tipo == "AMBOS_ANOTAN":
            regla = f"En {liga}, ponderar más el promedio defensivo reciente antes de proyectar Ambos Anotan ({tipo_mercado or 'BTTS'}) ({marcador})."
        elif tipo == "HANDICAP":
            regla = f"En {liga}, revisar el spread/runline ({tipo_mercado or 'RL/SPREAD'}) tras fallo ({m.get('home')} {marcador} {m.get('away')})."
        elif pm >= 70:
            regla = f"En {liga}, moderar probabilidades >70% en mercado {tipo_mercado or 'Ganador'} cuando haya varianza en marcador ({m.get('home')} {marcador} {m.get('away')})."
        else:
            regla = f"En {liga}, ajustar peso de localía y forma reciente tras fallo en {tipo_mercado or 'Ganador'} ({m.get('home')} {marcador} {m.get('away')})."
        por_liga.setdefault(liga, []).append((gid, regla))

    for liga, items in por_liga.items():
        doc_id = re.sub(r"[^A-Za-z0-9_.-]", "-", str(liga))[:100]
        ref = db.collection("lecciones_liga").document(doc_id)
        snap = ref.get()
        actuales = list((snap.to_dict() or {}).get("lecciones", [])) if snap.exists else []
        flags = {"leccion_registrada": True, "leccion_hecha": True}
        for gid, regla in items:
            if regla not in actuales:
                actuales.append(regla)
            db.collection("matches").document(gid).set(flags, merge=True)
            PREV.setdefault(gid, {}).update(flags)
        ref.set({"liga": liga, "lecciones": actuales[-8:], "actualizado_en": firestore.SERVER_TIMESTAMP}, merge=True)
        LECC[liga] = actuales[-8:]
        log.info(f"🧠 Lecciones actualizadas para {liga} ({len(items)} fallo(s))")


def archivar_finalizados():
    """
    v9.0: copia campos extendidos a historial (tipo_mercado enum, edge_pct,
    justificacion_vip, cuota_mercado_estimada, prob_implicita,
    confianza_ensemble, score_confianza_datos).
    """
    n = 0
    for gid, m in list(PREV.items()):
        if m.get("estado") != "FINALIZADO" or m.get("archivado"):
            continue
        vp = VIP_CACHE.get(gid) or {}
        pick = str(((m.get("analisis") or {}).get("seccion7_pronostico") or {}).get("pick_recomendado", ""))[:160]
        if not pick and m.get("es_vip"):
            if not vp:
                try:
                    vip_snap = db.collection("matches_vip").document(gid).get()
                    if vip_snap.exists:
                        vp = vip_snap.to_dict() or {}
                        VIP_CACHE[gid] = vp
                except Exception:
                    pass
            pick = str(((vp.get("analisis") or {}).get("seccion7_pronostico") or {}).get("pick_recomendado", ""))[:160]

        pron = ((m.get("analisis") or {}).get("seccion7_pronostico") or {})
        pron_vp = ((vp.get("analisis") or {}).get("seccion7_pronostico") or {})
        just_vip = (m.get("justificacion_vip") or pron.get("justificacion_vip")
                    or vp.get("justificacion_vip") or pron_vp.get("justificacion_vip") or "")[:400]
        tipo_mercado = m.get("tipo_mercado") or pron.get("tipo_mercado") or vp.get("tipo_mercado") or pron_vp.get("tipo_mercado") or ""
        edge_pct = m.get("edge_pct")
        if edge_pct is None:
            edge_pct = vp.get("edge_pct") or pron.get("edge_pct") or pron_vp.get("edge_pct")
        cuota_est = m.get("cuota_mercado_estimada") or vp.get("cuota_mercado_estimada") or pron.get("cuota_mercado_estimada")
        prob_imp = m.get("prob_implicita") or vp.get("prob_implicita") or pron.get("prob_implicita")
        ce = m.get("confianza_ensemble") or vp.get("confianza_ensemble") or pron.get("confianza_ensemble", "media")
        sc = m.get("score_confianza_datos") or vp.get("score_confianza_datos") or pron.get("score_confianza_datos", 0)

        db.collection("historial").document(gid).set({
            "game_id": gid,
            "fecha": m.get("fecha", ""),
            "sport": m.get("sport", ""),
            "league": m.get("league", ""),
            "home": m.get("home", ""),
            "away": m.get("away", ""),
            "escudo_local": m.get("escudo_local", ""),
            "escudo_visitante": m.get("escudo_visitante", ""),
            "goles_local": m.get("goles_local", "-"),
            "goles_visitante": m.get("goles_visitante", "-"),
            "estado": "FINALIZADO",
            "hora": m.get("hora", ""),
            "prob_local": m.get("prob_local", 0),
            "prob_empate": m.get("prob_empate", 0),
            "prob_visitante": m.get("prob_visitante", 0),
            "prob_max": m.get("prob_max", 0),
            "confianza": _etiqueta_confianza(m.get("prob_max", 0)),
            "confianza_ensemble": ce,
            "es_vip": bool(m.get("es_vip")),
            "pick": pick,
            "tipo_mercado": tipo_mercado,
            "edge_pct": edge_pct,
            "cuota_mercado_estimada": cuota_est,
            "prob_implicita": prob_imp,
            "score_confianza_datos": sc,
            "justificacion_vip": just_vip,
            "resultado_ia": m.get("resultado_ia", ""),
            "acierto_tipo": m.get("acierto_tipo", "GANADOR"),
            "desbloqueado_post_final": True,
            "verificacion_publica": True,
            "es_vip_bloqueado": False,
        }, merge=True)

        if m.get("es_vip") and not m.get("pick_gratis") and m.get("resultado_ia") in ("ACIERTO", "FALLO"):
            pron_full = ((vp.get("analisis") or m.get("analisis") or {}).get("seccion7_pronostico") or {})
            _sincronizar_historial_vip_doc(
                gid, {**m, **vp}, m.get("resultado_ia", ""),
                pick_prev=pick,
                mercado_prev=pron_full.get("mercado", ""),
                linea_prev=pron_full.get("linea_mercado", ""),
                tipo_mercado_prev=pron_full.get("tipo_mercado", tipo_mercado),
                pron_full=pron_full,
            )

        db.collection("matches").document(gid).set({"archivado": True}, merge=True)
        m["archivado"] = True
        n += 1
    if n:
        log.info(f"🗂️ Archivados en historial: {n}")


def podar_antiguos():
    limite = (datetime.now(VZLA) - timedelta(days=8)).strftime("%Y-%m-%d")
    for col in ("matches", "matches_vip", "parlays_vip"):
        for d in db.collection(col).where(filter=FieldFilter("fecha", "<", limite)).stream():
            d.reference.delete()
    log.info(f"🧹 Poda anterior a {limite}. El historial se conserva.")


def escribir_snapshots(combinadas_por_fecha=None, top5_por_fecha=None):
    hoy = datetime.now(VZLA)
    combinadas_por_fecha = combinadas_por_fecha or {}
    top5_por_fecha = top5_por_fecha or {}
    for o in (-1, 0, 1):
        f = (hoy + timedelta(days=o)).strftime("%Y-%m-%d")
        lista = []
        for gid, m in PREV.items():
            if m.get("fecha") != f:
                continue
            x = {k: v for k, v in m.items() if k != "actualizado_en"}
            x["id"] = gid
            if not x.get("confianza") and _safe_float(x.get("prob_max"), 0.0) > 0:
                x["confianza"] = _etiqueta_confianza(x.get("prob_max", 0))
            lista.append(x)
        if not lista:
            try:
                for d in db.collection("matches").where(filter=FieldFilter("fecha", "==", f)).stream():
                    doc_dict = d.to_dict() or {}
                    doc_dict.pop("actualizado_en", None)
                    doc_dict["id"] = d.id
                    lista.append(doc_dict)
            except Exception as ex:
                log.warning(f"⚠️ Fallback snapshot {f}: {_censurar_secretos(ex)}")
        for quitar in (None, "analisis_publico", "analisis"):
            if quitar:
                for x in lista:
                    x.pop(quitar, None)
            if len(json.dumps(lista, ensure_ascii=False, default=str)) < 900000:
                break
        payload_snap = {
            "fecha": f,
            "n": len(lista),
            "partidos": lista,
            "actualizado": datetime.now(timezone.utc).isoformat(),
        }
        if top5_por_fecha.get(f):
            payload_snap["top5_picks"] = top5_por_fecha[f]
        if combinadas_por_fecha.get(f):
            payload_snap["combinada_dia"] = {
                "fecha": f,
                "prob_promedio": combinadas_por_fecha[f].get("prob_combinada", 0),
                "prob_producto": combinadas_por_fecha[f].get("prob_producto", 0),
                "jugadas": [
                    {
                        "game_id": p.get("game_id", ""),
                        "partido": f"{p.get('home', '')} vs {p.get('away', '')}",
                        "mercado": p.get("pick") or p.get("mercado", ""),
                        "tipo_mercado": p.get("tipo_mercado", ""),
                        "linea_mercado": p.get("linea_mercado", ""),
                        "prob": p.get("prob", 0),
                        "confianza": p.get("confianza", _etiqueta_confianza(p.get("prob", 0))),
                        "confianza_ensemble": p.get("confianza_ensemble", "media"),
                        "edge_pct": p.get("edge_pct"),
                    }
                    for p in combinadas_por_fecha[f].get("patas", [])
                ],
            }
        db.collection("snapshots").document(f).set(payload_snap)
    try:
        db.collection("snapshots").document("tendencia_7d").set({
            "historial": calcular_tendencia_7d(),
            "actualizado": datetime.now(timezone.utc).isoformat(),
        })
    except Exception as ex:
        log.warning(f"⚠️ Snapshot tendencia_7d: {_censurar_secretos(ex)}")
    log.info("📸 Snapshots escritos")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--modo", choices=["full", "vivo"], default="full")
    args = parser.parse_args()
    if args.modo == "full" and client is None and not GROQ_API_KEY:
        raise RuntimeError("Falta GEMINI_API_KEY en variables de entorno para --modo full")
    log.info(f"🚀 KromoScore v9.1 · modo={args.modo}")

    def _handle_sigterm(signum, frame):
        log.warning(f"⚠️ Señal {signum} recibida; cerrando SESSION y saliendo")
        try:
            SESSION.close()
        except Exception:
            pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        partidos = obtener_partidos()
        if not partidos:
            log.error("Sin eventos: abortando para NO publicar datos vacíos")
            sys.exit(1)
        cargar_previos()
        exitos, fallos, llamadas_ia = 0, 0, 0
        for p in partidos:
            if CUOTA_AGOTADA and not p.get("solo_marcador") and p.get("game_id") not in PREV:
                continue
            try:
                uso_ia = procesar_y_guardar(p, args.modo)
                exitos += 1
                if uso_ia:
                    llamadas_ia += 1
                    if PAUSA_ENTRE_IA > 0:
                        time.sleep(PAUSA_ENTRE_IA)
            except CuotaGeminiAgotada:
                fallos += 1
            except Exception as e:
                log.error(f"❌ Falló {p['game_id']}: {_censurar_secretos(e)}")
                fallos += 1
                if not p.get("solo_marcador") and not CUOTA_AGOTADA and PAUSA_ENTRE_IA > 0:
                    time.sleep(PAUSA_ENTRE_IA)

        combinadas, top5 = {}, {}
        if args.modo == "full":
            ahora_vzla = datetime.now(VZLA)
            hoy = ahora_vzla.strftime("%Y-%m-%d")
            for nombre, fn in (
                ("top5_picks", lambda: top5.update({hoy: construir_top5_picks(hoy)})),
                ("combinada", lambda: combinadas.update({hoy: construir_parlay(hoy)})),
                ("lecciones", registrar_lecciones_fallos),
                ("archivo", archivar_finalizados),
            ):
                try:
                    fn()
                except Exception as e:
                    log.error(f"⚠️ Post-proceso {nombre}: {_censurar_secretos(e)}")
            if 2 <= ahora_vzla.hour <= 4:
                try:
                    podar_antiguos()
                except Exception as e:
                    log.error(f"⚠️ Post-proceso poda: {_censurar_secretos(e)}")
        else:
            try:
                registrar_lecciones_fallos()
                archivar_finalizados()
            except Exception as e:
                log.error(f"⚠️ Archivo/lecciones: {_censurar_secretos(e)}")
        try:
            escribir_snapshots(combinadas, top5)
        except Exception as e:
            log.error(f"⚠️ Snapshots: {_censurar_secretos(e)}")
        log.info(f"🏁 FIN | Procesados: {exitos} | Llamadas IA: {llamadas_ia} | Fallos: {fallos}")
    except KeyboardInterrupt:
        log.warning("⚠️ Interrumpido por el usuario")
        raise
    except Exception as ex:
        log.error(f"❌ Error no controlado: {_censurar_secretos(ex)}")
        raise
    finally:
        try:
            SESSION.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()




