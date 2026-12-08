import json
import os
import secrets
import re
from datetime import datetime, timezone
from comun import get_db, limpiar, ahora

def handler(request):
    method = (request.method or "GET").upper()
    
    if method == "OPTIONS":
        return ("", 204, {"Content-Type": "application/json"})
    
    if method == "GET":
        try:
            with open("pagos_config.json", "r", encoding="utf-8") as f:
                cfg = json.load(f)
            return (json.dumps({"ok": True, "config": cfg}), 200, {"Content-Type": "application/json"})
        except Exception as e:
            return (json.dumps({"ok": False, "error": str(e)}), 500, {"Content-Type": "application/json"})
    
    if method == "POST":
        try:
            body = request.get_json(silent=True) or {}
            
            metodo = limpiar(body.get("metodo", ""))
            referencia = limpiar(body.get("referencia", ""))
            txid = limpiar(body.get("txid", ""))
            nombre = limpiar(body.get("nombre", ""))
            email = limpiar(body.get("email", ""))
            telefono = limpiar(body.get("telefono", ""))
            capture = body.get("capture")
            
            if not metodo:
                return (json.dumps({"ok": False, "error": "Metodo requerido"}), 400, {"Content-Type": "application/json"})
            if len(referencia or "") < 4:
                return (json.dumps({"ok": False, "error": "Referencia invalida"}), 400, {"Content-Type": "application/json"})
            if metodo == "usdt_bep20" and (not txid or len(txid) != 66):
                return (json.dumps({"ok": False, "error": "TXID invalido"}), 400, {"Content-Type": "application/json"})
            if not email and len(re.sub(r"\D", "", telefono or "")) < 7:
                return (json.dumps({"ok": False, "error": "Indica correo o WhatsApp"}), 400, {"Content-Type": "application/json"})
            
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
                "capture": bool(capture),
                "estado": "PENDIENTE",
                "clave": None,
                "chat_id": None,
                "created_at": ahora(),
            })
            
            return (json.dumps({
                "ok": True,
                "id": doc_ref.id,
                "token": token,
                "referencia": referencia,
                "mensaje": "Pago reportado"
            }), 200, {"Content-Type": "application/json"})
            
        except Exception as e:
            return (json.dumps({"ok": False, "error": str(e)}), 500, {"Content-Type": "application/json"})
    
    return (json.dumps({"ok": False, "error": "Metodo no permitido"}), 405, {"Content-Type": "application/json"})
