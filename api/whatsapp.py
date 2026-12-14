"""KromoScore · /api/whatsapp — webhook de WhatsApp Cloud API (con firma de Meta verificada)."""
import hashlib
import hmac
import json
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from google.api_core.exceptions import AlreadyExists
from firebase_admin import firestore

from comun import (
    get_db, config, notify_whatsapp, buscar_pago_por_referencia,
    contacto_coincide, exceso_limite, seguro_igual
)

MAX_BODY = 200000


def _texto_planes(cfg):
    planes = cfg.get("planes") or []
    web = cfg.get("url_web", "")
    if planes:
        lineas = ["👑 *Planes VIP KromoScore:*"]
        for p in planes:
            nombre = p.get("nombre") or p.get("id", "VIP")
            dias = p.get("dias", "")
            monto = p.get("monto_usdt", "")
            lineas.append(f"• *{nombre}* ({dias} días): *{monto} USDT*")
        lineas.append(f"\nPaga por USDT BEP20, Binance o Pago Móvil en {web}")
        return "\n".join(lineas)
    return (
        f"👑 KromoScore VIP: {cfg.get('monto_usdt', 5)} USDT por {cfg.get('dias_vip', 30)} días. "
        f"Paga en {web}"
    )


def _normalizar_ref(texto):
    limpio = re.sub(r"^(?:/clave|clave|referencia|ref)[:\s#-]*", "", texto.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", limpio).strip().upper()


class handler(BaseHTTPRequestHandler):
    def _text(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(str(body).encode("utf-8"))

    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        token = os.environ.get("WHATSAPP_VERIFY_TOKEN", "")
        if (
            token
            and q.get("hub.mode", [""])[0] == "subscribe"
            and seguro_igual(q.get("hub.verify_token", [""])[0], token)
        ):
            return self._text(200, q.get("hub.challenge", [""])[0])
        return self._text(403, "forbidden")

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
            if n < 0 or n > MAX_BODY:
                return self._text(200, "EVENT_RECEIVED")
            raw = self.rfile.read(n) if n else b"{}"
            secreto = os.environ.get("WHATSAPP_APP_SECRET", "")
            firma = self.headers.get("X-Hub-Signature-256", "")
            esperado = "sha256=" + hmac.new(secreto.encode("utf-8"), raw, hashlib.sha256).hexdigest() if secreto else ""
            if not secreto or not hmac.compare_digest(firma.encode("utf-8"), esperado.encode("utf-8")):
                return self._text(403, "forbidden")

            data = json.loads(raw or b"{}")
            if not isinstance(data, dict):
                return self._text(200, "EVENT_RECEIVED")

            db = get_db()
            cfg = config()
            for entry in data.get("entry", []):
                for ch in entry.get("changes", []):
                    for msg in (ch.get("value") or {}).get("messages", []):
                        mid = str(msg.get("id", ""))
                        origen = str(msg.get("from", ""))
                        if not mid or not origen:
                            continue
                        mid_doc = re.sub(r"[^A-Za-z0-9._\-]", "_", mid)[:120]
                        try:
                            db.collection("wa_procesados").document(mid_doc).create({"t": firestore.SERVER_TIMESTAMP})
                        except AlreadyExists:
                            continue
                        if exceso_limite(db, "wa", origen, 15, 600):
                            continue
                        if msg.get("type") != "text":
                            notify_whatsapp(origen, "🤖 KromoScore: por ahora solo leo texto. Escribe 'precio' o tu referencia de pago.")
                            continue
                        texto = ((msg.get("text") or {}).get("body") or "").strip()[:200]
                        bajo = texto.lower()
                        ref_candidata = _normalizar_ref(texto)
                        p = buscar_pago_por_referencia(db, ref_candidata) if len(ref_candidata) >= 4 else None
                        if p and contacto_coincide(p, origen):
                            if p.get("estado") == "APROBADO" and p.get("clave"):
                                notify_whatsapp(
                                    origen,
                                    f"👑 KromoScore: tu clave VIP es {p['clave']} (vence {p.get('clave_vence', 'ver web')}). Ingresa en {cfg.get('url_web')}",
                                )
                            elif p.get("estado") == "RECHAZADO":
                                notify_whatsapp(
                                    origen,
                                    f"❌ KromoScore: tu pago ref {ref_candidata} fue rechazado ({p.get('motivo') or 'No verificado'}). Escríbenos para revisarlo.",
                                )
                            else:
                                notify_whatsapp(origen, f"⏳ Tu pago está {p.get('estado')}. Te avisaremos al aprobarse.")
                        elif any(k in bajo for k in ("precio", "cuanto", "costo", "vip", "plan")):
                            notify_whatsapp(origen, _texto_planes(cfg))
                        elif any(k in bajo for k in ("clave", "referencia")):
                            notify_whatsapp(origen, "🔑 Escribe aquí solo tu número de referencia, desde el mismo WhatsApp con el que reportaste el pago.")
                        else:
                            notify_whatsapp(origen, "🤖 KromoScore: recibimos tu mensaje. Escribe 'precio' o tu referencia de pago. Un humano te atiende en horario laboral.")
            return self._text(200, "EVENT_RECEIVED")
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return self._text(200, "EVENT_RECEIVED")
