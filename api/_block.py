"""KromoScore · /api/_block.py — endpoint que devuelve 404 controlado.
Se usa como destino de rewrites para bloquear rutas que no deben ser accesibles
públicamente (ej. pagos_config.json, api/_config/*).

Devuelve 404 JSON sin exponer información del servidor.
"""
import json
from http.server import BaseHTTPRequestHandler


class handler(BaseHTTPRequestHandler):
    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._json(404, {"ok": False, "error": "No encontrado"})

    def do_POST(self):
        self._json(404, {"ok": False, "error": "No encontrado"})

    def do_HEAD(self):
        self.send_response(404)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(404)
        self.end_headers()
