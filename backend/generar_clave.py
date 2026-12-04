import os
import sys
import json
import random
import string
from datetime import datetime, timezone, timedelta
import firebase_admin
from firebase_admin import credentials, firestore

BASE_DIR = os.path.dirname(os.path.realpath(sys.argv[0]))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

cred = credentials.Certificate(json.loads(os.environ["FIREBASE_CREDENTIALS_JSON"]))
firebase_admin.initialize_app(cred)
db = firestore.client()

VZLA = timezone(timedelta(hours=-4))


def generar_clave(longitud=10):
    """Genera una clave aleatoria tipo KROMO-XXXXXX"""
    chars = string.ascii_uppercase + string.digits
    codigo = ''.join(random.choices(chars, k=longitud))
    return f"KROMO-{codigo}"


def crear_clave_vip(dias_validez=30, email=None):
    """Crea una nueva clave VIP en Firestore"""
    clave = generar_clave()
    ahora = datetime.now(VZLA)
    vence = ahora + timedelta(days=dias_validez)
    
    doc_ref = db.collection("suscriptores_vip").document(clave)
    doc_ref.set({
        "activo": True,
        "vence": vence.strftime("%Y-%m-%d"),
        "creado": ahora.strftime("%Y-%m-%d %H:%M:%S"),
        "email": email or "sin-email",
        "tipo": "VIP-30DIAS"
    })
    
    print(f"✅ CLAVE CREADA: {clave}")
    print(f"📅 Válida hasta: {vence.strftime('%d/%m/%Y')}")
    print(f"👤 Email: {email or 'sin-email'}")
    return clave


def listar_claves():
    """Lista todas las claves VIP activas"""
    docs = db.collection("suscriptores_vip").stream()
    print("\n📋 CLAVES VIP ACTIVAS:")
    print("-" * 60)
    count = 0
    for doc in docs:
        data = doc.to_dict()
        if data.get("activo"):
            print(f"🔑 {doc.id} | Vence: {data.get('vence', 'N/A')} | Email: {data.get('email', 'N/A')}")
            count += 1
    print(f"\nTotal activas: {count}")


def desactivar_clave(clave):
    """Desactiva una clave VIP"""
    doc_ref = db.collection("suscriptores_vip").document(clave)
    doc_ref.update({"activo": False})
    print(f"❌ Clave {clave} desactivada")


if _name_ == "_main_":
    print("🔐 PANEL DE CLAVES VIP - KromoScore")
    print("=" * 50)
    print("1. Crear nueva clave VIP")
    print("2. Listar claves activas")
    print("3. Desactivar clave")
    print("=" * 50)
    
    opcion = input("\nElige opción (1/2/3): ").strip()
    
    if opcion == "1":
        dias = input("Días de validez (default 30): ").strip()
        dias = int(dias) if dias.isdigit() else 30
        email = input("Email del cliente (opcional): ").strip()
        crear_clave_vip(dias, email if email else None)
    elif opcion == "2":
        listar_claves()
    elif opcion == "3":
        clave = input("Clave a desactivar: ").strip().upper()
        desactivar_clave(clave)
    else:
        print("❌ Opción inválida")
