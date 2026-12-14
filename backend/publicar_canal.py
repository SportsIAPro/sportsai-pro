"""KromoScore · publica en el canal de Telegram: resultados de ayer (acierto de ganador) + pick gratis + link VIP."""
import os
import sys
import json
import html
from datetime import datetime, timezone, timedelta

import requests
import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter

VZLA = timezone(timedelta(hours=-4))
WEB = "https://kromoscore.vercel.app"
info = json.loads(os.environ["FIREBASE_CREDENTIALS_JSON"])
if isinstance(info.get("private_key"), str):
    info["private_key"] = info["private_key"].replace("\\n", "\n")
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(info))
db = firestore.client()


def e(v):
    return html.escape(str(v if v is not None else ""), quote=False)


def main():
    canal = os.environ.get("TELEGRAM_CHANNEL_ID", "")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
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
        for d in sorted(fin, key=lambda x: float(x.get("prob_max", 0)), reverse=True)[:10]:
            icono = "✅" if d["resultado_ia"] == "ACIERTO" else "❌"
            lineas.append(f"{icono} {e(d.get('away'))} vs {e(d.get('home'))} · {e(d.get('prob_max', 0))}%")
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
            pick = ((d.get("analisis") or {}).get("seccion7_pronostico") or {}).get("pick_recomendado", "ver web")
            lineas.append(f"🔥 {e(d.get('away'))} vs {e(d.get('home'))} · <b>{e(d.get('prob_max', 0))}%</b> → {e(pick)}")
    else:
        lineas.append("🎁 Hoy aún no hay pick gratis publicado; revisa la web más tarde.")
    lineas += ["", f"👑 Todos los picks de alta probabilidad: {WEB}",
               "⚠️ Análisis estadístico informativo. +18. Juega con responsabilidad."]
    texto = "\n".join(lineas)[:4000]

    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": canal, "text": texto, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=15,
        )
    except requests.RequestException as err:
        detalle = str(err).replace(token, "***")
        print(f"❌ Error de red enviando mensaje a Telegram ({type(err).__name__}): {detalle}")
        sys.exit(1)

    if r.status_code != 200:
        resp_segura = r.text[:300].replace(token, "***")
        print(f"❌ Telegram respondió {r.status_code}: {resp_segura}")
        sys.exit(1)
    print("✅ Publicado")


if __name__ == "__main__":
    main()
