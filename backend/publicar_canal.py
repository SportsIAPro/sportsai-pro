"""KromoScore · publica en el canal de Telegram: resultados de ayer (acierto de ganador) + pick gratis + link VIP · v2.1
- Validación estricta de FIREBASE_CREDENTIALS_JSON, db y variables de entorno
- Busca analisis en matches_vip si el pick gratis está en matches sin analisis
- Orden home vs away (consistente con main.py y frontend)
- Censura de token y canal en logs/errores + reintento seguro ante 429/red
"""
import os
import re
import sys
import json
import time
import html
from datetime import datetime, timezone, timedelta

import requests
import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter

VZLA = timezone(timedelta(hours=-4))
WEB = (os.environ.get("KROMOSCORE_WEB_URL") or "https://kromoscore.vercel.app").strip()
ID_RE = re.compile(r"^[A-Za-z0-9_:-]{2,120}$")

raw_creds = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
if not raw_creds:
    print("❌ Falta FIREBASE_CREDENTIALS_JSON en variables de entorno")
    sys.exit(1)
try:
    info = json.loads(raw_creds)
    if not isinstance(info, dict):
        raise ValueError("Credenciales no es un objeto JSON")
except Exception as ex:
    print(f"❌ FIREBASE_CREDENTIALS_JSON inválido: {ex}")
    sys.exit(1)
if isinstance(info.get("private_key"), str):
    info["private_key"] = info["private_key"].replace("\\n", "\n")
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(info))
db = firestore.client()
if db is None:
    print("❌ No se pudo conectar a Firestore")
    sys.exit(1)


def e(v):
    return html.escape(str(v if v is not None else ""), quote=False)


def _censurar(txt, token, canal):
    out = str(txt or "")
    if token:
        out = out.replace(token, "***")
    if canal:
        out = out.replace(str(canal), "***")
    return out


def _pick_de_partido(d):
    """Obtiene pick_recomendado desde matches o matches_vip."""
    pick = ((d.get("analisis") or {}).get("seccion7_pronostico") or {}).get("pick_recomendado", "")
    if pick:
        return pick
    gid = str(d.get("game_id") or d.get("id") or "").strip()
    if gid and ID_RE.match(gid):
        try:
            vip = db.collection("matches_vip").document(gid).get()
            if vip.exists:
                vd = vip.to_dict() or {}
                pick = ((vd.get("analisis") or {}).get("seccion7_pronostico") or {}).get("pick_recomendado", "")
        except Exception:
            pass
    return pick or "ver web"


def main():
    canal = os.environ.get("TELEGRAM_CHANNEL_ID", "").strip()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not canal or not token:
        print("❌ Falta TELEGRAM_CHANNEL_ID o TELEGRAM_BOT_TOKEN")
        sys.exit(1)
    hoy_dt = datetime.now(VZLA)
    hoy = hoy_dt.strftime("%Y-%m-%d")
    ayer = (hoy_dt - timedelta(days=1)).strftime("%Y-%m-%d")

    fin = [
        d.to_dict()
        for d in db.collection("historial")
        .where(filter=FieldFilter("fecha", "==", ayer))
        .stream()
    ]
    fin = [d for d in fin if d.get("resultado_ia")]
    aciertos = [d for d in fin if d["resultado_ia"] == "ACIERTO"]
    lineas = ["📊 <b>KromoScore · Resumen del día</b>", ""]
    if fin:
        pct = round(100 * len(aciertos) / len(fin))
        lineas.append(f"🎯 Acierto de ganador de ayer: <b>{pct}%</b> ({len(aciertos)}/{len(fin)})")
        for d in sorted(fin, key=lambda x: float(x.get("prob_max", 0) or 0), reverse=True)[:10]:
            icono = "✅" if d["resultado_ia"] == "ACIERTO" else "❌"
            lineas.append(f"{icono} {e(d.get('home'))} vs {e(d.get('away'))} · {e(d.get('prob_max', 0))}%")
    else:
        lineas.append("🎯 Ayer sin partidos finalizados registrados.")
    lineas.append("")

    gratis = [
        d.to_dict()
        for d in db.collection("matches")
        .where(filter=FieldFilter("fecha", "==", hoy))
        .stream()
    ]
    gratis = [d for d in gratis if d.get("pick_gratis")]
    if gratis:
        lineas.append("🎁 <b>PICK GRATIS DEL DÍA</b>")
        for d in gratis[:2]:
            pick = _pick_de_partido(d)
            lineas.append(f"🔥 {e(d.get('home'))} vs {e(d.get('away'))} · <b>{e(d.get('prob_max', 0))}%</b> → {e(pick)}")
    else:
        lineas.append("🎁 Hoy aún no hay pick gratis publicado; revisa la web más tarde.")
    lineas += ["", f"👑 Todos los picks de alta probabilidad: {e(WEB)}",
               "⚠️ Análisis estadístico informativo. +18. Juega con responsabilidad."]
    texto = "\n".join(lineas)[:4000]

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": canal, "text": texto, "parse_mode": "HTML", "disable_web_page_preview": True}

    r = None
    for intento in range(3):
        try:
            r = requests.post(url, json=payload, timeout=15)
            if r.status_code == 429 and intento < 2:
                time.sleep(2 * (intento + 1))
                continue
            break
        except requests.RequestException as err:
            if intento < 2:
                time.sleep(2 * (intento + 1))
                continue
            detalle = _censurar(err, token, canal)
            print(f"❌ Error de red enviando mensaje a Telegram ({type(err).__name__}): {detalle}")
            sys.exit(1)

    if r is None or r.status_code != 200:
        status = r.status_code if r is not None else "N/A"
        resp_segura = _censurar((r.text[:300] if r is not None else ""), token, canal)
        print(f"❌ Telegram respondió {status}: {resp_segura}")
        sys.exit(1)
    print("✅ Publicado")


if __name__ == "__main__":
    main()
