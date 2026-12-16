"""KromoScore · /partido/<id> — página server-side indexable por Google."""
import html
import json
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from urllib.parse import unquote, quote

from comun import get_db, config

GID_RE = re.compile(r"^[A-Za-z0-9ÚÉÍÓÁúéíóá_\-]{3,60}$")


def entero(v):
    try:
        return max(0, min(100, int(float(v))))
    except (TypeError, ValueError):
        return 0


class handler(BaseHTTPRequestHandler):
    def _html(self, code, cuerpo, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(cuerpo.encode("utf-8"))

    def do_GET(self):
        try:
            web = config().get("url_web", "https://kromoscore.vercel.app")
            gid = unquote(self.path.split("?")[0].rstrip("/").split("/partido/")[-1])
            if not GID_RE.match(gid):
                return self._html(404, f'<meta charset="utf-8"><p>Partido no encontrado. <a href="{web}">Ir a KromoScore</a></p>')
            snap = get_db().collection("matches").document(gid).get()
            if not snap.exists:
                return self._html(404, f'<meta charset="utf-8"><meta name="robots" content="noindex"><p>Este partido ya no está disponible. <a href="{web}">Ver partidos de hoy en KromoScore</a></p>')
            d = snap.to_dict() or {}
            away = html.escape(str(d.get("away", "")))
            home = html.escape(str(d.get("home", "")))
            fecha = html.escape(str(d.get("fecha", "")))
            liga = html.escape(str(d.get("league", "")))
            estado = html.escape(str(d.get("estado", "")))
            pl, pe, pv, pm = (entero(d.get(k)) for k in ("prob_local", "prob_empate", "prob_visitante", "prob_max"))
            sport_up = str(d.get("sport", "")).upper()
            futbol = any(k in sport_up for k in ("FÚTBOL", "FUTBOL", "SOCCER"))
            titulo = f"Pronóstico {away} vs {home} ({fecha}) - IA | KromoScore"
            partes = f"Local {pl}%" + (f", Empate {pe}%" if futbol else "") + f", Visitante {pv}%"
            desc = f"Análisis IA de {away} vs {home} ({fecha}): {partes}. Estadísticas y pronóstico deportivo."
            abierto = (not d.get("es_vip")) or bool(d.get("pick_gratis"))
            pick = ""
            if abierto:
                raw_pick = ((d.get("analisis") or {}).get("seccion7_pronostico") or {}).get("pick_recomendado") or d.get("pick", "")
                pick = html.escape(str(raw_pick))
            cuerpo_pick = (f'<p class="pick">🎯 Pick IA: <b>{pick}</b></p>' if pick else
                           '<p class="lock">🔒 El pick exacto y los mercados están en la Zona VIP. El porcentaje sí es público.</p>')
            url = f"{web}/partido/{quote(gid)}"
            ld = json.dumps({"@context": "https://schema.org", "@type": "SportsEvent",
                             "name": f"{d.get('away', '')} vs {d.get('home', '')}",
                             "startDate": str(d.get("fecha", "")),
                             "location": {"@type": "Place", "name": str(d.get("venue", "") or liga)},
                             "url": url}, ensure_ascii=False).replace("<", "\\u003c")
            barra_e = f'<span class="e" style="width:{pe}%"></span>' if futbol else ""
            empate = f" · Empate <b>{pe}%</b>" if futbol else ""
            pagina = f"""<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{titulo}</title>
<meta name="description" content="{html.escape(desc)}">
<link rel="canonical" href="{url}">
<meta property="og:title" content="{titulo}"><meta property="og:description" content="{html.escape(desc)}"><meta property="og:type" content="website"><meta property="og:url" content="{url}">
<script type="application/ld+json">{ld}</script>
<style>body{{font-family:Segoe UI,Roboto,sans-serif;background:#090D16;color:#F8FAFC;margin:0;padding:24px}}.box{{max-width:720px;margin:auto;background:#111827;border:1px solid #F5B800;border-radius:14px;padding:24px}}h1{{color:#F5B800;font-size:1.3em}}.bar{{display:flex;height:14px;border-radius:7px;overflow:hidden;margin:14px 0}}.l{{background:#00E676}}.e{{background:#FBBF24}}.v{{background:#FF0046}}.pick{{background:#161F33;padding:12px;border-radius:8px}}.lock{{color:#94A3B8}}a.btn{{display:inline-block;margin-top:14px;background:#F5B800;color:#000;font-weight:800;padding:10px 18px;border-radius:8px;text-decoration:none}}.pie{{color:#94A3B8;font-size:.8em;margin-top:18px}}</style>
</head><body><div class="box">
<h1>⚡ {away} vs {home}</h1>
<p>📅 {fecha} · 🏆 {liga} · Estado: {estado}</p>
<div class="bar"><span class="l" style="width:{pl}%"></span>{barra_e}<span class="v" style="width:{pv}%"></span></div>
<p>Local <b>{pl}%</b>{empate} · Visitante <b>{pv}%</b> · Confianza IA <b>{pm}%</b></p>
{cuerpo_pick}
<a class="btn" href="{web}/?partido={quote(gid)}">Ver análisis completo en KromoScore</a>
<p class="pie">© 2026 KromoScore · Análisis estadístico informativo. No garantiza resultados. +18. Juega con responsabilidad.</p>
</div></body></html>"""
            return self._html(200, pagina, cache="public, s-maxage=300, stale-while-revalidate=600")
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._html(500, "<meta charset='utf-8'><p>Error temporal. Intenta de nuevo.</p>")
