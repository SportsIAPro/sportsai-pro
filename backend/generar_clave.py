"""Panel de claves VIP KromoScore. Ejecutar en tu PC: python backend/generar_clave.py
Acepta FIREBASE_CREDENTIALS_JSON en el entorno o un archivo local serviceAccountKey.json.
v2.0: límite de intentos en generar_clave + validación de JSON + try/except global + validar días > 0
"""
import os
import sys
import json
import secrets
import string
from datetime import datetime, timezone, timedelta

import firebase_admin
from firebase_admin import credentials, firestore

BASE_DIR = os.path.dirname(os.path.realpath(sys.argv[0]))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

CLAVE_RE = None
MAX_INTENTOS_CLAVE = 100


def _conectar_firestore():
    raw_env = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
    if raw_env:
        try:
            info = json.loads(raw_env)
        except json.JSONDecodeError as ex:
            raise RuntimeError(f"FIREBASE_CREDENTIALS_JSON inválido: {ex}")
        if isinstance(info.get("private_key"), str):
            info["private_key"] = info["private_key"].replace("\\n", "\n")
        cred = credentials.Certificate(info)
    else:
        posibles_rutas = [
            os.path.join(BASE_DIR, "serviceAccountKey.json"),
            os.path.join(os.path.dirname(BASE_DIR), "serviceAccountKey.json"),
        ]
        ruta = next((p for p in posibles_rutas if os.path.isfile(p)), None)
        if not ruta:
            raise RuntimeError(
                "Falta FIREBASE_CREDENTIALS_JSON en el entorno o serviceAccountKey.json local."
            )
        try:
            cred = credentials.Certificate(ruta)
        except Exception as ex:
            raise RuntimeError(f"serviceAccountKey.json inválido: {ex}")

    if not firebase_admin._apps:
        firebase_admin.initialize_app(cred)
    return firestore.client()


db = _conectar_firestore()
VZLA = timezone(timedelta(hours=-4))


def generar_clave(longitud=10):
    chars = string.ascii_uppercase + string.digits
    for _ in range(MAX_INTENTOS_CLAVE):
        clave = "KROMO-" + "".join(secrets.choice(chars) for _ in range(longitud))
        if not db.collection("suscriptores_vip").document(clave).get().exists:
            return clave
    raise RuntimeError(f"No se pudo generar una clave única tras {MAX_INTENTOS_CLAVE} intentos")


def crear_clave_vip(dias_validez=30, email=None):
    try:
        dias_validez = int(dias_validez)
    except Exception:
        dias_validez = 30
    if dias_validez <= 0:
        dias_validez = 30
    clave = generar_clave()
    ahora = datetime.now(VZLA)
    vence = ahora + timedelta(days=dias_validez)
    db.collection("suscriptores_vip").document(clave).set({
        "activo": True,
        "vence": vence.strftime("%Y-%m-%d"),
        "creado": ahora.strftime("%Y-%m-%d %H:%M:%S"),
        "email": email or "sin-email",
        "tipo": f"VIP-{dias_validez}DIAS",
        "origen": "manual",
    })
    print(f"✅ CLAVE CREADA: {clave}")
    print(f"📅 Válida hasta: {vence.strftime('%d/%m/%Y')}")
    print(f"👤 Email: {email or 'sin-email'}")
    return clave


def listar_claves():
    hoy = datetime.now(VZLA).strftime("%Y-%m-%d")
    print("\n📋 CLAVES VIP ACTIVAS:")
    print("-" * 75)
    count = 0
    for doc in db.collection("suscriptores_vip").stream():
        d = doc.to_dict() or {}
        if not d.get("activo"):
            continue
        estado = "VIGENTE" if str(d.get("vence", "")) >= hoy else "VENCIDA"
        print(f"🔑 {doc.id} | {estado} | Vence: {d.get('vence', 'N/A')} | {d.get('email', 'N/A')}")
        count += 1
    print("-" * 75)
    print(f"Total activas: {count}")


def desactivar_clave(clave):
    if not clave:
        print("❌ Debes ingresar una clave.")
        return
    ref = db.collection("suscriptores_vip").document(clave)
    if not ref.get().exists:
        print(f"⚠️ La clave {clave} no existe en Firestore.")
        return
    ref.update({"activo": False})
    print(f"❌ Clave {clave} desactivada correctamente.")


def purgar_vencidas():
    hoy = datetime.now(VZLA).strftime("%Y-%m-%d")
    n = 0
    for doc in db.collection("suscriptores_vip").stream():
        d = doc.to_dict() or {}
        if d.get("activo") and str(d.get("vence", "")) < hoy:
            doc.reference.update({"activo": False})
            n += 1
    print(f"🧹 {n} claves vencidas desactivadas.")


def main():
    print("🔐 PANEL DE CLAVES VIP - KromoScore")
    print("=" * 50)
    print("1. Crear nueva clave VIP\n2. Listar claves activas\n3. Desactivar clave\n4. Purgar vencidas")
    print("=" * 50)
    opcion = input("\nElige opción (1/2/3/4): ").strip()
    if opcion == "1":
        dias = input("Días de validez (default 30): ").strip()
        dias = int(dias) if dias.isdigit() and int(dias) > 0 else 30
        email = input("Email del cliente (opcional): ").strip()
        crear_clave_vip(dias, email if email else None)
    elif opcion == "2":
        listar_claves()
    elif opcion == "3":
        desactivar_clave(input("Clave a desactivar: ").strip().upper())
    elif opcion == "4":
        purgar_vencidas()
    else:
        print("❌ Opción inválida")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n👋 Cancelado por el usuario.")
        sys.exit(0)
    except Exception as ex:
        print(f"❌ Error: {ex}")
        sys.exit(1)
