import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

TZ_VZLA = timezone(timedelta(hours=-4))


def _crear_sesion_http(reintentos: int = 2, timeout_def: int = 12) -> requests.Session:
    sesion = requests.Session()
    retry = Retry(
        total=reintentos,
        backoff_factor=0.6,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    sesion.mount("https://", adapter)
    sesion.mount("http://", adapter)
    sesion.headers.update({"User-Agent": "KromoScore-Fuentes/7.4"})
    sesion.request = _envolver_timeout(sesion.request, timeout_def)  # type: ignore[method-assign]
    return sesion


def _envolver_timeout(fn, timeout_def: int):
    def _wrapped(method, url, **kwargs):
        if "timeout" not in kwargs:
            kwargs["timeout"] = timeout_def
        return fn(method, url, **kwargs)
    return _wrapped


HTTP = _crear_sesion_http(reintentos=2, timeout_def=12)

TSDB_BASE = "https://www.thesportsdb.com/api/v1/json/3"
ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports"
THE_ODDS_API_BASE = "https://api.the-odds-api.com/v4/sports"
API_SPORTS_BASEBALL_BASE = "https://v1.baseball.api-sports.io"

TSDB_LIGA_LVBP = "4714"
TSDB_LIGA_LMB = "4424"
TSDB_LIGA_MLB = "4424"

ESPN_ENDPOINTS: Dict[str, str] = {
    "NBA": f"{ESPN_BASE}/basketball/nba/scoreboard",
    "MLB": f"{ESPN_BASE}/baseball/mlb/scoreboard",
    "NHL": f"{ESPN_BASE}/hockey/nhl/scoreboard",
    "NFL": f"{ESPN_BASE}/football/nfl/scoreboard",
    "EPL": f"{ESPN_BASE}/soccer/eng.1/scoreboard",
    "LALIGA": f"{ESPN_BASE}/soccer/esp.1/scoreboard",
    "SERIEA": f"{ESPN_BASE}/soccer/ita.1/scoreboard",
    "BUNDESLIGA": f"{ESPN_BASE}/soccer/ger.1/scoreboard",
    "LIGUE1": f"{ESPN_BASE}/soccer/fra.1/scoreboard",
    "UCL": f"{ESPN_BASE}/soccer/uefa.champions/scoreboard",
    "UEL": f"{ESPN_BASE}/soccer/uefa.europa/scoreboard",
    "LIGA_MX": f"{ESPN_BASE}/soccer/mex.1/scoreboard",
    "LIBERTADORES": f"{ESPN_BASE}/soccer/conmebol.libertadores/scoreboard",
    "COPA_AMERICA": f"{ESPN_BASE}/soccer/conmebol.america/scoreboard",
    "WC_QUALIFIERS": f"{ESPN_BASE}/soccer/fifa.worldq.conmebol/scoreboard",
    "WC_Q_UEFA": f"{ESPN_BASE}/soccer/fifa.worldq.uefa/scoreboard",
    "WC_Q_CONCACAF": f"{ESPN_BASE}/soccer/fifa.worldq.concacaf/scoreboard",
    "FIFA_FRIENDLY": f"{ESPN_BASE}/soccer/fifa.friendly/scoreboard",
    "WORLD_CUP": f"{ESPN_BASE}/soccer/fifa.world/scoreboard",
}

ODDS_SPORT_KEYS: Dict[str, str] = {
    "NBA": "basketball_nba",
    "MLB": "baseball_mlb",
    "NHL": "icehockey_nhl",
    "NFL": "americanfootball_nfl",
    "EPL": "soccer_epl",
    "LALIGA": "soccer_spain_la_liga",
    "SERIEA": "soccer_italy_serie_a",
    "BUNDESLIGA": "soccer_germany_bundesliga",
    "LIGUE1": "soccer_france_ligue_one",
    "UCL": "soccer_uefa_champs_league",
    "UEL": "soccer_uefa_europa_league",
    "LIGA_MX": "soccer_mexico_ligamx",
    "LIBERTADORES": "soccer_conmebol_copa_libertadores",
}

DEPORTE_POR_LIGA: Dict[str, str] = {
    "EPL": "Fútbol",
    "LALIGA": "Fútbol",
    "SERIEA": "Fútbol",
    "BUNDESLIGA": "Fútbol",
    "LIGUE1": "Fútbol",
    "UCL": "Fútbol",
    "UEL": "Fútbol",
    "LIGA_MX": "Fútbol",
    "LIBERTADORES": "Fútbol",
    "COPA_AMERICA": "Fútbol",
    "WC_QUALIFIERS": "Fútbol",
    "WC_Q_UEFA": "Fútbol",
    "WC_Q_CONCACAF": "Fútbol",
    "FIFA_FRIENDLY": "Fútbol",
    "WORLD_CUP": "Fútbol",
    "NBA": "NBA",
    "MLB": "MLB",
    "LVBP": "LVBP",
    "NHL": "NHL",
    "NFL": "NFL",
}

NOMBRE_LIGA: Dict[str, str] = {
    "EPL": "Premier League",
    "LALIGA": "La Liga",
    "SERIEA": "Serie A",
    "BUNDESLIGA": "Bundesliga",
    "LIGUE1": "Ligue 1",
    "UCL": "Champions League",
    "UEL": "Europa League",
    "LIGA_MX": "Liga MX",
    "LIBERTADORES": "Copa Libertadores",
    "COPA_AMERICA": "Copa América",
    "WC_QUALIFIERS": "Eliminatorias CONMEBOL",
    "WC_Q_UEFA": "Eliminatorias UEFA",
    "WC_Q_CONCACAF": "Eliminatorias CONCACAF",
    "FIFA_FRIENDLY": "Amistosos Internacionales",
    "WORLD_CUP": "Copa del Mundo FIFA",
    "NBA": "NBA",
    "MLB": "MLB",
    "LVBP": "LVBP (Liga Venezolana)",
    "NHL": "NHL",
    "NFL": "NFL",
}

ALIAS_EQUIPOS: Dict[str, str] = {
    "navegantes del magallanes": "Magallanes",
    "magallanes": "Magallanes",
    "leones del caracas": "Leones",
    "leones": "Leones",
    "cardenales de lara": "Cardenales",
    "cardenales": "Cardenales",
    "tigres de aragua": "Tigres",
    "tigres": "Tigres",
    "tiburones de la guaira": "Tiburones",
    "tiburones": "Tiburones",
    "aguilas del zulia": "Águilas",
    "águilas del zulia": "Águilas",
    "aguilas": "Águilas",
    "águilas": "Águilas",
    "caribes de anzoategui": "Caribes",
    "caribes de anzoátegui": "Caribes",
    "caribes": "Caribes",
    "bravos de margarita": "Bravos",
    "bravos": "Bravos",
}

_CACHE_MEMORIA: Dict[str, Tuple[float, Any]] = {}


def _cache_get(clave: str, ttl_seg: int = 300) -> Optional[Any]:
    item = _CACHE_MEMORIA.get(clave)
    if not item:
        return None
    ts, val = item
    if (time.time() - ts) > ttl_seg:
        return None
    return val


def _cache_set(clave: str, val: Any) -> None:
    _CACHE_MEMORIA[clave] = (time.time(), val)


def _normalizar_texto(t: str) -> str:
    s = (t or "").strip().lower()
    s = re.sub(r"[^a-z0-9áéíóúñü\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return ALIAS_EQUIPOS.get(s, t.strip() if t else "")


def _clave_match(local: str, visita: str, fecha_iso: str = "") -> str:
    l = re.sub(r"[^a-z0-9]", "", _normalizar_texto(local).lower())
    v = re.sub(r"[^a-z0-9]", "", _normalizar_texto(visita).lower())
    f = (fecha_iso or "")[:10]
    return f"{l}_vs_{v}_{f}"


def _escudo_fallback(equipo: str, deporte: str) -> str:
    etiqueta = urllib.parse.quote((equipo or "KS")[:3].upper())
    color = "F5B800" if deporte in ("MLB", "LVBP", "NBA") else "1E293B"
    return f"https://ui-avatars.com/api/?name={etiqueta}&background={color}&color=070A0F&size=64&bold=true"


def _a_entero_seguro(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(float(str(val).strip()))
    except Exception:
        return None


def _parsear_fecha_utc(fecha_str: str) -> Optional[datetime]:
    if not fecha_str:
        return None
    s = str(fecha_str).strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[: len(fmt)], fmt)
            return dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
    return None


def _formatear_hora_vzla(dt_utc: Optional[datetime], hora_texto_fallback: str = "") -> Tuple[str, str]:
    if dt_utc:
        dt_ve = dt_utc.astimezone(TZ_VZLA)
        return dt_ve.strftime("%Y-%m-%d"), dt_ve.strftime("%I:%M %p")
    ahora_ve = datetime.now(TZ_VZLA)
    return ahora_ve.strftime("%Y-%m-%d"), (hora_texto_fallback or "07:00 PM")


def _temporadas_lvbp_candidatas(ahora_ve: Optional[datetime] = None) -> List[str]:
    ref = ahora_ve or datetime.now(TZ_VZLA)
    anio = ref.year
    mes = ref.month
    if mes >= 9:
        principal = f"{anio}-{anio + 1}"
        respaldo = f"{anio - 1}-{anio}"
    else:
        principal = f"{anio - 1}-{anio}"
        respaldo = f"{anio - 2}-{anio - 1}"
    candidatas: List[str] = []
    for t in (principal, str(anio), respaldo, str(anio - 1)):
        if t and t not in candidatas:
            candidatas.append(t)
    return candidatas


def _mapear_estado_espn(status_obj: Dict[str, Any]) -> Tuple[str, str]:
    tipo = (status_obj or {}).get("type") or {}
    estado_raw = (tipo.get("name") or tipo.get("state") or "").upper()
    desc = tipo.get("shortDetail") or tipo.get("detail") or ""
    if "FINAL" in estado_raw or estado_raw in ("STATUS_FINAL", "POST", "STATUS_FULL_TIME"):
        return "FINALIZADO", desc or "Finalizado"
    if "IN_PROGRESS" in estado_raw or estado_raw in ("STATUS_IN_PROGRESS", "IN", "LIVE", "STATUS_HALFTIME"):
        return "EN_JUEGO", desc or "En vivo"
    return "PENDIENTE", desc or "Programado"


def _calcular_metricas_desde_historial(
    equipo: str,
    rival: str,
    eventos_previos: List[Dict[str, Any]],
    es_local_actual: bool = True,
) -> Dict[str, Any]:
    eq_norm = _normalizar_texto(equipo).lower()
    rv_norm = _normalizar_texto(rival).lower()

    ult5: List[str] = []
    gf_lista: List[int] = []
    ga_lista: List[int] = []
    home_gf: List[int] = []
    home_ga: List[int] = []
    away_gf: List[int] = []
    away_ga: List[int] = []
    h2h_res: List[str] = []

    for ev in eventos_previos:
        loc = _normalizar_texto(ev.get("local", "")).lower()
        vis = _normalizar_texto(ev.get("visita", "")).lower()
        sl = _a_entero_seguro(ev.get("goles_local"))
        sv = _a_entero_seguro(ev.get("goles_visita"))
        if sl is None or sv is None:
            continue

        participa_loc = eq_norm and (eq_norm in loc or loc in eq_norm)
        participa_vis = eq_norm and (eq_norm in vis or vis in eq_norm)
        if not participa_loc and not participa_vis:
            continue

        a_favor = sl if participa_loc else sv
        en_contra = sv if participa_loc else sl

        gf_lista.append(a_favor)
        ga_lista.append(en_contra)
        if participa_loc:
            home_gf.append(a_favor)
            home_ga.append(en_contra)
        else:
            away_gf.append(a_favor)
            away_ga.append(en_contra)

        if a_favor > en_contra:
            ult5.append("G")
        elif a_favor < en_contra:
            ult5.append("P")
        else:
            ult5.append("E")

        rival_presente = rv_norm and (
            (participa_loc and (rv_norm in vis or vis in rv_norm))
            or (participa_vis and (rv_norm in loc or loc in rv_norm))
        )
        if rival_presente and len(h2h_res) < 5:
            h2h_res.append("G" if a_favor > en_contra else ("P" if a_favor < en_contra else "E"))

    ult5_recientes = ult5[-5:]
    gf5 = gf_lista[-5:]
    ga5 = ga_lista[-5:]

    prom_anotado = round(sum(gf5) / len(gf5), 2) if gf5 else 0.0
    prom_permitido = round(sum(ga5) / len(ga5), 2) if ga5 else 0.0
    split_gf = home_gf[-5:] if es_local_actual else away_gf[-5:]
    split_ga = home_ga[-5:] if es_local_actual else away_ga[-5:]
    prom_split_anotado = round(sum(split_gf) / len(split_gf), 2) if split_gf else prom_anotado
    prom_split_permitido = round(sum(split_ga) / len(split_ga), 2) if split_ga else prom_permitido

    return {
        "ultimos_5": ult5_recientes,
        "racha_texto": "".join(ult5_recientes) if ult5_recientes else "N/D",
        "prom_anotado_5": prom_anotado,
        "prom_permitido_5": prom_permitido,
        "prom_split_anotado": prom_split_anotado,
        "prom_split_permitido": prom_split_permitido,
        "h2h_ultimos": h2h_res,
    }


def _consultar_espn_liga(liga: str, fecha_yyyymmdd: Optional[str] = None) -> List[Dict[str, Any]]:
    url = ESPN_ENDPOINTS.get(liga)
    if not url:
        return []
    clave = f"espn:{liga}:{fecha_yyyymmdd or 'hoy'}"
    cached = _cache_get(clave, ttl_seg=180)
    if cached is not None:
        return cached

    params: Dict[str, str] = {}
    if fecha_yyyymmdd:
        params["dates"] = re.sub(r"[^0-9]", "", fecha_yyyymmdd)[:8]

    partidos: List[Dict[str, Any]] = []
    try:
        resp = HTTP.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()
        eventos = data.get("events") or []
        deporte = DEPORTE_POR_LIGA.get(liga, "Fútbol")
        nombre_liga = NOMBRE_LIGA.get(liga, liga)

        for ev in eventos:
            competitions = ev.get("competitions") or []
            comp = competitions[0] if competitions else {}
            competitors = comp.get("competitors") or []
            if len(competitors) < 2:
                continue

            local_c = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
            visita_c = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

            loc_team = local_c.get("team") or {}
            vis_team = visita_c.get("team") or {}

            local_nombre = _normalizar_texto(loc_team.get("displayName") or loc_team.get("shortDisplayName") or "Local")
            visita_nombre = _normalizar_texto(vis_team.get("displayName") or vis_team.get("shortDisplayName") or "Visita")

            dt_utc = _parsear_fecha_utc(comp.get("date") or ev.get("date") or "")
            fecha_ve, hora_ve = _formatear_hora_vzla(dt_utc)

            estado, detalle_estado = _mapear_estado_espn(comp.get("status") or ev.get("status") or {})
            goles_local = _a_entero_seguro(local_c.get("score")) if estado != "PENDIENTE" else None
            goles_visita = _a_entero_seguro(visita_c.get("score")) if estado != "PENDIENTE" else None

            lesiones_local: List[Dict[str, str]] = []
            lesiones_visita: List[Dict[str, str]] = []
            for side_c, dest_list in ((local_c, lesiones_local), (visita_c, lesiones_visita)):
                for inj in (side_c.get("injuries") or [])[:6]:
                    ath = inj.get("athlete") or {}
                    nombre_jug = ath.get("displayName") or ath.get("fullName") or ""
                    estado_jug = (inj.get("status") or inj.get("type", {}).get("description") or "FUERA").upper()
                    if nombre_jug:
                        dest_list.append({"jugador": nombre_jug, "estado": estado_jug})

            escudo_local = loc_team.get("logo") or _escudo_fallback(local_nombre, deporte)
            escudo_visita = vis_team.get("logo") or _escudo_fallback(visita_nombre, deporte)

            partidos.append(
                {
                    "id": str(ev.get("id") or _clave_match(local_nombre, visita_nombre, fecha_ve)),
                    "liga": liga,
                    "nombre_liga": nombre_liga,
                    "deporte": deporte,
                    "local": local_nombre,
                    "visita": visita_nombre,
                    "escudo_local": escudo_local,
                    "escudo_visita": escudo_visita,
                    "fecha": fecha_ve,
                    "hora": hora_ve,
                    "estado": estado,
                    "detalle_estado": detalle_estado,
                    "goles_local": goles_local,
                    "goles_visita": goles_visita,
                    "lesiones_local": lesiones_local,
                    "lesiones_visita": lesiones_visita,
                    "fuente": "espn",
                }
            )
    except Exception as exc:
        print(f"[FUENTES] Error ESPN {liga}: {exc}")

    _cache_set(clave, partidos)
    return partidos


def _cargar_lvbp_tsdb(fecha_objetivo: Optional[str] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    ahora_ve = datetime.now(TZ_VZLA)
    fecha_ref = fecha_objetivo or ahora_ve.strftime("%Y-%m-%d")
    clave = f"tsdb_lvbp:{fecha_ref}"
    cached = _cache_get(clave, ttl_seg=300)
    if cached is not None:
        return cached

    eventos_todos: List[Dict[str, Any]] = []
    temporadas = _temporadas_lvbp_candidatas(ahora_ve)

    for temp in temporadas:
        try:
            resp = HTTP.get(f"{TSDB_BASE}/eventsseason.php", params={"id": TSDB_LIGA_LVBP, "s": temp})
            resp.raise_for_status()
            evs = (resp.json() or {}).get("events") or []
            if evs:
                eventos_todos.extend(evs)
                if len(eventos_todos) >= 35:
                    break
        except Exception as exc:
            print(f"[FUENTES] LVBP TSDB temporada {temp}: {exc}")

    if not eventos_todos:
        for ep in ("eventspastleague.php", "eventsnextleague.php"):
            try:
                resp = HTTP.get(f"{TSDB_BASE}/{ep}", params={"id": TSDB_LIGA_LVBP})
                resp.raise_for_status()
                evs = (resp.json() or {}).get("events") or []
                if evs:
                    eventos_todos.extend(evs)
            except Exception as exc:
                print(f"[FUENTES] LVBP TSDB {ep}: {exc}")

    partidos_dia: List[Dict[str, Any]] = []
    historial_limpio: List[Dict[str, Any]] = []

    for ev in eventos_todos:
        local_raw = ev.get("strHomeTeam") or ""
        visita_raw = ev.get("strAwayTeam") or ""
        if not local_raw or not visita_raw:
            continue

        local_nom = _normalizar_texto(local_raw)
        visita_nom = _normalizar_texto(visita_raw)

        fecha_ev = (ev.get("dateEvent") or "")[:10]
        hora_ev = ev.get("strTime") or ""
        dt_utc = _parsear_fecha_utc(f"{fecha_ev} {hora_ev}".strip()) if fecha_ev else None
        fecha_ve, hora_ve = _formatear_hora_vzla(dt_utc, hora_ev or "07:00 PM")

        gl = _a_entero_seguro(ev.get("intHomeScore"))
        gv = _a_entero_seguro(ev.get("intAwayScore"))
        estado_raw = (ev.get("strStatus") or "").upper()

        if gl is not None and gv is not None and ("FT" in estado_raw or "FINAL" in estado_raw or fecha_ve < fecha_ref):
            estado = "FINALIZADO"
            detalle = "Finalizado"
        elif "LIVE" in estado_raw or "IN" in estado_raw:
            estado = "EN_JUEGO"
            detalle = estado_raw
        else:
            estado = "PENDIENTE"
            detalle = "Programado"

        item = {
            "id": str(ev.get("idEvent") or _clave_match(local_nom, visita_nom, fecha_ve)),
            "liga": "LVBP",
            "nombre_liga": NOMBRE_LIGA["LVBP"],
            "deporte": "LVBP",
            "local": local_nom,
            "visita": visita_nom,
            "escudo_local": ev.get("strHomeTeamBadge") or _escudo_fallback(local_nom, "LVBP"),
            "escudo_visita": ev.get("strAwayTeamBadge") or _escudo_fallback(visita_nom, "LVBP"),
            "fecha": fecha_ve,
            "hora": hora_ve,
            "estado": estado,
            "detalle_estado": detalle,
            "goles_local": gl if estado != "PENDIENTE" else None,
            "goles_visita": gv if estado != "PENDIENTE" else None,
            "lesiones_local": [],
            "lesiones_visita": [],
            "fuente": "thesportsdb_lvbp",
        }

        if estado == "FINALIZADO" and gl is not None and gv is not None and fecha_ve <= fecha_ref:
            historial_limpio.append(
                {
                    "local": local_nom,
                    "visita": visita_nom,
                    "goles_local": gl,
                    "goles_visita": gv,
                    "fecha": fecha_ve,
                }
            )

        if fecha_ve == fecha_ref or (not fecha_objetivo and estado in ("PENDIENTE", "EN_JUEGO")):
            partidos_dia.append(item)

    if not partidos_dia and eventos_todos:
        pendientes_o_recientes = [
            {
                "id": str(ev.get("idEvent") or _clave_match(_normalizar_texto(ev.get("strHomeTeam", "")), _normalizar_texto(ev.get("strAwayTeam", "")), fecha_ref)),
                "liga": "LVBP",
                "nombre_liga": NOMBRE_LIGA["LVBP"],
                "deporte": "LVBP",
                "local": _normalizar_texto(ev.get("strHomeTeam") or "Local"),
                "visita": _normalizar_texto(ev.get("strAwayTeam") or "Visita"),
                "escudo_local": ev.get("strHomeTeamBadge") or _escudo_fallback(_normalizar_texto(ev.get("strHomeTeam") or "LOC"), "LVBP"),
                "escudo_visita": ev.get("strAwayTeamBadge") or _escudo_fallback(_normalizar_texto(ev.get("strAwayTeam") or "VIS"), "LVBP"),
                "fecha": fecha_ref,
                "hora": "07:00 PM",
                "estado": "PENDIENTE",
                "detalle_estado": "Programado",
                "goles_local": None,
                "goles_visita": None,
                "lesiones_local": [],
                "lesiones_visita": [],
                "fuente": "thesportsdb_lvbp",
            }
            for ev in eventos_todos[-4:]
            if ev.get("strHomeTeam") and ev.get("strAwayTeam")
        ]
        partidos_dia = pendientes_o_recientes

    resultado = (partidos_dia, historial_limpio)
    _cache_set(clave, resultado)
    return resultado


def _enriquecer_con_odds(partidos: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    api_key = os.environ.get("THE_ODDS_API_KEY", "").strip()
    if not api_key or not partidos:
        return partidos

    ligas_presentes = sorted({p.get("liga") for p in partidos if p.get("liga") in ODDS_SPORT_KEYS})
    mapa_cuotas: Dict[str, Dict[str, Any]] = {}

    for liga in ligas_presentes[:6]:
        sport_key = ODDS_SPORT_KEYS[liga]
        clave = f"odds:{sport_key}"
        cached = _cache_get(clave, ttl_seg=600)
        eventos_odds = cached
        if eventos_odds is None:
            try:
                resp = HTTP.get(
                    f"{THE_ODDS_API_BASE}/{sport_key}/odds",
                    params={
                        "apiKey": api_key,
                        "regions": "us,eu",
                        "markets": "h2h,spreads,totals",
                        "oddsFormat": "decimal",
                    },
                )
                if resp.status_code == 200:
                    eventos_odds = resp.json() or []
                    _cache_set(clave, eventos_odds)
                else:
                    eventos_odds = []
            except Exception:
                eventos_odds = []

        for ev in eventos_odds or []:
            ht = _normalizar_texto(ev.get("home_team") or "")
            at = _normalizar_texto(ev.get("away_team") or "")
            if not ht or not at:
                continue
            cuotas_extraidas: Dict[str, Any] = {}
            for bm in (ev.get("bookmakers") or [])[:3]:
                for mkt in bm.get("markets") or []:
                    mkey = mkt.get("key")
                    outcomes = mkt.get("outcomes") or []
                    if mkey == "h2h" and len(outcomes) >= 2:
                        for oc in outcomes:
                            oname = _normalizar_texto(oc.get("name") or "")
                            if oname == ht:
                                cuotas_extraidas["cuota_local"] = oc.get("price")
                            elif oname == at:
                                cuotas_extraidas["cuota_visita"] = oc.get("price")
                            elif oname.lower() in ("draw", "empate"):
                                cuotas_extraidas["cuota_empate"] = oc.get("price")
                    elif mkey == "totals" and outcomes and "linea_total" not in cuotas_extraidas:
                        oc0 = outcomes[0]
                        if oc0.get("point") is not None:
                            cuotas_extraidas["linea_total"] = oc0.get("point")
                    elif mkey == "spreads" and outcomes and "linea_spread" not in cuotas_extraidas:
                        for oc in outcomes:
                            if _normalizar_texto(oc.get("name") or "") == ht and oc.get("point") is not None:
                                cuotas_extraidas["linea_spread"] = oc.get("point")
                                break
            if cuotas_extraidas:
                mapa_cuotas[_clave_match(ht, at, "")] = cuotas_extraidas

    for p in partidos:
        llave_sin_fecha = _clave_match(p.get("local", ""), p.get("visita", ""), "")
        if llave_sin_fecha in mapa_cuotas:
            p["cuotas"] = mapa_cuotas[llave_sin_fecha]
    return partidos


def obtener_partidos_y_contexto(
    ligas: Optional[List[str]] = None,
    fecha_yyyymmdd: Optional[str] = None,
    incluir_historial_previo: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    ligas_objetivo = ligas or [
        "LVBP",
        "MLB",
        "NBA",
        "EPL",
        "LALIGA",
        "SERIEA",
        "BUNDESLIGA",
        "LIGUE1",
        "UCL",
        "UEL",
        "LIGA_MX",
        "LIBERTADORES",
        "NHL",
        "NFL",
    ]

    todos_partidos: List[Dict[str, Any]] = []
    historial_por_liga: Dict[str, List[Dict[str, Any]]] = {}

    if "LVBP" in ligas_objetivo:
        lvbp_hoy, lvbp_hist = _cargar_lvbp_tsdb(fecha_yyyymmdd)
        todos_partidos.extend(lvbp_hoy)
        historial_por_liga["LVBP"] = lvbp_hist

    for liga in ligas_objetivo:
        if liga == "LVBP":
            continue
        p_hoy = _consultar_espn_liga(liga, fecha_yyyymmdd)
        todos_partidos.extend(p_hoy)

        if incluir_historial_previo:
            hist_liga: List[Dict[str, Any]] = []
            try:
                base_dt = (
                    datetime.strptime(re.sub(r"[^0-9]", "", fecha_yyyymmdd)[:8], "%Y%m%d")
                    if fecha_yyyymmdd
                    else datetime.now(TZ_VZLA)
                )
            except Exception:
                base_dt = datetime.now(TZ_VZLA)

            for dias_atras in (1, 2, 3, 5, 7):
                f_prev = (base_dt - timedelta(days=dias_atras)).strftime("%Y%m%d")
                p_prev = _consultar_espn_liga(liga, f_prev)
                for ev in p_prev:
                    if ev.get("estado") == "FINALIZADO" and ev.get("goles_local") is not None and ev.get("goles_visita") is not None:
                        hist_liga.append(
                            {
                                "local": ev["local"],
                                "visita": ev["visita"],
                                "goles_local": ev["goles_local"],
                                "goles_visita": ev["goles_visita"],
                                "fecha": ev.get("fecha", ""),
                            }
                        )
                if len(hist_liga) >= 40:
                    break
            historial_por_liga[liga] = hist_liga

    vistos: set = set()
    partidos_unicos: List[Dict[str, Any]] = []
    for p in todos_partidos:
        clave_u = _clave_match(p.get("local", ""), p.get("visita", ""), p.get("fecha", ""))
        if clave_u in vistos:
            continue
        vistos.add(clave_u)

        liga_p = p.get("liga", "")
        hist_p = historial_por_liga.get(liga_p, [])
        m_local = _calcular_metricas_desde_historial(p.get("local", ""), p.get("visita", ""), hist_p, es_local_actual=True)
        m_visita = _calcular_metricas_desde_historial(p.get("visita", ""), p.get("local", ""), hist_p, es_local_actual=False)

        p["metricas_local"] = m_local
        p["metricas_visita"] = m_visita
        p["tendencia_local"] = m_local["racha_texto"]
        p["tendencia_visita"] = m_visita["racha_texto"]
        p["h2h_resumen"] = m_local["h2h_ultimos"]
        partidos_unicos.append(p)

    partidos_unicos = _enriquecer_con_odds(partidos_unicos)
    return partidos_unicos, historial_por_liga
