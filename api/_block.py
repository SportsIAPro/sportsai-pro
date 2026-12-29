# -*- coding: utf-8 -*-
"""KromoScore · /api/_block.py v1.1-sync — endpoint que devuelve 404 controlado.
Se usa como destino de rewrites para bloquear rutas que no deben ser accesibles
públicamente (ej. pagos_config.json, api/_config/*, archivos internos).

Devuelve 404 JSON sin exponer información del servidor y con cabeceras
alineadas con vercel.json v2.5-Hobby-sync.
"""
import json
import uuid
from http.server import BaseHTTPRequestHandler


class handler(BaseHTTPRequestHandler):
    def _req_id(self):
        rid = getattr(self, "_rid", None)
        if not rid:
            rid = (self.headers.get("X-Request-Id") or str(uuid.uuid4()))[:64]
            self._rid = rid
        return rid

    def _headers_base(self, code, content_length=None):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if content_length is not None:
            self.send_header("Content-Length", str(content_length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Kromo-Origin", "block")
        self.send_header("X-Request-Id", self._req_id())

    def _json(self, code, payload, head_only=False):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._headers_base(code, content_length=len(body))
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _bloquear(self, head_only=False):
        self._json(404, {"ok": False, "error": "No encontrado"}, head_only=head_only)

    def do_GET(self):
        self._bloquear(head_only=False)

    def do_POST(self):
        self._bloquear(head_only=False)

    def do_PUT(self):
        self._bloquear(head_only=False)

    def do_PATCH(self):
        self._bloquear(head_only=False)

    def do_DELETE(self):
        self._bloquear(head_only=False)

    def do_HEAD(self):
        self._bloquear(head_only=True)

    def do_OPTIONS(self):
        self._bloquear(head_only=False)
