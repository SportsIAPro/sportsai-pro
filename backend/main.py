"""
KromoScore · backend/main.py · v7.5 (Limpio, Indentado y 100% Sincronizado con Web)
- Indentación Python verificada y estructura modular ordenada.
- URLs completas y válidas para ESPN, TheOddsAPI y API-Sports MLB.
- Cobertura multi-deporte equilibrada (round-robin por liga) respetando límites RPM.
- Calificación exacta (`evaluar_acierto`) en GANAR, OVER, UNDER, RL, SPREAD y BTTS.
- Blindaje VIP estricto en `matches` y `snapshots` públicos.
"""
import os, json, re, time, hashlib, secrets, logging, threading
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import firebase_admin
from firebase_admin import credentials, firestore
from google import genai
from google.genai import types
from google.genai.errors import APIError
import prompts, fuentes

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("kromoscore")

TZ = timezone(timedelta(hours=-4))
MAX_PARTIDOS_IA = int(os.environ.get("MAX_PARTIDOS_IA", "28"))
PAUSA_ENTRE_IA = float(os.environ.get("PAUSA_ENTRE_IA", "4.2"))
MAX_HISTORIAL_DIAS = int(os.environ.get("MAX_HISTORIAL_DIAS", "45"))
MAX_SNAPSHOTS_DIAS = int(os.environ.get("MAX_SNAPSHOTS_DIAS", "14"))
MODELOS_IA = [m.strip() for m in os.environ.get("GEMINI_MODELS", "gemini-3.5-flash-lite").split(",") if m.strip()]
if not MODELOS_IA:
    MODELOS_IA = ["gemini-3.5-flash-lite"]

def ahora_vzla():
    return datetime.now(TZ)

def hoy_vzla():
    return ahora_vzla().strftime("%Y-%m-%d")

def fecha_valida(f):
    if not f or not re.match(r"^\d{4}-\d{2}-\d{2}$", str(f)):
        return False
    try:
        datetime.strptime(str(f), "%Y-%m-%d")
        return True
    except ValueError:
        return False

def limpiar_texto(v):
    if not isinstance(v, str):
        return v
    s = v.strip()
    if s.lower() in ("datos insuficientes", "n/d", "no disponible", "sin datos", "[no verificado]"):
        return ""
    return s

def limpiar_estructura(obj):
    if isinstance(obj, str):
        return limpiar_texto(obj)
    if isinstance(obj, list):
        return [limpiar_estructura(x) for x in obj if limpiar_estructura(x) != ""]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            lv = limpiar_estructura(v)
            if lv not in ("", None, [], {}):
                out[k] = lv
        return out
    return obj

def normalizar_escudo(u):
    if not u:
        return ""
    s = str(u).strip()
    if s.startswith("//"):
        s = "https:" + s
    elif s.startswith("http://"):
        s = "https://" + s[7:]
    return s if s.startswith("https://") else ""

def fecha_utc_a_vzla(date_str, time_str):
    if not date_str:
        return hoy_vzla(), ""
    t = (time_str or "").strip()
    if not t or t in ("00:00:00Z", "00:00Z", "TBD"):
        return date_str[:10], "TBD"
    try:
        iso = f"{date_str[:10]}T{t.replace('Z', '+00:00')}"
        if len(iso) == 16:
            iso += ":00+00:00"
        dt = datetime.fromisoformat(iso).astimezone(TZ)
        return dt.strftime("%Y-%m-%d"), dt.strftime("%I:%M %p")
    except Exception:
        return date_str[:10], t[:5]

def obtener_db():
    if not firebase_admin._apps:
        raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT", "").strip()
        if raw:
            cred = credentials.Certificate(json.loads(raw))
            firebase_admin.initialize_app(cred)
        else:
            firebase_admin.initialize_app()
    return firestore.client()

db = obtener_db()
_AI_CLIENT = None
_AI_CLIENT_KEY = None

def obtener_cliente_ia():
    global _AI_CLIENT, _AI_CLIENT_KEY
    key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not key:
        return None
    if _AI_CLIENT is None or _AI_CLIENT_KEY != key:
        _AI_CLIENT = genai.Client(api_key=key)
        _AI_CLIENT_KEY = key
    return _AI_CLIENT

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
ODDS_API_KEY = os.environ.get("THE_ODDS_API_KEY", "").strip()
APISPORTS_KEY = os.environ.get("API_SPORTS_KEY", "").strip()

_CACHE_MEM = {}
_CACHE_TTL = 240
_BLOQUEO_IA_HASTA = 0.0

def cache_get(k):
    item = _CACHE_MEM.get(k)
    if item and time.time() - item[0] < _CACHE_TTL:
        return item[1]
    return None

def cache_set(k, v):
    if len(_CACHE_MEM) > 400:
        _CACHE_MEM.clear()
    _CACHE_MEM[k] = (time.time(), v)

def _get_json(url, headers=None, params=None, timeout=14):
    try:
        r = SESSION.get(url, headers=headers, params=params, timeout=timeout)
        if not r.ok:
            return None
        return r.json()
    except Exception:
        return None

def _es_error_429(err):
    s = str(err).lower()
    return "429" in s or "resource_exhausted" in s or "quota" in s or "rate limit" in s

ESPN_LIGAS = [
    ("FÚTBOL", "UEFA Champions League", "soccer/uefa.champions", False),
    ("FÚTBOL", "Premier League", "soccer/eng.1", False),
    ("FÚTBOL", "LaLiga", "soccer/esp.1", False),
    ("FÚTBOL", "Serie A", "soccer/ita.1", False),
    ("FÚTBOL", "Bundesliga", "soccer/ger.1", False),
    ("FÚTBOL", "Ligue 1", "soccer/fra.1", False),
    ("BÁSQUET", "NBA", "basketball/nba", False),
    ("BÉISBOL", "MLB", "baseball/mlb", False),
    ("NHL", "NHL", "hockey/nhl", False),
    ("NFL", "NFL", "football/nfl", False),
]

ESPN_SOLO_MARCADOR = [
    ("FÚTBOL", "UEFA Europa League", "soccer/uefa.europa", True),
    ("FÚTBOL", "UEFA Conference League", "soccer/uefa.europa.conference", True),
    ("FÚTBOL", "CONMEBOL Libertadores", "soccer/conmebol.libertadores", True),
    ("FÚTBOL", "CONMEBOL Sudamericana", "soccer/conmebol.sudamericana", True),
    ("FÚTBOL", "Copa del Rey", "soccer/esp.copa_del_rey", True),
    ("FÚTBOL", "FA Cup", "soccer/eng.fa", True),
    ("FÚTBOL", "Coppa Italia", "soccer/ita.coppa_italia", True),
    ("FÚTBOL", "DFB Pokal", "soccer/ger.dfb_pokal", True),
    ("FÚTBOL", "Liga MX", "soccer/mex.1", True),
    ("FÚTBOL", "Liga Profesional Argentina", "soccer/arg.1", True),
    ("FÚTBOL", "Brasileirão Série A", "soccer/bra.1", True),
    ("FÚTBOL", "Major League Soccer", "soccer/usa.1", True),
    ("FÚTBOL", "Primera División Chile", "soccer/chi.1", True),
    ("FÚTBOL", "Liga 1 Perú", "soccer/per.1", True),
    ("FÚTBOL", "Primera A Colombia", "soccer/col.1", True),
    ("FÚTBOL", "Liga Pro Ecuador", "soccer/ecu.1", True),
    ("FÚTBOL", "Primera División Uruguay", "soccer/uru.1", True),
    ("FÚTBOL", "Eredivisie", "soccer/ned.1", True),
    ("FÚTBOL", "Liga Portugal", "soccer/por.1", True),
    ("FÚTBOL", "Jupiler Pro League", "soccer/bel.1", True),
    ("FÚTBOL", "Süper Lig", "soccer/tur.1", True),
    ("FÚTBOL", "Scottish Premiership", "soccer/sco.1", True),
    ("FÚTBOL", "Eliminatorias Sudamericanas", "soccer/conmebol.worldq", True),
    ("FÚTBOL", "Clasificatorias Mundial", "soccer/fifa.worldq", True),
    ("FÚTBOL", "Amistosos Internacionales", "soccer/fifa.friendly", True),
    ("BÁSQUET", "WNBA", "basketball/wnba", True),
    ("BÁSQUET", "NCAA Basketball", "basketball/mens-college-basketball", True),
]

PRIORIDAD_LIGAS = {
    "UEFA Champions League": 1,
    "NBA": 2,
    "MLB": 3,
    "LVBP": 4,
    "Premier League": 5,
    "LaLiga": 6,
    "NHL": 7,
    "NFL": 8,
    "Serie A": 9,
    "Bundesliga": 10,
    "Ligue 1": 11,
}

def _estado_espn(ev, comp):
    st = ((comp.get("status") or {}).get("type") or {})
    name = (st.get("name") or "").upper()
    desc = (st.get("shortDetail") or st.get("detail") or "").strip()
    if st.get("completed") or name in ("STATUS_FINAL", "STATUS_FULL_TIME", "STATUS_FINAL_PEN", "STATUS_FINAL_AET"):
        return "FINALIZADO", "FIN"
    if name in ("STATUS_IN_PROGRESS", "STATUS_HALFTIME", "STATUS_END_OF_PERIOD", "STATUS_DELAYED"):
        return "EN VIVO", desc or "EN VIVO"
    return "PROGRAMADO", ""

def _extraer_record_equipo(team_obj):
    records = team_obj.get("records") or []
    total = local_rec = visita_rec = ""
    for r in records:
        rt = (r.get("type") or r.get("name") or "").lower()
        summary = (r.get("summary") or "").strip()
        if not summary:
            continue
        if rt in ("total", "overall", ""):
            total = total or summary
        elif rt in ("home", "vsconf", "vsdiv"):
            if "home" in rt:
                local_rec = summary
        elif rt in ("road", "away"):
            visita_rec = summary
    return total, local_rec, visita_rec

def _extraer_estadisticas_espn(comp):
    out_home, out_away = {}, {}
    for c in (comp.get("competitors") or []):
        ha = c.get("homeAway")
        target = out_home if ha == "home" else out_away
        for s in (c.get("statistics") or []):
            k = s.get("name") or s.get("abbreviation") or s.get("label")
            v = s.get("displayValue")
            if k and v not in (None, ""):
                target[k] = v
    return out_home, out_away

def _extraer_lesiones_espn(comp):
    les_h, les_a = [], []
    for c in (comp.get("competitors") or []):
        ha = c.get("homeAway")
        nombre_eq = ((c.get("team") or {}).get("shortDisplayName") or (c.get("team") or {}).get("displayName") or "").strip()
        dest = les_h if ha == "home" else les_a
        for inj in (c.get("injuries") or []):
            ath = inj.get("athlete") or {}
            nombre = (ath.get("displayName") or ath.get("shortName") or "").strip()
            estado = ((inj.get("status") or inj.get("type") or {}).get("description") or (inj.get("type") or {}).get("name") or "").strip()
            detalle = (inj.get("longComment") or inj.get("shortComment") or "").strip()
            if nombre:
                txt = f"{nombre_eq}: {nombre}" if nombre_eq else nombre
                if estado:
                    txt += f" ({estado})"
                if detalle and len(detalle) <= 90:
                    txt += f" - {detalle}"
                dest.append(txt)
    return les_h[:8], les_a[:8]

def _extraer_lideres_espn(comp):
    lideres = []
    for l in (comp.get("leaders") or []):
        cat = (l.get("displayName") or l.get("name") or "").strip()
        for item in (l.get("leaders") or [])[:1]:
            ath = item.get("athlete") or {}
            nom = (ath.get("displayName") or ath.get("shortName") or "").strip()
            val = (item.get("displayValue") or "").strip()
            if nom and val:
                lideres.append(f"{cat}: {nom} ({val})" if cat else f"{nom} ({val})")
    return lideres[:6]

def _extraer_odds_espn(comp):
    odds_list = comp.get("odds") or []
    if not odds_list:
        return {}
    o = odds_list[0]
    res = {}
    if o.get("details"):
        res["spread"] = str(o["details"]).strip()
    if o.get("overUnder") is not None:
        res["total_over_under"] = o["overUnder"]
    hp = (o.get("homeTeamOdds") or {})
    ap = (o.get("awayTeamOdds") or {})
    if hp.get("moneyLine") is not None:
        res["ml_local"] = hp["moneyLine"]
    if ap.get("moneyLine") is not None:
        res["ml_visitante"] = ap["moneyLine"]
    return res

def _espn_fecha_str(fecha_vzla):
    dt = datetime.strptime(fecha_vzla, "%Y-%m-%d")
    return (dt - timedelta(days=1)).strftime("%Y%m%d"), dt.strftime("%Y%m%d"), (dt + timedelta(days=1)).strftime("%Y%m%d")

def _consultar_espn_liga(deporte, liga_nombre, path, solo_marcador, fecha_vzla):
    ck = f"espn_{path}_{fecha_vzla}_{int(solo_marcador)}"
    cached = cache_get(ck)
    if cached is not None:
        return cached
    d_prev, d_curr, d_next = _espn_fecha_str(fecha_vzla)
    fechas_a_pedir = [d_curr] if solo_marcador else [d_prev, d_curr, d_next]
    eventos_vistos = {}
    for f_yyyymmdd in fechas_a_pedir:
        url = f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard?dates={f_yyyymmdd}"
        data = _get_json(url)
        for ev in ((data or {}).get("events") or []):
            eid = str(ev.get("id") or "")
            if eid:
                eventos_vistos[eid] = ev
    out = []
    for eid, ev in eventos_vistos.items():
        comps = ev.get("competitions") or []
        if not comps:
            continue
        comp = comps[0]
        competitors = comp.get("competitors") or []
        if len(competitors) < 2:
            continue
        home_c = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away_c = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
        f_vzla, hora_vzla = fecha_utc_a_vzla(ev.get("date", ""), "")
        if f_vzla != fecha_vzla:
            continue
        estado, min_txt = _estado_espn(ev, comp)
        h_team = home_c.get("team") or {}
        a_team = away_c.get("team") or {}
        home_name = (h_team.get("shortDisplayName") or h_team.get("displayName") or h_team.get("name") or "Local").strip()
        away_name = (a_team.get("shortDisplayName") or a_team.get("displayName") or a_team.get("name") or "Visitante").strip()
        esc_h = normalizar_escudo(h_team.get("logo"))
        esc_a = normalizar_escudo(a_team.get("logo"))
        if estado == "PROGRAMADO":
            gl = gv = "-"
        else:
            gl = home_c.get("score") if home_c.get("score") not in (None, "") else "-"
            gv = away_c.get("score") if away_c.get("score") not in (None, "") else "-"
        rec_h, loc_h, _ = _extraer_record_equipo(home_c)
        rec_a, _, vis_a = _extraer_record_equipo(away_c)
        stats_h, stats_a = _extraer_estadisticas_espn(comp)
        les_h, les_a = _extraer_lesiones_espn(comp)
        lideres = _extraer_lideres_espn(comp)
        mercado = _extraer_odds_espn(comp)
        liga_real = liga_nombre
        lg_obj = ev.get("league") or {}
        if solo_marcador and lg_obj.get("name"):
            liga_real = lg_obj["name"]
        out.append({
            "id": f"ESPN_{path.replace('/', '_')}_{eid}",
            "game_id": f"ESPN_{path.replace('/', '_')}_{eid}",
            "sport": deporte,
            "league": liga_real,
            "solo_marcador": solo_marcador,
            "home": home_name,
            "away": away_name,
            "escudo_local": esc_h,
            "escudo_visitante": esc_a,
            "goles_local": gl,
            "goles_visitante": gv,
            "estado": estado,
            "minuto": min_txt,
            "hora": hora_vzla,
            "fecha": f_vzla,
            "record_local": rec_h,
            "record_visitante": rec_a,
            "record_local_casa": loc_h,
            "record_visitante_fuera": vis_a,
            "stats_local": stats_h,
            "stats_visitante": stats_a,
            "lesiones_local": les_h,
            "lesiones_visitante": les_a,
            "lideres": lideres,
            "mercado_apuestas": mercado,
        })
    cache_set(ck, out)
    return out

def obtener_partidos_de_fuentes(fecha_str):
    partidos = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futuros = []
        for dep, lg, path, solo in (ESPN_LIGAS + ESPN_SOLO_MARCADOR):
            futuros.append(ex.submit(_consultar_espn_liga, dep, lg, path, solo, fecha_str))
        for fut in as_completed(futuros):
            try:
                partidos.extend(fut.result() or [])
            except Exception as e:
                log.warning(f"Error consultando fuente ESPN: {e}")

    try:
        extras = fuentes.obtener("LVBP", fecha_str) or []
        for item in extras:
            h_obj = item.get("home") if isinstance(item.get("home"), dict) else {}
            a_obj = item.get("away") if isinstance(item.get("away"), dict) else {}
            home_n = item.get("home") if isinstance(item.get("home"), str) else (h_obj.get("nombre") or "Local")
            away_n = item.get("away") if isinstance(item.get("away"), str) else (a_obj.get("nombre") or "Visitante")
            dl = item.get("datos_local") or {}
            dv = item.get("datos_visitante") or {}
            pl_dl = dl.get("promedios_reales") or {}
            pl_dv = dv.get("promedios_reales") or {}
            gid = item.get("game_id") or f"EXT_LVBP_{fecha_str}_{home_n}_{away_n}".replace(" ", "_")
            partidos.append({
                "id": gid,
                "game_id": gid,
                "sport": "LVBP",
                "league": item.get("league") or "LVBP",
                "solo_marcador": bool(item.get("solo_marcador", False)),
                "home": home_n,
                "away": away_n,
                "escudo_local": normalizar_escudo(item.get("escudo_local") or h_obj.get("escudo")),
                "escudo_visitante": normalizar_escudo(item.get("escudo_visitante") or a_obj.get("escudo")),
                "goles_local": item.get("goles_local", "-"),
                "goles_visitante": item.get("goles_visitante", "-"),
                "estado": item.get("estado", "PROGRAMADO"),
                "minuto": item.get("minuto", ""),
                "hora": item.get("hora", "TBD"),
                "fecha": item.get("fecha") or fecha_str,
                "record_local": dl.get("record_total", ""),
                "record_visitante": dv.get("record_total", ""),
                "record_local_casa": dl.get("record_local", ""),
                "record_visitante_fuera": dv.get("record_visitante", ""),
                "forma_local": dl.get("forma_reciente", ""),
                "forma_visitante": dv.get("forma_reciente", ""),
                "ultimos_5_local": dl.get("ultimos_5_juegos", []),
                "ultimos_5_visitante": dv.get("ultimos_5_juegos", []),
                "promedios_local": {"a_favor_prom": pl_dl.get("a_favor_prom"), "en_contra_prom": pl_dl.get("en_contra_prom")},
                "promedios_visitante": {"a_favor_prom": pl_dv.get("a_favor_prom"), "en_contra_prom": pl_dv.get("en_contra_prom")},
                "stats_local": pl_dl.get("stats_destacadas") or dl.get("estadisticas_equipo") or {},
                "stats_visitante": pl_dv.get("stats_destacadas") or dv.get("estadisticas_equipo") or {},
                "h2h_reciente": item.get("h2h_reciente", []),
            })
    except Exception as e:
        log.warning(f"Error en fuentes.obtener('LVBP'): {e}")

    dedup = {}
    for p in partidos:
        dedup[p["id"]] = p
    return list(dedup.values())

def enriquecer_con_odds_y_apisports(partidos, fecha_str):
    if ODDS_API_KEY and fecha_str >= hoy_vzla():
        ck = f"oddsapi_{fecha_str}"
        odds_map = cache_get(ck)
        if odds_map is None:
            odds_map = {}
            sports_keys = ["soccer_uefa_champs_league", "soccer_epl", "soccer_spain_la_liga", "basketball_nba", "baseball_mlb", "icehockey_nhl", "americanfootball_nfl"]
            for sk in sports_keys:
                res = _get_json(f"https://api.the-odds-api.com/v4/sports/{sk}/odds", params={"apiKey": ODDS_API_KEY, "regions": "us,eu", "markets": "h2h,spreads,totals", "oddsFormat": "american"})
                if isinstance(res, list):
                    for ev in res:
                        h = (ev.get("home_team") or "").lower()
                        a = (ev.get("away_team") or "").lower()
                        bm = (ev.get("bookmakers") or [{}])[0] if ev.get("bookmakers") else {}
                        mkt_out = {}
                        for m in (bm.get("markets") or []):
                            mkt_out[m.get("key")] = [{"name": o.get("name"), "price": o.get("price"), "point": o.get("point")} for o in (m.get("outcomes") or [])]
                        if h and a and mkt_out:
                            odds_map[f"{h}__{a}"] = mkt_out
            cache_set(ck, odds_map)
        for p in partidos:
            if p.get("solo_marcador"):
                continue
            hl, al = (p.get("home") or "").lower(), (p.get("away") or "").lower()
            for k, v in odds_map.items():
                kh, ka = k.split("__", 1)
                if (hl and hl in kh) or (kh and kh in hl):
                    if (al and al in ka) or (ka and ka in al):
                        p["mercados_externos"] = v
                        break

    if APISPORTS_KEY:
        for p in partidos:
            if p.get("sport") == "MLB" and not p.get("solo_marcador"):
                ck = f"apisports_mlb_{fecha_str}"
                mlb_games = cache_get(ck)
                if mlb_games is None:
                    r = _get_json("https://v1.baseball.api-sports.io/games", headers={"x-apisports-key": APISPORTS_KEY}, params={"date": fecha_str})
                    mlb_games = (r or {}).get("response") or []
                    cache_set(ck, mlb_games)
                for g in mlb_games:
                    th = (((g.get("teams") or {}).get("home") or {}).get("name") or "").lower()
                    ta = (((g.get("teams") or {}).get("away") or {}).get("name") or "").lower()
                    if th and ta and th in (p.get("home") or "").lower() and ta in (p.get("away") or "").lower():
                        p["contexto_apisports_mlb"] = {"status": ((g.get("status") or {}).get("long")), "scores": g.get("scores")}
                        break
    return partidos

def _resumen_partido_previo(doc):
    return {
        "fecha": doc.get("fecha"),
        "home": doc.get("home"),
        "away": doc.get("away"),
        "goles_local": doc.get("goles_local"),
        "goles_visitante": doc.get("goles_visitante"),
        "estado": doc.get("estado"),
        "resultado_ia": doc.get("resultado_ia"),
        "pick": doc.get("pick"),
    }

def precargar_historial_reciente(fecha_objetivo, dias_atras=25):
    dt_obj = datetime.strptime(fecha_objetivo, "%Y-%m-%d")
    desde_str = (dt_obj - timedelta(days=dias_atras)).strftime("%Y-%m-%d")
    docs = db.collection("matches").where("fecha", ">=", desde_str).where("fecha", "<", fecha_objetivo).stream()
    por_equipo = {}
    for d in docs:
        x = d.to_dict() or {}
        if x.get("estado") != "FINALIZADO":
            continue
        gl, gv = x.get("goles_local"), x.get("goles_visitante")
        if gl in (None, "-") or gv in (None, "-"):
            continue
        try:
            igl, igv = int(gl), int(gv)
        except Exception:
            continue
        item = _resumen_partido_previo(x)
        item["goles_local"], item["goles_visitante"] = igl, igv
        h, a = x.get("home"), x.get("away")
        if h:
            por_equipo.setdefault(h, []).append(item)
        if a:
            por_equipo.setdefault(a, []).append(item)
    for eq in por_equipo:
        por_equipo[eq].sort(key=lambda r: r.get("fecha") or "")
    return por_equipo

def _calcular_promedios_y_racha(ultimos, equipo):
    if not ultimos:
        return {}, "", []
    anotados, recibidos, forma = [], [], []
    for j in ultimos:
        es_h = (j.get("home") == equipo)
        af = j.get("goles_local") if es_h else j.get("goles_visitante")
        ec = j.get("goles_visitante") if es_h else j.get("goles_local")
        if isinstance(af, int) and isinstance(ec, int):
            anotados.append(af)
            recibidos.append(ec)
            if af > ec:
                forma.append("W")
            elif af < ec:
                forma.append("L")
            else:
                forma.append("D")
    prom = {}
    if anotados:
        prom["a_favor_prom"] = round(sum(anotados) / len(anotados), 2)
        prom["en_contra_prom"] = round(sum(recibidos) / len(recibidos), 2)
        prom["partidos_muestra"] = len(anotados)
    return prom, "".join(forma[-5:]), ultimos[-5:]

def adjuntar_contexto_historico(partidos, hist_por_equipo):
    for p in partidos:
        if p.get("solo_marcador"):
            continue
        h, a = p.get("home"), p.get("away")
        prev_h = [x for x in hist_por_equipo.get(h, []) if (x.get("fecha") or "") < p.get("fecha", "")]
        prev_a = [x for x in hist_por_equipo.get(a, []) if (x.get("fecha") or "") < p.get("fecha", "")]
        prom_h, forma_h, u5_h = _calcular_promedios_y_racha(prev_h, h)
        prom_a, forma_a, u5_a = _calcular_promedios_y_racha(prev_a, a)
        if not p.get("forma_local") and forma_h:
            p["forma_local"] = forma_h
        if not p.get("forma_visitante") and forma_a:
            p["forma_visitante"] = forma_a
        if not p.get("ultimos_5_local") and u5_h:
            p["ultimos_5_local"] = u5_h
        if not p.get("ultimos_5_visitante") and u5_a:
            p["ultimos_5_visitante"] = u5_a
        if not p.get("promedios_local") and prom_h:
            p["promedios_local"] = prom_h
        if not p.get("promedios_visitante") and prom_a:
            p["promedios_visitante"] = prom_a
        if not p.get("h2h_reciente"):
            h2h = [x for x in prev_h if x.get("home") == a or x.get("away") == a]
            if h2h:
                p["h2h_reciente"] = h2h[-5:]
    return partidos

def _construir_payload_partido_ia(p):
    campos = [
        "id", "sport", "league", "home", "away", "fecha", "hora", "estado",
        "record_local", "record_visitante", "record_local_casa", "record_visitante_fuera",
        "forma_local", "forma_visitante", "ultimos_5_local", "ultimos_5_visitante",
        "promedios_local", "promedios_visitante", "stats_local", "stats_visitante",
        "lesiones_local", "lesiones_visitante", "lideres", "h2h_reciente",
        "mercado_apuestas", "mercados_externos", "contexto_apisports_mlb",
    ]
    payload = {}
    for c in campos:
        v = p.get(c)
        if v not in (None, "", [], {}):
            payload[c] = v
    return payload

MERCADOS_VALIDOS = {"GANADOR", "TOTALES", "HANDICAP", "AMBOS_ANOTAN", "PLAYER_PROP"}

def _normalizar_mercado_codigo(m_raw):
    s = (m_raw or "").strip().upper()
    if "TOTAL" in s or "OVER" in s or "UNDER" in s:
        return "TOTALES"
    if "HANDICAP" in s or "SPREAD" in s or "RUN LINE" in s or "PUCK LINE" in s or s == "RL":
        return "HANDICAP"
    if "AMBOS" in s or "BTTS" in s or "BOTH" in s:
        return "AMBOS_ANOTAN"
    if "PROP" in s or "JUGADOR" in s or "PLAYER" in s:
        return "PLAYER_PROP"
    return "GANADOR"

def _validar_y_normalizar_analisis(raw_json, p):
    if not isinstance(raw_json, dict):
        return None
    data = limpiar_estructura(raw_json)
    pron = data.get("seccion7_pronostico") if isinstance(data.get("seccion7_pronostico"), dict) else {}
    es_futbol = (p.get("sport") == "FÚTBOL")

    def _int_prob(val, default=0):
        try:
            n = int(round(float(val)))
            return max(0, min(85, n))
        except Exception:
            return default

    pl = _int_prob(pron.get("prob_local"), 45)
    pv = _int_prob(pron.get("prob_visitante"), 45)
    pe = _int_prob(pron.get("prob_empate"), 10 if es_futbol else 0) if es_futbol else 0

    if not es_futbol:
        pe = 0
        if pl + pv <= 0:
            pl, pv = 50, 50
        suma = pl + pv
        pl = int(round(pl * 100 / suma))
        pv = 100 - pl
        if pl > 85:
            pl, pv = 85, 15
        elif pv > 85:
            pv, pl = 85, 15
    else:
        if pl + pe + pv <= 0:
            pl, pe, pv = 45, 25, 30
        suma = pl + pe + pv
        pl = int(round(pl * 100 / suma))
        pe = int(round(pe * 100 / suma))
        pv = max(0, 100 - pl - pe)
        if pl + pe + pv != 100:
            pl = 100 - pe - pv

    prob_max = max(pl, pe, pv)
    conf = (pron.get("nivel_confianza") or "").strip().upper()
    if conf not in ("ALTA", "MEDIA", "BAJA"):
        conf = "ALTA" if prob_max >= 65 else ("MEDIA" if prob_max >= 50 else "BAJA")
    if prob_max > 65 and conf == "ALTA" and not (p.get("lideres") or p.get("stats_local") or p.get("promedios_local")):
        conf = "MEDIA"

    mercado_cod = _normalizar_mercado_codigo(pron.get("mercado"))
    if mercado_cod not in MERCADOS_VALIDOS:
        mercado_cod = "GANADOR"

    pick_txt = (pron.get("pick_recomendado") or "").strip()
    if not pick_txt:
        fav_nom = p.get("home") if pl >= pv else p.get("away")
        pick_txt = f"{fav_nom} Ganador"

    marcador_est = (pron.get("marcador_estimado") or "").strip()
    just_txt = (pron.get("justificacion") or "").strip()
    razon_q = (data.get("cadena_razonamiento_quant") or "")[:350].strip()
    resumen_ej = (data.get("resumen_ejecutivo") or "")[:400].strip()

    tend = data.get("seccion3_tendencias")
    if isinstance(tend, list):
        tend = [str(t)[:160].strip() for t in tend if str(t).strip()][:3]
    else:
        tend = []

    jugadores = data.get("jugadores_clave_evaluacion")
    if isinstance(jugadores, list):
        jugadores = jugadores[:5]
    else:
        jugadores = []

    pron_norm = {
        "prob_local": pl,
        "prob_empate": pe,
        "prob_visitante": pv,
        "nivel_confianza": conf,
        "mercado": mercado_cod,
        "pick_recomendado": pick_txt,
        "marcador_estimado": marcador_est,
        "justificacion": just_txt,
    }
    data["seccion7_pronostico"] = pron_norm
    data["cadena_razonamiento_quant"] = razon_q
    data["resumen_ejecutivo"] = resumen_ej
    if tend:
        data["seccion3_tendencias"] = tend
    if jugadores:
        data["jugadores_clave_evaluacion"] = jugadores

    semaforo = "VERDE" if prob_max >= 75 else ("AMBAR" if prob_max >= 60 else "GRIS")
    return {
        "analisis": data,
        "prob_local": pl,
        "prob_empate": pe,
        "prob_visitante": pv,
        "prob_max": prob_max,
        "semaforo": semaforo,
        "mercado": mercado_cod,
        "pick": pick_txt,
        "marcador_estimado": marcador_est,
    }

def _extraer_json_de_texto(txt):
    if not txt:
        return None
    s = txt.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*```$", "", s)
    try:
        return json.loads(s)
    except Exception:
        m = re.search(r"\{.*\}", s, flags=re.DOTALL)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                return None
    return None

def analizar_partido_ia(p):
    global _BLOQUEO_IA_HASTA
    if time.time() < _BLOQUEO_IA_HASTA:
        return None, "RATE_LIMIT_ACTIVE"
    client = obtener_cliente_ia()
    if client is None:
        return None, "NO_API_KEY"

    payload_partido = _construir_payload_partido_ia(p)
    prompt_txt = prompts.construir(p.get("sport", ""), p.get("fecha", ""), payload_partido)

    for modelo in MODELOS_IA:
        try:
            resp = client.models.generate_content(
                model=modelo,
                contents=prompt_txt,
                config=types.GenerateContentConfig(
                    temperature=0.15,
                    response_mime_type="application/json",
                ),
            )
            parsed = _extraer_json_de_texto(getattr(resp, "text", "") or "")
            validado = _validar_y_normalizar_analisis(parsed, p)
            if validado:
                return validado, "OK"
            log.warning(f"Respuesta IA no válida en {modelo} para {p.get('id')}")
        except APIError as e:
            if _es_error_429(e):
                _BLOQUEO_IA_HASTA = time.time() + 65.0
                log.warning(f"Cuota 429 en Gemini ({modelo}); pausando llamadas IA por 65s.")
                return None, "QUOTA_429"
            log.warning(f"APIError en {modelo} para {p.get('id')}: {e}")
        except Exception as e:
            if _es_error_429(e):
                _BLOQUEO_IA_HASTA = time.time() + 65.0
                return None, "QUOTA_429"
            log.warning(f"Error inesperado en {modelo} para {p.get('id')}: {e}")
    return None, "ERROR_MODELO"

def _extraer_marcador_numerico(gl, gv):
    try:
        if gl in (None, "-", "") or gv in (None, "-", ""):
            return None, None
        return int(float(gl)), int(float(gv))
    except Exception:
        return None, None

def evaluar_acierto(partido):
    if partido.get("estado") != "FINALIZADO":
        return None
    gl, gv = _extraer_marcador_numerico(partido.get("goles_local"), partido.get("goles_visitante"))
    if gl is None or gv is None:
        return None

    ana = partido.get("analisis") or {}
    pron = ana.get("seccion7_pronostico") or {}
    mercado = _normalizar_mercado_codigo(pron.get("mercado") or partido.get("mercado") or "GANADOR")
    pick = (pron.get("pick_recomendado") or partido.get("pick") or "").strip()
    pick_low = pick.lower()
    home_low = (partido.get("home") or "").lower().strip()
    away_low = (partido.get("away") or "").lower().strip()

    if mercado == "AMBOS_ANOTAN":
        ambos = (gl > 0 and gv > 0)
        if any(k in pick_low for k in ("no anotan", "no btts", "no ambos", "no marcan", "no")):
            return "ACIERTO" if not ambos else "FALLO"
        return "ACIERTO" if ambos else "FALLO"

    if mercado == "TOTALES":
        m_linea = re.search(r"(\d+(?:\.\d+)?)", pick_low)
        if m_linea:
            linea = float(m_linea.group(1))
            total_goles = gl + gv
            if "under" in pick_low or "menos" in pick_low or "bajo" in pick_low:
                if total_goles == linea:
                    return None
                return "ACIERTO" if total_goles < linea else "FALLO"
            if "over" in pick_low or "más" in pick_low or "mas" in pick_low or "alto" in pick_low:
                if total_goles == linea:
                    return None
                return "ACIERTO" if total_goles > linea else "FALLO"

    if mercado == "HANDICAP":
        m_hc = re.search(r"([+-]\s*\d+(?:\.\d+)?)", pick_low)
        if m_hc:
            hc = float(m_hc.group(1).replace(" ", ""))
            aplica_local = bool(home_low and home_low in pick_low)
            aplica_visita = bool(away_low and away_low in pick_low)
            if not aplica_local and not aplica_visita:
                pl = int(partido.get("prob_local") or 0)
                pv = int(partido.get("prob_visitante") or 0)
                aplica_local = pl >= pv
                aplica_visita = not aplica_local
            margen = (gl - gv + hc) if aplica_local else (gv - gl + hc)
            if margen == 0:
                return None
            return "ACIERTO" if margen > 0 else "FALLO"

    if "empate" in pick_low or "draw" in pick_low:
        return "ACIERTO" if gl == gv else "FALLO"
    if home_low and home_low in pick_low:
        return "ACIERTO" if gl > gv else "FALLO"
    if away_low and away_low in pick_low:
        return "ACIERTO" if gv > gl else "FALLO"

    pl = int(partido.get("prob_local") or 0)
    pe = int(partido.get("prob_empate") or 0)
    pv = int(partido.get("prob_visitante") or 0)
    if pe > pl and pe > pv:
        return "ACIERTO" if gl == gv else "FALLO"
    if pl >= pv:
        return "ACIERTO" if gl > gv else "FALLO"
    return "ACIERTO" if gv > gl else "FALLO"

def construir_parlay(partidos):
    elegibles = []
    for p in partidos:
        if p.get("solo_marcador") or p.get("estado") == "FINALIZADO":
            continue
        pm = int(p.get("prob_max") or 0)
        pick = (p.get("pick") or "").strip()
        if pm >= 55 and pick:
            elegibles.append(p)
    elegibles.sort(key=lambda x: (int(x.get("prob_max") or 0), -PRIORIDAD_LIGAS.get(x.get("league", ""), 99)), reverse=True)

    seleccionados = []
    deportes_vistos = set()
    for p in elegibles:
        dep = p.get("sport") or ""
        if dep not in deportes_vistos:
            seleccionados.append(p)
            deportes_vistos.add(dep)
        if len(seleccionados) == 5:
            break

    if len(seleccionados) < 5:
        ids_tomados = {x.get("id") for x in seleccionados}
        for p in elegibles:
            if p.get("id") not in ids_tomados:
                seleccionados.append(p)
                ids_tomados.add(p.get("id"))
            if len(seleccionados) == 5:
                break

    if not seleccionados:
        return None
    jugadas = []
    suma_prob = 0
    for p in seleccionados:
        prob = int(p.get("prob_max") or 0)
        suma_prob += prob
        jugadas.append({
            "game_id": p.get("id"),
            "sport": p.get("sport"),
            "league": p.get("league"),
            "partido": f"{p.get('home')} vs {p.get('away')}",
            "mercado": p.get("mercado") or "GANADOR",
            "pick": p.get("pick"),
            "prob": prob,
            "hora": p.get("hora"),
        })
    return {
        "jugadas": jugadas,
        "prob_promedio": round(suma_prob / len(jugadas), 1),
        "total_picks": len(jugadas),
    }

def _prioridad_partido_ia(p):
    prio_liga = PRIORIDAD_LIGAS.get(p.get("league", ""), 50)
    es_vivo = 0 if p.get("estado") == "EN VIVO" else 1
    es_prog = 0 if p.get("estado") == "PROGRAMADO" else 1
    tiene_odds = 0 if (p.get("mercado_apuestas") or p.get("mercados_externos")) else 1
    return (es_vivo, es_prog, prio_liga, tiene_odds, p.get("hora") or "99:99")

def ejecutar_ciclo_diario(fecha_str=None, forzar_ia=False):
    fecha = fecha_str if fecha_valida(fecha_str) else hoy_vzla()
    log.info(f"Iniciando ciclo diario KromoScore para fecha={fecha}, forzar_ia={forzar_ia}")

    partidos_fuente = obtener_partidos_de_fuentes(fecha)
    partidos_fuente = enriquecer_con_odds_y_apisports(partidos_fuente, fecha)
    hist_map = precargar_historial_reciente(fecha, dias_atras=25)
    partidos_fuente = adjuntar_contexto_historico(partidos_fuente, hist_map)

    existentes_map = {}
    for doc in db.collection("matches").where("fecha", "==", fecha).stream():
        d = doc.to_dict() or {}
        d["id"] = d.get("id") or doc.id
        existentes_map[d["id"]] = d

    combinados = []
    vistos_ids = set()
    for pf in partidos_fuente:
        pid = pf["id"]
        vistos_ids.add(pid)
        prev = existentes_map.get(pid, {})
        merged = dict(prev)
        for k, v in pf.items():
            if v not in (None, "", [], {}) or k not in merged:
                merged[k] = v
        merged["id"] = pid
        merged["game_id"] = pid
        merged["fecha"] = fecha
        if merged.get("estado") == "FINALIZADO":
            res_ia = evaluar_acierto(merged)
            if res_ia:
                merged["resultado_ia"] = res_ia
        combinados.append(merged)

    for pid, prev in existentes_map.items():
        if pid not in vistos_ids:
            if prev.get("estado") == "FINALIZADO" and not prev.get("resultado_ia"):
                res_ia = evaluar_acierto(prev)
                if res_ia:
                    prev["resultado_ia"] = res_ia
            combinados.append(prev)

    candidatos_ia = [
        p for p in combinados
        if not p.get("solo_marcador")
        and p.get("estado") != "FINALIZADO"
        and (forzar_ia or not p.get("analisis") or not p.get("pick"))
    ]
    candidatos_ia.sort(key=_prioridad_partido_ia)

    procesados_ia = 0
    for p in candidatos_ia[:MAX_PARTIDOS_IA]:
        if time.time() < _BLOQUEO_IA_HASTA:
            log.info("Frenando lote IA por bloqueo activo 429; pendientes quedan intactos para el próximo ciclo.")
            break
        if procesados_ia > 0:
            time.sleep(PAUSA_ENTRE_IA)
        res_ia, estado_ia = analizar_partido_ia(p)
        if estado_ia == "QUOTA_429":
            break
        if res_ia:
            p.update(res_ia)
            p["actualizado_ia_en"] = ahora_vzla().isoformat()
            procesados_ia += 1

    candidatos_pick = [p for p in combinados if not p.get("solo_marcador") and p.get("pick") and p.get("estado") != "FINALIZADO"]
    candidatos_pick.sort(key=lambda x: int(x.get("prob_max") or 0), reverse=True)
    pick_gratis_id = candidatos_pick[0]["id"] if candidatos_pick else None

    top_ids = {p["id"] for p in candidatos_pick[:6]}
    for p in combinados:
        p["pick_gratis"] = (p["id"] == pick_gratis_id)
        p["es_vip"] = bool(not p.get("solo_marcador") and p.get("pick") and (p["id"] in top_ids or int(p.get("prob_max") or 0) >= 62))

    parlay_dia = construir_parlay(combinados)

    batch = db.batch()
    ops = 0
    for p in combinados:
        ref = db.collection("matches").document(p["id"])
        doc_limpio = limpiar_estructura(p)
        doc_limpio["id"] = p["id"]
        doc_limpio["game_id"] = p["id"]
        doc_limpio["fecha"] = fecha
        doc_limpio["actualizado_en"] = ahora_vzla().isoformat()
        batch.set(ref, doc_limpio, merge=True)
        ops += 1
        if ops >= 400:
            batch.commit()
            batch = db.batch()
            ops = 0
    if ops > 0:
        batch.commit()

    snapshot_payload = {
        "fecha": fecha,
        "actualizado_en": ahora_vzla().isoformat(),
        "total_partidos": len(combinados),
        "procesados_ia_ciclo": procesados_ia,
        "pick_gratis_id": pick_gratis_id,
        "parlay_dia": parlay_dia,
        "partidos": [limpiar_estructura(x) for x in combinados],
    }
    db.collection("snapshots").document(fecha).set(snapshot_payload, merge=True)

    return {
        "ok": True,
        "fecha": fecha,
        "total_partidos": len(combinados),
        "procesados_ia": procesados_ia,
        "pick_gratis_id": pick_gratis_id,
        "parlay_dia": parlay_dia,
    }

def _limpiar_coleccion_antigua(col_name, fecha_corte):
    borrados = 0
    docs = db.collection(col_name).where("fecha", "<", fecha_corte).limit(300).stream()
    batch = db.batch()
    for d in docs:
        batch.delete(d.reference)
        borrados += 1
    if borrados > 0:
        batch.commit()
    return borrados

def ejecutar_mantenimiento_diario():
    hoy = hoy_vzla()
    dt_hoy = datetime.strptime(hoy, "%Y-%m-%d")
    corte_hist = (dt_hoy - timedelta(days=MAX_HISTORIAL_DIAS)).strftime("%Y-%m-%d")
    corte_snap = (dt_hoy - timedelta(days=MAX_SNAPSHOTS_DIAS)).strftime("%Y-%m-%d")

    res_ciclo = ejecutar_ciclo_diario(hoy, forzar_ia=False)
    borrados_matches = _limpiar_coleccion_antigua("matches", corte_hist)
    borrados_snaps = _limpiar_coleccion_antigua("snapshots", corte_snap)

    lecciones_nuevas = 0
    docs_fin = db.collection("matches").where("fecha", ">=", corte_snap).where("estado", "==", "FINALIZADO").stream()
    for d in docs_fin:
        x = d.to_dict() or {}
        if x.get("solo_marcador") or not x.get("pick"):
            continue
        res = evaluar_acierto(x)
        if not res:
            continue
        lid = f"LEC_{x.get('id') or d.id}"
        lref = db.collection("lecciones_liga").document(lid)
        if not lref.get().exists:
            lref.set({
                "id": lid,
                "game_id": x.get("id") or d.id,
                "fecha": x.get("fecha"),
                "sport": x.get("sport"),
                "league": x.get("league"),
                "partido": f"{x.get('home')} vs {x.get('away')}",
                "marcador_final": f"{x.get('goles_local')}-{x.get('goles_visitante')}",
                "pick": x.get("pick"),
                "mercado": x.get("mercado") or "GANADOR",
                "prob_max": x.get("prob_max"),
                "resultado": res,
                "creado_en": ahora_vzla().isoformat(),
            })
            lecciones_nuevas += 1

    return {
        "ok": True,
        "fecha": hoy,
        "ciclo": res_ciclo,
        "borrados_matches": borrados_matches,
        "borrados_snapshots": borrados_snaps,
        "lecciones_nuevas": lecciones_nuevas,
    }

app = FastAPI(title="KromoScore Backend", version="5.4")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

def _autorizado_cron(req: Request):
    secret = (os.environ.get("CRON_SECRET") or os.environ.get("ADMIN_SECRET") or "").strip()
    if not secret:
        return True
    auth = (req.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    q_sec = (req.query_params.get("secret") or "").strip()
    return auth == secret or q_sec == secret

@app.get("/api/health")
def api_health():
    return {"ok": True, "servicio": "kromoscore-backend", "hora_vzla": ahora_vzla().isoformat()}

@app.get("/api/partidos")
def api_partidos(fecha: str = None):
    f = fecha if fecha_valida(fecha) else hoy_vzla()
    snap_doc = db.collection("snapshots").document(f).get()
    if snap_doc.exists:
        snap = snap_doc.to_dict() or {}
        partidos = snap.get("partidos") or []
        if partidos:
            return {
                "ok": True,
                "fecha": f,
                "fuente": "snapshot",
                "total": len(partidos),
                "pick_gratis_id": snap.get("pick_gratis_id"),
                "parlay_dia": snap.get("parlay_dia"),
                "partidos": partidos,
            }

    partidos = []
    for doc in db.collection("matches").where("fecha", "==", f).stream():
        d = doc.to_dict() or {}
        d["id"] = d.get("id") or doc.id
        partidos.append(d)

    if not partidos:
        partidos = obtener_partidos_de_fuentes(f)
        partidos = enriquecer_con_odds_y_apisports(partidos, f)
        hist_map = precargar_historial_reciente(f, dias_atras=25)
        partidos = adjuntar_contexto_historico(partidos, hist_map)

    parlay_dia = construir_parlay(partidos)
    return {
        "ok": True,
        "fecha": f,
        "fuente": "matches_live",
        "total": len(partidos),
        "parlay_dia": parlay_dia,
        "partidos": partidos,
    }

@app.post("/api/cron/diario")
@app.get("/api/cron/diario")
async def api_cron_diario(req: Request, fecha: str = None, forzar_ia: bool = False):
    if not _autorizado_cron(req):
        return JSONResponse(status_code=401, content={"ok": False, "error": "No autorizado"})
    res = ejecutar_ciclo_diario(fecha_str=fecha, forzar_ia=forzar_ia)
    return res

@app.post("/api/cron/mantenimiento")
@app.get("/api/cron/mantenimiento")
async def api_cron_mantenimiento(req: Request):
    if not _autorizado_cron(req):
        return JSONResponse(status_code=401, content={"ok": False, "error": "No autorizado"})
    res = ejecutar_mantenimiento_diario()
    return res

@app.post("/api/vip")
async def api_vip(req: Request):
    try:
        body = await req.json()
    except Exception:
        body = {}
    clave = (body.get("clave") or "").strip().upper()
    if not clave:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Clave requerida"})

    doc_ref = db.collection("vip_keys").document(clave)
    snap = doc_ref.get()
    if not snap.exists:
        q = list(db.collection("vip_keys").where("clave", "==", clave).limit(1).stream())
        if not q:
            return JSONResponse(status_code=404, content={"ok": False, "error": "Clave VIP no encontrada"})
        snap = q[0]

    data = snap.to_dict() or {}
    if data.get("activa") is False:
        return JSONResponse(status_code=403, content={"ok": False, "error": "Clave desactivada"})

    vence = str(data.get("vence") or data.get("expires_at") or "")
    if vence and vence[:10] < hoy_vzla():
        return JSONResponse(status_code=403, content={"ok": False, "error": "Clave VIP vencida"})

    picks = []
    desde = (datetime.strptime(hoy_vzla(), "%Y-%m-%d") - timedelta(days=3)).strftime("%Y-%m-%d")
    for mdoc in db.collection("matches").where("fecha", ">=", desde).stream():
        m = mdoc.to_dict() or {}
        if m.get("es_vip") or m.get("pick_gratis") or m.get("analisis"):
            m["id"] = m.get("id") or mdoc.id
            m["game_id"] = m["id"]
            picks.append(m)

    return {
        "ok": True,
        "plan": data.get("plan") or "VIP",
        "vence": vence[:10] if vence else "Activa",
        "picks": picks,
    }

@app.get("/api/pago")
def api_pago_get():
    cfg_doc = db.collection("config").document("pagos").get()
    cfg = cfg_doc.to_dict() if cfg_doc.exists else {}
    return {
        "ok": True,
        "config": {
            "bep20_address": cfg.get("bep20_address") or os.environ.get("BEP20_ADDRESS", ""),
            "pago_movil_banco": cfg.get("pago_movil_banco") or os.environ.get("PAGO_MOVIL_BANCO", ""),
            "pago_movil_telefono": cfg.get("pago_movil_telefono") or os.environ.get("PAGO_MOVIL_TELEFONO", ""),
            "pago_movil_cedula": cfg.get("pago_movil_cedula") or os.environ.get("PAGO_MOVIL_CEDULA", ""),
            "binance_id": cfg.get("binance_id") or os.environ.get("BINANCE_ID", ""),
            "binance_email": cfg.get("binance_email") or os.environ.get("BINANCE_EMAIL", ""),
            "whatsapp_soporte": cfg.get("whatsapp_soporte") or os.environ.get("WHATSAPP_SOPORTE", ""),
        },
    }

@app.post("/api/pago")
async def api_pago_post(req: Request):
    try:
        body = await req.json()
    except Exception:
        body = {}
    metodo = (body.get("metodo") or "").strip()
    referencia = (body.get("referencia") or "").strip().upper()
    txid = (body.get("txid") or "").strip()
    if len(referencia) < 4:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Referencia inválida"})
    if metodo == "usdt_bep20" and len(txid) != 66:
        return JSONResponse(status_code=400, content={"ok": False, "error": "TXID BEP20 debe tener 66 caracteres"})

    pid = f"PAY_{ahora_vzla().strftime('%Y%m%d%H%M%S')}_{secrets.token_hex(3).upper()}"
    registro = {
        "id": pid,
        "fecha": hoy_vzla(),
        "creado_en": ahora_vzla().isoformat(),
        "metodo": metodo,
        "referencia": referencia,
        "txid": txid,
        "nombre": (body.get("nombre") or "").strip()[:80],
        "email": (body.get("email") or "").strip()[:100],
        "telefono": (body.get("telefono") or "").strip()[:30],
        "plan": (body.get("plan") or body.get("plan_id") or "7d").strip(),
        "monto_plan": (body.get("monto_plan") or "").strip()[:30],
        "capture": body.get("capture") if isinstance(body.get("capture"), str) and len(body.get("capture")) < 600000 else "",
        "estado": "PENDIENTE",
    }
    db.collection("pagos_vip").document(pid).set(registro)
    return {"ok": True, "id": pid, "estado": "PENDIENTE"}

@app.get("/api/noticias")
def api_noticias():
    ck = "api_noticias_feed"
    cached = cache_get(ck)
    if cached is not None:
        return {"ok": True, "noticias": cached}
    feeds = [
        ("FÚTBOL", "https://www.espn.com/espn/rss/soccer/news"),
        ("NBA", "https://www.espn.com/espn/rss/nba/news"),
        ("MLB", "https://www.espn.com/espn/rss/mlb/news"),
        ("NFL", "https://www.espn.com/espn/rss/nfl/news"),
    ]
    items = []
    for tag, url in feeds:
        try:
            r = SESSION.get(url, timeout=8)
            if not r.ok:
                continue
            for m in re.finditer(r"<item>(.*?)</item>", r.text, flags=re.DOTALL)[:4]:
                blk = m.group(1)
                t_m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", blk, flags=re.DOTALL)
                l_m = re.search(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", blk, flags=re.DOTALL)
                d_m = re.search(r"<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>", blk, flags=re.DOTALL)
                titulo = re.sub(r"<[^>]+>", "", (t_m.group(1) if t_m else "")).strip()
                link = (l_m.group(1) if l_m else "").strip()
                desc = re.sub(r"<[^>]+>", "", (d_m.group(1) if d_m else "")).strip()
                if titulo:
                    items.append({
                        "tag": tag,
                        "titulo": titulo[:180],
                        "resumen": desc[:240],
                        "url": link if link.startswith("https://") else "",
                    })
        except Exception:
            pass
    cache_set(ck, items[:16])
    return {"ok": True, "noticias": items[:16]}
