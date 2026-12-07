"""
KromoScore · API de pagos
- GET  /api/pago        → devuelve la configuración de pago (pública)
- POST /api/pago        → reporta un pago (genera token único para deep link)
"""
import json, os, secrets, re
from datetime import datetime, timezone
from comun import get_db, limpiar, ahora

# ---------- helpers ----------
def _json(body, status=200):
    return (json.dumps(body, ensure_ascii=False), status, {"Content-Type": "application/json; charset=utf-8"})

def _cors(headers=None):
    h = {"Access-Control-Allow-Origin": os.environ.get("ALLOWED_ORIGINS", "*"),
         "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
         "Access-Control-Allow-Headers": "Content-Type"}
    if headers: h.update(headers)
    return h

def _validar_img(data_url):
    if not data_url: return None
    if not data_url.startswith("data:image/"): return None
    if len(data_url) > 450_000: return None
    return data_url

# ---------- GET: configuración pública ----------
def handler_get():
    try:
        with open("pagos_config.json", "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return _json({"ok": True, "config": cfg}, headers=_cors())
    except Exception as e:
        return _json({"ok": False, "error": str(e)}, 500, _cors())

# ---------- POST: reportar pago ----------
def handler_post(body):
    try:
        if not body:
            return _json({"ok": False, "error": "Cuerpo vacío"}, 400, _cors())

        metodo     = limpiar(body.get("metodo", ""))
        referencia = limpiar(body.get("referencia", ""))
        txid       = limpiar(body.get("txid", ""))
        nombre     = limpiar(body.get("nombre", ""))
        email      = limpiar(body.get("email", ""))
        telefono   = limpiar(body.get("telefono", ""))
        capture    = _validar_img(body.get("capture"))

        # Validaciones mínimas
        if not metodo:
            return _json({"ok": False, "error": "Método de pago requerido"}, 400, _cors())
        if len(referencia or "") < 4:
            return _json({"ok": False, "error": "Referencia inválida (mínimo 4 caracteres)"}, 400, _cors())
        if metodo == "usdt_bep20" and (not txid or len(txid) != 66 or not txid.startswith("0x")):
            return _json({"ok": False, "error": "TXID inválido (debe ser 0x… de 66 caracteres)"}, 400, _cors())
        if not email and len(re.sub(r"\D", "", telefono or "")) < 7:
            return _json({"ok": False, "error": "Indica tu correo o WhatsApp"}, 400, _cors())

        # 🔑 Generar token único para deep link
        token = "pago_" + secrets.token_urlsafe(12)

        db = get_db()
        doc_ref = db.collection("pagos").document()
        doc_ref.set({
            "id": doc_ref.id,
            "token": token,
            "metodo": metodo,
            "referencia": referencia,
            "txid": txid if metodo == "usdt_bep20" else "",
            "nombre": nombre,
            "email": email,
            "telefono": telefono,
            "capture": bool(capture),          # solo guardamos flag, la imagen va aparte si hace falta
            "estado": "PENDIENTE",
            "clave": None,
            "chat_id": None,                   # se llena cuando el usuario abre el bot
            "created_at": ahora(),
        })

        if capture:
            # Guardamos la imagen en un subdocumento para no inflar el principal
            doc_ref.collection("adjuntos").document("capture").set({
                "data": capture, "created_at": ahora()
            })

        return _json({
            "ok": True,
            "id": doc_ref.id,
            "token": token,
            "referencia": referencia,
            "mensaje": "Pago reportado. Abre Telegram para recibir tu clave cuando sea aprobado."
        }, headers=_cors())

    except Exception as e:
        return _json({"ok": False, "error": str(e)}, 500, _cors())

# ---------- Router ----------
def handler(request):
    method = (request.method or "GET").upper()
    if method == "OPTIONS":
        return ("", 204, _cors())
    if method == "GET":
        return handler_get()
    if method == "POST":
        try:
            body = request.get_json(silent=True) or {}
        except Exception:
            body = {}
        return handler_post(body)
    return _json({"ok": False, "error": "Método no permitido"}, 405, _cors())
