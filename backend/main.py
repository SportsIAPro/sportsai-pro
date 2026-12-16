"""
KromoScore · backend/main.py · v7.5 (Limpio, Indentado y 100% Sincronizado con Web)
- Indentación Python verificada y estructura modular ordenada.
- URLs completas y válidas para ESPN, TheOddsAPI y API-Sports MLB.
- Cobertura multi-deporte equilibrada (round-robin por liga) respetando límites RPM.
- Calificación exacta (`evaluar_acierto`) en GANAR, OVER, UNDER, RL, SPREAD y BTTS.
- Blindaje VIP estricto en `matches` y `snapshots` públicos.
"""
import os
import re
import sys
import json
import time
import logging
import argparse
from datetime import datetime, timezone, timedelta

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import firebase_admin
from firebase_admin import credentials, firestore
from google import genai
from google.genai import types

BASE_DIR = os.path.dirname(os.path.realpath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import prompts
import fuentes

# ==============================================================================
# 1. CONFIGURACIÓN Y CONSTANTES
# ==============================================================================
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("main")

SCHEMA_VERSION = 7
MODELO_IA = (os.environ.get("MODELO_IA") or "gemini-3.5-flash-lite").strip()
VZLA = timezone(timedelta(hours=-4))

MAX_PARTIDOS_IA = int(os.environ.get("MAX_PARTIDOS_IA", "20"))
SOLO_HOY_IA = (os.environ.get("SOLO_HOY_IA", "1").strip() == "1")
MAX_REINTENTOS = int(os.environ.get("MAX_REINTENTOS", "2"))
PAUSA_ENTRE_IA = float(os.environ.get("PAUSA_ENTRE_IA", "5.2"))
MAX_GRATIS_POR_DIA = int(os.environ.get("MAX_GRATIS_POR_DIA", "2"))
UMBRAL_GRATIS = float(os.environ.get("UMBRAL_GRATIS", "70"))
UMBRAL_VIP = float(os.environ.get("UMBRAL_VIP", "68"))
UMBRAL_PARLAY = float(os.environ.get("UMBRAL_PARLAY", "68"))

ODDS_API_KEY = (os.environ.get("ODDS_API_KEY") or "").strip()
APISPORTS_KEY = (os.environ.get("APISPORTS_KEY") or "").strip()
MAX_ENRIQUECIMIENTO_TOP = int(os.environ.get("MAX_ENRIQUECIMIENTO_TOP", "12"))

PRIORIDAD_LIGAS = {
    "LVBP": 1,
    "MLB": 2,
    "NBA": 3,
    "Champions League": 4,
    "Premier League": 5,
    "La Liga": 6,
    "Serie A": 7,
    "NHL": 8,
    "NFL": 9,
}

ESPN_LIGAS = {
    "MLB": "baseball/mlb",
    "NHL": "hockey/nhl",
    "NBA": "basketball/nba",
    "NFL": "football/nfl",
    "Champions League": "soccer/uefa.champions",
    "Premier League": "soccer/eng.1",
    "La Liga": "soccer/esp.1",
    "Serie A": "soccer/ita.1",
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

ODDS_SPORTS_MAP = {
    "MLB": "baseball_mlb",
    "NHL": "icehockey_nhl",
    "NBA": "basketball_nba",
    "NFL": "americanfootball_nfl",
    "Champions League": "soccer_uefa_champs_league",
    "Premier League": "soccer_epl",
    "La Liga": "soccer_spain_la_liga",
    "Serie A": "soccer_italy_serie_a",
}

TIPOS_MERCADO_VALIDOS = {"GANAR", "OVER", "UNDER", "RL", "SPREAD", "BTTS"}
ESPN_BASE = "[https://site.api.espn.com/apis/site/v2/sports/](https://site.api.espn.com/apis/site/v2/sports/)"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# ==============================================================================
# 2. INICIALIZACIÓN DE HTTP, FIREBASE Y GEMINI
# ==============================================================================
SESSION = requests.Session()
SESSION.headers.update(HEADERS)
_retry = Retry(total=2, backoff_factor=0.6, status_forcelist=(500, 502, 503, 504))
SESSION.mount("https://", HTTPAdapter(max_retries=_retry))

raw_creds = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
if not raw_creds:
    raise RuntimeError("Falta FIREBASE_CREDENTIALS_JSON en variables de entorno")

info = json.loads(raw_creds)
if isinstance(info.get("private_key"), str):
    info["private_key"] = info["private_key"].replace("\\n", "\n")
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(info))
db = firestore.client()
log.info("✅ Conectado a Firebase")

api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
if not api_key:
    raise RuntimeError("Falta GEMINI_API_KEY en variables de entorno")

client = genai.Client(api_key=api_key)
log.info(f"✅ Conectado a Gemini IA (modelo={MODELO_IA}, max_ia={MAX_PARTIDOS_IA}, solo_hoy={SOLO_HOY_IA})")

LESIONES_CACHE = {}
SCHEDULE_CACHE = {}
ODDS_CACHE = {}
APISPORTS_CACHE = {}
PREV = {}
VIP_CACHE = {}
LECC = {}
CUOTA_AGOTADA = False


class CuotaGeminiAgotada(Exception):
    pass


# ==============================================================================
# 3. UTILIDADES GENERALES Y EVALUACIÓN DE ACIERTOS
# ==============================================================================
def _censurar_secretos(texto):
    msg = str(texto or "")
    for secreto in (ODDS_API_KEY, APISPORTS_KEY, api_key):
        if secreto:
            msg = msg.replace(secreto, "***")
    return msg


def _es_error_429(err):
    txt = str(err).upper()
    return "429" in txt or "RESOURCE_EXHAUSTED" in txt or "QUOTA" in txt


def _es_futbol(deporte, liga=""):
    sp = (deporte or "").upper().strip()
    if sp in ("MLB", "LVBP", "NBA", "NHL", "NFL", "BÉISBOL", "BEISBOL", "BÁSQUET", "BASQUET", "HOCKEY"):
        return False
    txt = f"{sp} {liga or ''}".upper()
    return any(
        k in txt
        for k in (
            "FÚTBOL", "FUTBOL", "SOCCER", "CHAMPIONS", "LIBERTADORES",
            "PREMIER", "LA LIGA", "SERIE A", "BUNDESLIGA", "LIGUE 1", "LIGA MX", "MLS",
        )
    )


def _familia_deporte(sport, league=""):
    s = f"{sport or ''} {league or ''}".upper()
    if any(k in s for k in ("FÚTBOL", "FUTBOL", "SOCCER", "CHAMPIONS", "PREMIER", "LA LIGA", "SERIE A", "BUNDESLIGA", "LIGUE 1")):
        return "FÚTBOL"
    if "NBA" in s or "BÁSQUET" in s or "BASQUET" in s:
        return "NBA"
    if "LVBP" in s:
        return "LVBP"
    if "MLB" in s or "BÉISBOL" in s or "BASEBALL" in s:
        return "MLB"
    if "NHL" in s or "HOCKEY" in s:
        return "NHL"
    if "NFL" in s:
        return "NFL"
    return (sport or "OTROS").upper()


def mapear_estado(status_obj):
    state = (status_obj or {}).get("type", {}).get("state", "pre")
    reloj = (status_obj or {}).get("displayClock", "")
    detalle = (status_obj or {}).get("type", {}).get("shortDetail", "")
    if state == "in":
        return "EN VIVO", (reloj or detalle or "EN VIVO")
    if state == "post":
        return "FINALIZADO", "FIN"
    return "PROGRAMADO", ""


def semaforo(pm):
    return "VERDE" if pm >= 75 else ("AMBAR" if pm >= 60 else "GRIS")


def evaluar_acierto(prob_l, prob_v, prob_e, goles_l, goles_v, estado, pick_txt="", mercado="", home="", away=""):
    """Evalúa acierto real en GANAR (1X2), OVER, UNDER, RL (-1.5), SPREAD/HANDICAP y BTTS."""
    if estado != "FINALIZADO":
        return "", "GANAR"
    try:
        gl, gv = int(goles_l), int(goles_v)
    except (ValueError, TypeError):
        return "", "GANAR"

    m_up = (mercado or "").upper().strip()
    p_low = (pick_txt or "").lower().strip()
    total_real = gl + gv

    # 1. OVER / UNDER (Totales)
    if m_up in ("OVER", "UNDER", "TOTALES") or any(k in p_low for k in ("over ", "under ", "más de", "mas de", "menos de", "alta ", "baja ")):
        num_m = re.search(r"(\d+(?:\.\d+)?)", p_low)
        if num_m:
            linea = float(num_m.group(1))
            if m_up == "OVER" or any(k in p_low for k in ("over", "más de", "mas de", "alta")):
                return ("ACIERTO" if total_real > linea else "FALLO"), "OVER"
            if m_up == "UNDER" or any(k in p_low for k in ("under", "menos de", "baja")):
                return ("ACIERTO" if total_real < linea else "FALLO"), "UNDER"

    # 2. BTTS (Ambos Anotan)
    if m_up in ("BTTS", "AMBOS ANOTAN") or "btts" in p_low or "ambos anotan" in p_low:
        ambos = gl > 0 and gv > 0
        if "no" in p_low:
            return ("ACIERTO" if not ambos else "FALLO"), "BTTS"
        return ("ACIERTO" if ambos else "FALLO"), "BTTS"

    # 3. RL / PL / SPREAD / HANDICAP
    if m_up in ("RL", "SPREAD", "HANDICAP") or any(k in p_low for k in ("rl", "runline", "puckline", "pl ", "spread", "hándicap", "handicap")):
        sp_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*$", p_low) or re.search(r"([+-]\d+(?:\.\d+)?)", p_low)
        if sp_m:
            handicap = float(sp_m.group(1))
            if handicap > 0 and "+" not in sp_m.group(1) and ("rl" in p_low or "pl" in p_low):
                handicap = -handicap
            h_low = (home or "").lower()
            a_low = (away or "").lower()
            h_tok = h_low.split()[-1] if h_low else ""
            a_tok = a_low.split()[-1] if a_low else ""
            apuesta_visita = False
            if a_low and a_low in p_low:
                apuesta_visita = True
            elif h_low and h_low in p_low:
                apuesta_visita = False
            elif a_tok and len(a_tok) >= 3 and a_tok in p_low and not (h_tok and h_tok in p_low):
                apuesta_visita = True
            elif h_tok and len(h_tok) >= 3 and h_tok in p_low:
                apuesta_visita = False
            else:
                apuesta_visita = prob_v > prob_l

            dif_ajustada = ((gv - gl) + handicap) if apuesta_visita else ((gl - gv) + handicap)
            tipo_etq = "RL" if (m_up == "RL" or "rl" in p_low or "pl" in p_low) else "SPREAD"
            if dif_ajustada > 0:
                return "ACIERTO", tipo_etq
            if dif_ajustada < 0:
                return "FALLO", tipo_etq
            return "", tipo_etq

    # 4. GANAR (Moneyline / 1X2)
    pm = max(prob_l, prob_v, prob_e)
    if pm <= 0:
        return "", "GANAR"
    if prob_l == pm and gl > gv:
        return "ACIERTO", "GANAR"
    if prob_v == pm and gv > gl:
        return "ACIERTO", "GANAR"
    if prob_e == pm and gl == gv:
        return "ACIERTO", "GANAR"
    return "FALLO", "GANAR"


# ==============================================================================
# 4. EXTRACCIÓN DE DATOS DEPORTIVOS (ESPN, ODDS API, API-SPORTS, LVBP)
# ==============================================================================
def _schedule_finalizados_espn(ruta, team_id):
    clave = f"{ruta}:{team_id}"
    if clave in SCHEDULE_CACHE:
        return SCHEDULE_CACHE[clave]
    finalizados = []
    if team_id:
        try:
            resp = SESSION.get(f"{ESPN_BASE}{ruta}/teams/{team_id}/schedule", timeout=12)
            if resp.ok:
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
    return ultimos_5, h2h[-5:]


def _extraer_promedios_stats(c, ultimos_5):
    promedios = {
        "a_favor_prom": None,
        "en_contra_prom": None,
        "stats_destacadas": {},
    }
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

        if incluir_historial and ruta and team_id:
            ultimos_5, h2h = _ultimos_5_y_h2h_espn(ruta, team_id, rival_id=rival_id, rival_nombre=rival_nombre)
        else:
            ultimos_5, h2h = [], []

        promedios = _extraer_promedios_stats(c, ultimos_5)
        forma = "".join(x["res"] for x in ultimos_5) or (c.get("form") or "")

        lideres = []
        for cat in c.get("leaders", [])[:4]:
            for l in cat.get("leaders", [])[:1]:
                lideres.append(
                    f'{cat.get("displayName", "")}: {l.get("athlete", {}).get("displayName", "")} {l.get("displayValue", "")}'
                )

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
    if ruta in LESIONES_CACHE:
        return LESIONES_CACHE[ruta]
    mapa = {}
    try:
        resp = SESSION.get(f"{ESPN_BASE}{ruta}/injuries", timeout=15)
        if resp.ok:
            data = resp.json()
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
    except Exception as ex:
        log.warning(f"⚠️ Lesiones no disponibles {ruta}: {_censurar_secretos(ex)}")
    LESIONES_CACHE[ruta] = mapa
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
        r = SESSION.get(
            f"[https://api.the-odds-api.com/v4/sports/](https://api.the-odds-api.com/v4/sports/){sport_key}/odds",
            params={"apiKey": ODDS_API_KEY, "regions": "us", "markets": "h2h,spreads,totals", "oddsFormat": "american"},
            timeout=12,
        )
        if r.ok:
            data = r.json() or []
            ODDS_CACHE[sport_key] = data
            return data
        log.warning(f"⚠️ The Odds API respondió {r.status_code} para {liga}")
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
        r = SESSION.get(
            "[https://v1.baseball.api-sports.io/games](https://v1.baseball.api-sports.io/games)",
            headers={"x-apisports-key": APISPORTS_KEY},
            params={"date": fecha_str},
            timeout=12,
        )
        if r.ok:
            data = (r.json() or {}).get("response") or []
            APISPORTS_CACHE[fecha_str] = data
            return data
    except Exception as ex:
        log.warning(f"⚠️ API-Sports MLB no disponible ({fecha_str}): {_censurar_secretos(ex)}")
    APISPORTS_CACHE[fecha_str] = []
    return []


def _seleccionar_equilibrado_por_liga(candidatos, limite):
    """Reparto round-robin por liga para garantizar cobertura multi-deporte."""
    if len(candidatos) <= limite:
        return candidatos
    buckets = {}
    for p in candidatos:
        lg = p.get("league") or p.get("sport") or "Otros"
        buckets.setdefault(lg, []).append(p)
    ligas_ordenadas = sorted(buckets.keys(), key=lambda lg: PRIORIDAD_LIGAS.get(lg, 99))
    seleccionados, idx = [], 0
    while len(seleccionados) < limite:
        agregado = False
        for lg in ligas_ordenadas:
            if idx < len(buckets[lg]):
                seleccionados.append(buckets[lg][idx])
                agregado = True
                if len(seleccionados) >= limite:
                    break
        if not agregado:
            break
        idx += 1
    return seleccionados


def _enriquecer_top_partidos(partidos):
    """Enriquece y asigna cupos IA equilibrados entre todos los deportes."""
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
    seleccion_top = _seleccionar_equilibrado_por_liga(candidatos_ordenados, MAX_PARTIDOS_IA)
    top_ids = {p["game_id"] for p in seleccion_top}
    enriquecer_ids = {p["game_id"] for p in seleccion_top[:MAX_ENRIQUECIMIENTO_TOP]}

    degradados = 0
    for p in partidos:
        if not p.get("solo_marcador") and p.get("estado") != "FINALIZADO" and p["game_id"] not in top_ids:
            p["solo_marcador"] = True
            degradados += 1
    if degradados:
        log.info(f"🎯 Top {MAX_PARTIDOS_IA} IA equilibrado aplicado ({degradados} eventos extra pasan a solo marcador)")

    for p in seleccion_top[:MAX_ENRIQUECIMIENTO_TOP]:
        if p["game_id"] not in enriquecer_ids:
            continue
        liga = p.get("league", "")

        if ODDS_API_KEY and liga in ODDS_SPORTS_MAP:
            eventos_odds = _consultar_odds_api_liga(liga)
            h_low = (p["home"]["nombre"] or "").lower()
            a_low = (p["away"]["nombre"] or "").lower()
            for ev in eventos_odds:
                eh = (ev.get("home_team") or "").lower()
                ea = (ev.get("away_team") or "").lower()
                if (h_low and h_low in eh) or (a_low and a_low in ea):
                    bm = (ev.get("bookmakers") or [{}])[0]
                    mercados = {}
                    for m in bm.get("markets") or []:
                        mercados[m.get("key", "")] = m.get("outcomes", [])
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
                h_last = (p["home"]["nombre"] or "").lower().split()[-1]
                a_last = (p["away"]["nombre"] or "").lower().split()[-1]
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

    return partidos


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
                resp = SESSION.get(f"{ESPN_BASE}{ruta}/scoreboard?dates={fecha_espn}", timeout=15)
                if not resp.ok:
                    log.warning(f"⚠️ HTTP {resp.status_code} en {nombre_liga} ({fecha_consulta})")
                    continue
                data = resp.json()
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
            for lv in fuentes.obtener("LVBP", fecha_consulta):
                if lv["game_id"] in vistos:
                    continue
                vistos.add(lv["game_id"])
                if SOLO_HOY_IA and lv.get("fecha") != hoy_str:
                    lv["solo_marcador"] = True
                partidos.append(lv)
        except Exception as ex:
            log.warning(f"⚠️ LVBP no disponible: {_censurar_secretos(ex)}")

    partidos = _enriquecer_top_partidos(partidos)
    log.info(f"📊 Total eventos procesados: {len(partidos)}")
    return partidos


# ==============================================================================
# 5. MOTOR IA GEMINI, PARSEO Y VALIDACIÓN
# ==============================================================================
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


def _normalizar_tipo_mercado(valor, pick_txt=""):
    txt = str(valor or "").strip().upper()
    if txt in TIPOS_MERCADO_VALIDOS:
        return txt
    comb = f"{txt} {str(pick_txt or '').upper()}"
    if any(k in comb for k in ("OVER", "MÁS DE", "MAS DE", "ALTA")):
        return "OVER"
    if any(k in comb for k in ("UNDER", "MENOS DE", "BAJA")):
        return "UNDER"
    if any(k in comb for k in ("RL", "RUNLINE", "PUCKLINE", "PL -", "PL +")):
        return "RL"
    if any(k in comb for k in ("SPREAD", "HANDICAP", "HÁNDICAP")):
        return "SPREAD"
    if any(k in comb for k in ("BTTS", "AMBOS ANOTAN")):
        return "BTTS"
    return "GANAR"


def normalizar_probabilidades(pl, pv, pe, deporte, liga=""):
    con_empate = _es_futbol(deporte, liga)
    if not con_empate:
        pe = 0.0
    vals = [max(0.0, float(pl or 0)), max(0.0, float(pv or 0)), max(0.0, float(pe or 0))]
    total = sum(vals)
    if total <= 0:
        raise ValueError("Probabilidades en cero")
    esc = [v * 100.0 / total for v in vals]
    for i in range(3):
        if esc[i] > 84.0:
            exceso = esc[i] - 84.0
            esc[i] = 84.0
            for j in range(3):
                if j != i:
                    esc[j] += exceso / 2.0
    base = [int(v) for v in esc]
    resto = 100 - sum(base)
    orden = sorted(range(3), key=lambda i: esc[i] - base[i], reverse=True)
    for k in range(resto):
        base[orden[k % 3]] += 1
    for i in range(3):
        if base[i] > 84:
            base[i] -= 1
            j = min((k for k in range(3) if k != i), key=lambda k: base[k])
            base[j] += 1
    if not con_empate:
        base[2] = 0
        base[1] = 100 - base[0]
    return base[0], base[1], base[2]


def validar_y_normalizar(a, deporte, liga=""):
    if not isinstance(a, dict):
        raise ValueError("Análisis no es un objeto JSON")
    a = limpiar_insuficientes(a)
    for clave, defecto in [
        ("cadena_razonamiento_quant", ""),
        ("seccion1_estadisticas", {"local": {}, "visitante": {}}),
        ("seccion2_bajas", {"confirmados_local": [], "confirmados_visitante": [], "ausencias": [], "analisis_banca_y_rotacion": ""}),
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

    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    pl, pv, pe = normalizar_probabilidades(
        num(p.get("prob_local")),
        num(p.get("prob_visitante")),
        num(p.get("prob_empate")),
        deporte,
        liga,
    )
    p["prob_local"], p["prob_visitante"], p["prob_empate"] = pl, pv, pe
    pm = max(pl, pv, pe)

    conf_ia = str(p.get("nivel_confianza", "")).strip().upper()
    if pm < 55:
        p["nivel_confianza"] = "BAJA"
    elif pm < 68:
        p["nivel_confianza"] = "MEDIA"
    else:
        p["nivel_confianza"] = "MEDIA" if conf_ia == "MEDIA" else "ALTA"

    pick_rec = str(p.get("pick_recomendado", "")).strip()
    if not pick_rec:
        raise ValueError("Falta pick_recomendado")

    tipo_mkt = _normalizar_tipo_mercado(p.get("tipo_mercado") or p.get("mercado"), pick_rec)
    p["tipo_mercado"] = tipo_mkt
    p["mercado"] = tipo_mkt

    edge_raw = num(p.get("edge_pct"))
    if edge_raw <= 0:
        edge_raw = round(max(2.1, (pm - 55) * 0.35), 1)
    p["edge_pct"] = min(14.5, round(edge_raw, 1))

    a["seccion7_pronostico"] = p
    return a


def texto_lecciones(liga):
    if liga not in LECC:
        try:
            snap = db.collection("lecciones_liga").document(liga.replace("/", "-")).get()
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


def analizar_partido(partido):
    global CUOTA_AGOTADA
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

    prompt = prompts.construir(partido["sport"], fecha_hoy, datos) + texto_lecciones(partido["league"])
    config = types.GenerateContentConfig(response_mime_type="application/json")

    for intento in range(1, MAX_REINTENTOS + 1):
        try:
            resp = client.models.generate_content(model=MODELO_IA, contents=prompt, config=config)
            analisis = validar_y_normalizar(extraer_json(resp.text), partido["sport"], partido.get("league", ""))
            log.info(f"✅ IA OK {partido['game_id']} (intento {intento}/{MAX_REINTENTOS})")
            return analisis
        except Exception as e:
            if _es_error_429(e):
                CUOTA_AGOTADA = True
                log.error(f"🛑 Cuota Gemini agotada (429) en {partido['game_id']}: freno inmediato sin reintentos.")
                raise CuotaGeminiAgotada("Cuota diaria/por minuto agotada (429)")
            log.warning(f"⚠️ Intento {intento}/{MAX_REINTENTOS} falló {partido['game_id']}: {_censurar_secretos(e)}")
            if intento < MAX_REINTENTOS:
                time.sleep(3 * intento)
    raise Exception(f"Falló IA {partido['game_id']} tras {MAX_REINTENTOS} intentos")


def analisis_publico_de(analisis):
    """Expone estadísticas, bajas/claves y tendencias sin filtrar el mercado exacto ni la justificación VIP."""
    pub = {}
    for k in ("seccion1_estadisticas", "seccion2_bajas", "jugadores_clave_evaluacion", "seccion3_tendencias"):
        if k in analisis:
            pub[k] = analisis[k]
    return pub


# ==============================================================================
# 6. PERSISTENCIA EN FIRESTORE, PARLAYS, HISTORIAL Y SNAPSHOTS
# ==============================================================================
def cargar_previos():
    hoy = datetime.now(VZLA)
    fechas = [(hoy + timedelta(days=o)).strftime("%Y-%m-%d") for o in (-1, 0, 1)]
    try:
        for d in db.collection("matches").where("fecha", "in", fechas).stream():
            PREV[d.id] = d.to_dict() or {}
        for d in db.collection("matches_vip").where("fecha", "in", fechas).stream():
            VIP_CACHE[d.id] = d.to_dict() or {}
        log.info(f"📥 Precargados {len(PREV)} partidos ({len(VIP_CACHE)} VIP) de Firestore")
    except Exception as ex:
        log.warning(f"⚠️ No se pudieron precargar previos: {_censurar_secretos(ex)}")


def guardar_minimo(partido, schema=0, con_error=False, intentos_ia=0):
    ref = db.collection("matches").document(partido["game_id"])
    snap = ref.get()
    if snap.exists:
        if con_error:
            actualizacion = {
                "analisis_error": True,
                "intentos_ia": int(intentos_ia or 0),
                "actualizado_en": firestore.SERVER_TIMESTAMP,
            }
            ref.set(actualizacion, merge=True)
            PREV.setdefault(partido["game_id"], {}).update({
                "analisis_error": True,
                "intentos_ia": int(intentos_ia or 0),
            })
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
        "acierto_tipo": "GANAR",
        "es_vip": False,
        "pick_gratis": False,
        "confianza": "",
        "semaforo": "",
        "prob_max": 0,
        "prob_local": 0,
        "prob_empate": 0,
        "prob_visitante": 0,
        "schema_version": schema,
        "analisis_error": bool(con_error),
        "intentos_ia": int(intentos_ia or 0),
    }
    ref.set(dict(doc, actualizado_en=firestore.SERVER_TIMESTAMP))
    PREV[partido["game_id"]] = doc


def aplicar_cambios(doc_ref, prev, base, veredicto, acierto_tipo, es_vip_prev, game_id, partido):
    cambios = {k: v for k, v in base.items() if prev.get(k) != v}
    if veredicto and prev.get("resultado_ia") != veredicto:
        cambios["resultado_ia"] = veredicto
        cambios["acierto_tipo"] = acierto_tipo
    if cambios:
        prev.update(cambios)
        cambios["actualizado_en"] = firestore.SERVER_TIMESTAMP
        doc_ref.set(cambios, merge=True)
        if es_vip_prev:
            db.collection("matches_vip").document(game_id).set(cambios, merge=True)
            VIP_CACHE.setdefault(game_id, {}).update(cambios)
        log.info(f"🔄 {game_id} | {partido['estado']} ({partido['goles_local']}-{partido['goles_visitante']}) {veredicto}")


def procesar_y_guardar(partido, modo):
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

    if partido.get("solo_marcador"):
        if existe:
            aplicar_cambios(doc_ref, prev, base, "", "GANAR", False, game_id, partido)
        else:
            guardar_minimo(partido, schema=SCHEMA_VERSION)
        return False

    prob_l = float(prev.get("prob_local", 0) or 0)
    prob_v = float(prev.get("prob_visitante", 0) or 0)
    prob_e = float(prev.get("prob_empate", 0) or 0)
    pron_prev = ((prev.get("analisis") or {}).get("seccion7_pronostico") or {})
    pick_prev = prev.get("pick") or pron_prev.get("pick_recomendado", "")
    mercado_prev = prev.get("tipo_mercado") or pron_prev.get("tipo_mercado") or pron_prev.get("mercado", "")
    tiene_vip_doc = False

    if es_vip_prev:
        vp = VIP_CACHE.get(game_id)
        if vp is None:
            vip_snap = db.collection("matches_vip").document(game_id).get()
            vp = vip_snap.to_dict() if vip_snap.exists else {}
            VIP_CACHE[game_id] = vp
        tiene_vip_doc = bool(vp.get("analisis"))
        if vp:
            prob_l = prob_l or float(vp.get("prob_local", 0) or 0)
            prob_v = prob_v or float(vp.get("prob_visitante", 0) or 0)
            prob_e = prob_e or float(vp.get("prob_empate", 0) or 0)
            pron_vip = ((vp.get("analisis") or {}).get("seccion7_pronostico") or {})
            pick_prev = pick_prev or vp.get("pick") or pron_vip.get("pick_recomendado", "")
            mercado_prev = mercado_prev or vp.get("tipo_mercado") or pron_vip.get("tipo_mercado") or pron_vip.get("mercado", "")

    veredicto, acierto_tipo = evaluar_acierto(
        prob_l, prob_v, prob_e,
        partido["goles_local"], partido["goles_visitante"],
        partido["estado"], pick_prev, mercado_prev,
        home=partido["home"]["nombre"], away=partido["away"]["nombre"],
    )

    if existe:
        aplicar_cambios(doc_ref, prev, base, veredicto, acierto_tipo, es_vip_prev, game_id, partido)
        ya_analizado = (
            bool(prev.get("analisis"))
            or (es_vip_prev and tiene_vip_doc)
            or (float(prev.get("prob_max", 0) or 0) > 0 and prev.get("schema_version") == SCHEMA_VERSION)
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
        if modo == "vivo":
            guardar_minimo(partido, schema=0)
            return False

    if CUOTA_AGOTADA:
        if not existe:
            guardar_minimo(partido, schema=0, con_error=False, intentos_ia=intentos_prev)
        return False

    try:
        analisis = analizar_partido(partido)
    except CuotaGeminiAgotada:
        if not existe:
            guardar_minimo(partido, schema=0, con_error=False, intentos_ia=intentos_prev)
        raise
    except Exception:
        guardar_minimo(partido, schema=SCHEMA_VERSION, con_error=True, intentos_ia=intentos_prev + 1)
        raise

    nuevo_intento = intentos_prev + 1
    p = analisis["seccion7_pronostico"]
    prob_l, prob_v, prob_e = float(p["prob_local"]), float(p["prob_visitante"]), float(p["prob_empate"])
    pm = max(prob_l, prob_v, prob_e)
    conf = p["nivel_confianza"]
    es_vip = conf == "ALTA" or pm >= UMBRAL_VIP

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
        "semaforo": semaforo(pm),
        "prob_max": pm,
        "prob_local": prob_l,
        "prob_empate": prob_e,
        "prob_visitante": prob_v,
        "edge_pct": p.get("edge_pct", 0),
        "analisis_publico": analisis_publico_de(analisis),
        "schema_version": SCHEMA_VERSION,
        "analisis_error": False,
        "intentos_ia": nuevo_intento,
        "actualizado_en": firestore.SERVER_TIMESTAMP,
    }
    datos_completos = dict(
        datos_publicos,
        tipo_mercado=p.get("tipo_mercado", "GANAR"),
        pick=p.get("pick_recomendado", ""),
        analisis=analisis,
        marcador_estimado=p.get("marcador_estimado", ""),
    )

    if es_vip and not gratis_prev:
        doc_ref.set(datos_publicos)
        db.collection("matches_vip").document(game_id).set(datos_completos)
        VIP_CACHE[game_id] = {k: v for k, v in datos_completos.items() if k != "actualizado_en"}
        log.info(f"👑 VIP {game_id} ({pm}% · {p.get('tipo_mercado')})")
    else:
        doc_ref.set(datos_completos)
        if es_vip_prev and not es_vip:
            db.collection("matches_vip").document(game_id).delete()
            VIP_CACHE.pop(game_id, None)
        log.info(f"💾 ABIERTO {game_id} ({pm}% · {p.get('tipo_mercado')})")

    PREV[partido["game_id"]] = {
        k: v
        for k, v in (datos_publicos if (es_vip and not gratis_prev) else datos_completos).items()
        if k != "actualizado_en"
    }
    return True


def elegir_picks_gratis(fecha):
    docs = [d.to_dict() for d in db.collection("matches").where("fecha", "==", fecha).stream()]
    cupo = MAX_GRATIS_POR_DIA - len([d for d in docs if d.get("pick_gratis")])
    if cupo <= 0:
        return

    candidatos = sorted(
        [d for d in docs if d.get("es_vip") and not d.get("pick_gratis") and float(d.get("prob_max", 0)) >= UMBRAL_GRATIS],
        key=lambda d: float(d.get("prob_max", 0)),
        reverse=True,
    )[:cupo]

    for c in candidatos:
        completo = VIP_CACHE.get(c["game_id"])
        if not completo:
            vip = db.collection("matches_vip").document(c["game_id"]).get()
            if not vip.exists:
                continue
            completo = vip.to_dict()

        pron = ((completo.get("analisis") or {}).get("seccion7_pronostico") or {})
        extra = {
            "pick_gratis": True,
            "tipo_mercado": pron.get("tipo_mercado") or completo.get("tipo_mercado", "GANAR"),
            "pick": pron.get("pick_recomendado") or completo.get("pick", ""),
            "analisis": completo.get("analisis", {}),
            "marcador_estimado": completo.get("marcador_estimado", ""),
        }
        db.collection("matches").document(c["game_id"]).set(extra, merge=True)
        PREV.setdefault(c["game_id"], {}).update(extra)
        db.collection("matches_vip").document(c["game_id"]).set({"pick_gratis": True}, merge=True)
        VIP_CACHE.setdefault(c["game_id"], {})["pick_gratis"] = True
        log.info(f"🎁 PICK GRATIS DEL DÍA: {c['game_id']} ({c.get('prob_max')}%)")


def _seleccionar_multideporte_top(docs_vip, max_items=5):
    """Escoge primero el mejor pick de cada deporte disponible hoy y rellena con los mejores banqueros."""
    ordenados = sorted(
        [d for d in docs_vip if float(d.get("prob_max", 0)) >= UMBRAL_PARLAY and d.get("analisis")],
        key=lambda d: (float(d.get("prob_max", 0)), float(d.get("edge_pct", 0) or 0)),
        reverse=True,
    )
    if not ordenados:
        return []

    elegidos, usados_ids, familias_vistas = [], set(), set()
    for d in ordenados:
        fam = _familia_deporte(d.get("sport", ""), d.get("league", ""))
        if fam not in familias_vistas:
            familias_vistas.add(fam)
            elegidos.append(d)
            usados_ids.add(d["game_id"])
            if len(elegidos) >= max_items:
                break

    for d in ordenados:
        if len(elegidos) >= max_items:
            break
        if d["game_id"] not in usados_ids:
            elegidos.append(d)
            usados_ids.add(d["game_id"])

    return sorted(elegidos, key=lambda d: float(d.get("prob_max", 0)), reverse=True)


def construir_parlay(fecha):
    docs = [d.to_dict() for d in db.collection("matches_vip").where("fecha", "==", fecha).stream()]
    legs = _seleccionar_multideporte_top(docs, max_items=5)
    if len(legs) < 2:
        return None

    patas, probs = [], []
    for d in legs:
        pron = (d.get("analisis") or {}).get("seccion7_pronostico", {}) or {}
        pick = pron.get("pick_recomendado", "")
        tipo_mkt = pron.get("tipo_mercado") or pron.get("mercado") or "GANAR"
        prob_val = float(d.get("prob_max", 0))
        patas.append({
            "game_id": d["game_id"],
            "sport": d.get("sport", ""),
            "league": d.get("league", ""),
            "home": d.get("home", ""),
            "away": d.get("away", ""),
            "tipo_mercado": tipo_mkt,
            "mercado": tipo_mkt,
            "pick": pick,
            "prob": prob_val,
            "edge_pct": float(pron.get("edge_pct", d.get("edge_pct", 0)) or 0),
        })
        probs.append(prob_val)

    prob_media = round(sum(probs) / len(patas))
    parlay_doc = {
        "fecha": fecha,
        "patas": patas,
        "prob_combinada": prob_media,
    }
    db.collection("parlays_vip").document(fecha).set({
        **parlay_doc,
        "creado_en": firestore.SERVER_TIMESTAMP,
    })
    log.info(f"🎰 COMBINADA MULTI-DEPORTE {fecha}: {len(patas)} patas (promedio {prob_media}%)")
    return parlay_doc


def registrar_lecciones_fallos():
    """Registra lecciones objetivas en lecciones_liga a partir de fallos recientes (0 llamadas a Gemini)."""
    por_liga = {}
    for gid, m in PREV.items():
        if m.get("estado") != "FINALIZADO" or m.get("resultado_ia") != "FALLO" or m.get("leccion_registrada"):
            continue
        liga = m.get("league") or ""
        if not liga:
            continue
        tipo = m.get("acierto_tipo") or "GANAR"
        pm = int(float(m.get("prob_max", 0) or 0))
        marcador = f"{m.get('goles_local', '-')}-{m.get('goles_visitante', '-')}"
        if tipo in ("OVER", "UNDER", "TOTALES"):
            regla = f"En {liga}, exigir margen >= 1.8 sobre línea de Totales tras desvío ({m.get('home')} vs {m.get('away')} {marcador})."
        elif tipo in ("RL", "SPREAD"):
            regla = f"En {liga}, confirmar ventaja clara de abridor/titulares antes de recomendar {tipo} ({m.get('home')} {marcador} {m.get('away')})."
        elif tipo in ("BTTS", "AMBOS_ANOTAN"):
            regla = f"En {liga}, ponderar más el promedio defensivo reciente antes de proyectar BTTS ({marcador})."
        elif pm >= 72:
            regla = f"En {liga}, moderar probabilidades >72% en GANAR cuando haya paridad en splits ({m.get('home')} {marcador} {m.get('away')})."
        else:
            regla = f"En {liga}, ajustar peso de localía y forma reciente tras fallo ({m.get('home')} {marcador} {m.get('away')})."
        por_liga.setdefault(liga, []).append((gid, regla))

    for liga, items in por_liga.items():
        doc_id = liga.replace("/", "-")
        ref = db.collection("lecciones_liga").document(doc_id)
        snap = ref.get()
        actuales = list((snap.to_dict() or {}).get("lecciones", [])) if snap.exists else []
        for gid, regla in items:
            if regla not in actuales:
                actuales.append(regla)
            db.collection("matches").document(gid).set({"leccion_registrada": True}, merge=True)
            PREV.setdefault(gid, {})["leccion_registrada"] = True
        ref.set({"liga": liga, "lecciones": actuales[-8:], "actualizado_en": firestore.SERVER_TIMESTAMP}, merge=True)
        LECC[liga] = actuales[-8:]
        log.info(f"🧠 Lecciones actualizadas para {liga} ({len(items)} fallo(s) procesado(s))")


def archivar_finalizados():
    n = 0
    for gid, m in list(PREV.items()):
        if m.get("estado") != "FINALIZADO" or m.get("archivado"):
            continue
        pick = str(m.get("pick") or ((m.get("analisis") or {}).get("seccion7_pronostico") or {}).get("pick_recomendado", ""))[:160]
        if not pick and m.get("es_vip"):
            vp = VIP_CACHE.get(gid)
            if vp is None:
                try:
                    vip_snap = db.collection("matches_vip").document(gid).get()
                    vp = vip_snap.to_dict() if vip_snap.exists else {}
                except Exception:
                    vp = {}
            pick = str((vp or {}).get("pick") or (((vp or {}).get("analisis") or {}).get("seccion7_pronostico") or {}).get("pick_recomendado", ""))[:160]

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
            "es_vip": bool(m.get("es_vip")),
            "pick": pick,
            "resultado_ia": m.get("resultado_ia", ""),
            "acierto_tipo": m.get("acierto_tipo", "GANAR"),
        }, merge=True)
        db.collection("matches").document(gid).set({"archivado": True}, merge=True)
        m["archivado"] = True
        n += 1
    if n:
        log.info(f"🗂️ Archivados en historial: {n}")


def podar_antiguos():
    limite = (datetime.now(VZLA) - timedelta(days=8)).strftime("%Y-%m-%d")
    for col in ("matches", "matches_vip", "parlays_vip"):
        for d in db.collection(col).where("fecha", "<", limite).stream():
            d.reference.delete()
    log.info(f"🧹 Poda anterior a {limite}. El historial se conserva.")


def escribir_snapshots(combinadas_por_fecha=None):
    hoy = datetime.now(VZLA)
    combinadas_por_fecha = combinadas_por_fecha or {}
    for o in (-1, 0, 1):
        f = (hoy + timedelta(days=o)).strftime("%Y-%m-%d")
        lista = []
        for gid, m in PREV.items():
            if m.get("fecha") != f:
                continue
            x = {k: v for k, v in m.items() if k != "actualizado_en"}
            if x.get("es_vip") and not x.get("pick_gratis"):
                for campo_vip in ("pick", "tipo_mercado", "analisis", "marcador_estimado"):
                    x.pop(campo_vip, None)
            x["id"] = gid
            lista.append(x)

        if not lista:
            try:
                for d in db.collection("matches").where("fecha", "==", f).stream():
                    doc_dict = d.to_dict() or {}
                    doc_dict.pop("actualizado_en", None)
                    if doc_dict.get("es_vip") and not doc_dict.get("pick_gratis"):
                        for campo_vip in ("pick", "tipo_mercado", "analisis", "marcador_estimado"):
                            doc_dict.pop(campo_vip, None)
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
        if combinadas_por_fecha.get(f):
            patas = combinadas_por_fecha[f].get("patas", [])
            payload_snap["combinada_dia"] = {
                "fecha": f,
                "prob_promedio": combinadas_por_fecha[f].get("prob_combinada", 0),
                "jugadas": [
                    {
                        "game_id": p.get("game_id", ""),
                        "sport": p.get("sport", ""),
                        "league": p.get("league", ""),
                        "partido": f"{p.get('home', '')} vs {p.get('away', '')}",
                        "tipo_mercado": p.get("tipo_mercado", "GANAR"),
                        "mercado": p.get("pick") or p.get("mercado", ""),
                        "prob": p.get("prob", 0),
                        "edge_pct": p.get("edge_pct", 0),
                    }
                    for p in patas
                ],
            }
        db.collection("snapshots").document(f).set(payload_snap)
    log.info("📸 Snapshots escritos")


# ==============================================================================
# 7. ORQUESTADOR PRINCIPAL
# ==============================================================================
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--modo", choices=["full", "vivo"], default="full")
    args = parser.parse_args()

    log.info(f"🚀 KromoScore v7.5 · modo={args.modo}")
    partidos = obtener_partidos()
    total_eventos = len(partidos)
    if total_eventos == 0:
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

    combinadas = {}
    if args.modo == "full":
        ahora_vzla = datetime.now(VZLA)
        hoy = ahora_vzla.strftime("%Y-%m-%d")
        for nombre, fn in (
            ("picks gratis", lambda: elegir_picks_gratis(hoy)),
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
            log.info(f"⏭️ Poda omitida (hora VZLA={ahora_vzla.hour:02d}h; ventana 02-04h)")
    else:
        try:
            registrar_lecciones_fallos()
            archivar_finalizados()
        except Exception as e:
            log.error(f"⚠️ Archivo/lecciones: {_censurar_secretos(e)}")

    try:
        escribir_snapshots(combinadas)
    except Exception as e:
        log.error(f"⚠️ Snapshots: {_censurar_secretos(e)}")

    log.info(f"🏁 FIN | Procesados: {exitos} | Llamadas Gemini: {llamadas_ia} | Fallos: {fallos}")


if __name__ == "__main__":
    main()
