#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HazelTest - Microservicio Blindado de Comentarios (Anti-XSS, Anti-SQLi, Anti-Malware)
Escucha únicamente en 127.0.0.1:3015 detrás de Nginx.
Usa consultas SQLite 100% parametrizadas (?) + Firewall de validación estricta.
"""

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import unicodedata
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HOST = os.environ.get("HAZEL_COMMENTS_HOST", "127.0.0.1")
PORT = int(os.environ.get("HAZEL_COMMENTS_PORT", "3015"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("HAZEL_COMMENTS_DB", os.path.join(BASE_DIR, "comentarios.db"))
STATIC_SNAPSHOT_PATHS = [
    "/var/www/hazeltest.com/marina/data/comentarios-ingreso-marina.json",
    os.path.abspath(os.path.join(BASE_DIR, "..", "marina", "data", "comentarios-ingreso-marina.json")),
]

MAX_BODY_BYTES = 4096
RATE_LIMIT_WINDOW_SEC = 600  # 10 minutos
RATE_LIMIT_MAX_POSTS = 3     # máx 3 comentarios por IP cada 10 min
LIKE_LIMIT_MAX = 15          # máx 15 likes por IP cada 10 min

MODALIDADES_PERMITIDAS = {
    "Universidad Naval (UNINAV)",
    "Infantería de Marina",
    "Contratación General / Servicios",
    "Sanidad Naval",
    "Profesionista / Técnico",
    "Duda General",
}

DESAFIOS_VALIDOS = {
    "ch1": {"semar"},
    "ch2": {"7", "siete"},
    "ch3": {"veracruz"},
    "ch4": {"18", "dieciocho"},
}

RE_AUTOR_SEGURO = re.compile(r"^[A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9 .()_-]{2,35}$")
RE_ID_SEGURO = re.compile(r"^[A-Za-z0-9_-]{3,48}$")
RE_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F\u202A-\u202E\u2066-\u2069]")

PATRONES_INYECCION_Y_MALWARE = [
    # HTML / XSS / DOM / JS Injection
    (re.compile(r"[<>]"), "No se permiten signos '<' ni '>' ni etiquetas HTML."),
    (re.compile(r"(?i)\b(javascript|vbscript|data\s*:|blob\s*:)\b"), "Protocolo de script bloqueado por seguridad."),
    (re.compile(r"(?i)\bon(load|error|click|mouseover|focus|blur|submit|change|keyup|keydown)\s*="), "Atributos de eventos bloqueados."),
    (re.compile(r"(?i)\b(document\.|window\.|eval\s*\(|settimeout\s*\(|setinterval\s*\(|function\s*\(|alert\s*\(|prompt\s*\(|confirm\s*\(|fetch\s*\(|xmlhttprequest|localstorage|sessionstorage|fromcharcode|atob\s*\(|__proto__|prototype|constructor)\b"), "Código ejecutable detectado y bloqueado."),
    # SQL / NoSQL / Command Injection
    (re.compile(r"(?i)(\bunion\s+all\s+select\b|\bunion\s+select\b|\bdrop\s+table\b|\balter\s+table\b|\binsert\s+into\b|\bdelete\s+from\b|\btruncate\s+table\b|\bxp_cmdshell\b|\bwaitfor\s+delay\b|\bbenchmark\s*\(|\bsleep\s*\()"), "Intento de inyección SQL bloqueado."),
    (re.compile(r"(?i)('\s*or\s*'?\d+'\s*=\s*'?\d+|\"\s*or\s*\"?\d+\"\s*=\s*\"?\d+|;\s*--|/\*|\*/|\$\{|\$\(|\$where|\$gt|\$ne|`|\|\s*(sh|bash|cmd|powershell)\b)"), " Caracteres o comandos de inyección bloqueados."),
    # Enlaces, Descargas, Ejecutables, Virus y Phishing
    (re.compile(r"(?i)(https?://|ftp://|www\.|bit\.ly|tinyurl|t\.me/|wa\.me/|chat\.whatsapp|discord\.gg)"), "Por seguridad anti-phishing y anti-virus no se permiten enlaces web en los comentarios."),
    (re.compile(r"(?i)\b[a-z0-9_-]+\.(com|mx|net|org|ru|xyz|top|click|info|io|site|online|app|apk|exe|msi|bat|cmd|ps1|vbs|scr|jar|zip|rar|7z|iso|dll|php|js|sh)\b"), "No se permiten dominios ni archivos ejecutables o comprimidos (.exe, .apk, .zip, etc.)."),
    # Fraudes de venta de plazas
    (re.compile(r"(?i)(vendo\s+plaza|venta\s+de\s+plazas|pase\s+directo\s+seguro|apartar\s+lugar\s+con\s+deposito|mandame\s+mensaje\s+privado\s+para\s+plaza)"), "Mensaje bloqueado por prevención de fraude (en SEMAR ningún trámite se vende)."),
]

_db_lock = threading.Lock()
_ip_post_history = {}
_ip_like_history = {}


def obtener_ip_hash(headers, client_addr):
    raw_ip = (
        headers.get("CF-Connecting-IP")
        or (headers.get("X-Forwarded-For", "").split(",")[0].strip())
        or headers.get("X-Real-IP")
        or (client_addr[0] if client_addr else "0.0.0.0")
    )
    salt = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return hashlib.sha256(f"{raw_ip}|{salt}|hazeltest-semar".encode("utf-8")).hexdigest()[:24]


def verificar_rate_limit(bucket_dict, ip_hash, max_acciones):
    ahora = time.time()
    historial = [ts for ts in bucket_dict.get(ip_hash, []) if ahora - ts < RATE_LIMIT_WINDOW_SEC]
    if len(historial) >= max_acciones:
        bucket_dict[ip_hash] = historial
        return False
    historial.append(ahora)
    bucket_dict[ip_hash] = historial
    return True


def limpiar_y_validar_texto(texto, min_len, max_len, campo="comentario"):
    if not isinstance(texto, str):
        return None, f"El campo {campo} debe ser texto plano."
    normalizado = unicodedata.normalize("NFKC", texto).strip()
    if RE_CONTROL_CHARS.search(normalizado):
        return None, f"Caracteres de control invisibles no permitidos en {campo}."
    # Colapsar espacios excesivos
    normalizado = re.sub(r"[ \t]{3,}", "  ", normalizado)
    normalizado = re.sub(r"\n{3,}", "\n\n", normalizado)
    if len(normalizado) < min_len or len(normalizado) > max_len:
        return None, f"El campo {campo} debe tener entre {min_len} y {max_len} caracteres."
    for regex, motivo in PATRONES_INYECCION_Y_MALWARE:
        if regex.search(normalizado):
            return None, motivo
    return normalizado, None


def init_db():
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS comentarios (
                id TEXT PRIMARY KEY,
                autor TEXT NOT NULL,
                modalidad TEXT NOT NULL,
                fecha TEXT NOT NULL,
                mensaje TEXT NOT NULL,
                likes INTEGER NOT NULL DEFAULT 0,
                verificado INTEGER NOT NULL DEFAULT 0,
                respuesta_oficial TEXT DEFAULT '',
                ip_hash TEXT DEFAULT '',
                creado_ts INTEGER NOT NULL
            )
            """
        )
        cur = conn.execute("SELECT COUNT(*) FROM comentarios")
        count = cur.fetchone()[0]
        if count == 0:
            for path in STATIC_SNAPSHOT_PATHS:
                if os.path.isfile(path):
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            seed = json.load(f)
                        for idx, item in enumerate(seed.get("comentarios", [])):
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO comentarios
                                (id, autor, modalidad, fecha, mensaje, likes, verificado, respuesta_oficial, ip_hash, creado_ts)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    str(item.get("id", f"seed-{idx}"))[:48],
                                    str(item.get("autor", "Aspirante"))[:35],
                                    str(item.get("modalidad", "Duda General"))[:45],
                                    str(item.get("fecha", "2026-10-30"))[:10],
                                    str(item.get("mensaje", ""))[:500],
                                    int(item.get("likes", 0)),
                                    1 if item.get("verificado") else 0,
                                    str(item.get("respuesta_oficial", ""))[:600],
                                    "seed",
                                    int(time.time()) - (len(seed.get("comentarios", [])) - idx) * 3600,
                                ),
                            )
                        conn.commit()
                        break
                    except Exception as exc:
                        print(f"[WARN] No se pudo importar semilla {path}: {exc}")
        conn.close()


def listar_comentarios(limit=80):
    with _db_lock:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT id, autor, modalidad, fecha, mensaje, likes, verificado, respuesta_oficial
            FROM comentarios
            ORDER BY creado_ts DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        conn.close()

    resultado = []
    for r in rows:
        item = {
            "id": r["id"],
            "autor": r["autor"],
            "modalidad": r["modalidad"],
            "fecha": r["fecha"],
            "mensaje": r["mensaje"],
            "likes": int(r["likes"]),
            "verificado": bool(r["verificado"]),
        }
        if r["respuesta_oficial"]:
            item["respuesta_oficial"] = r["respuesta_oficial"]
        resultado.append(item)
    return resultado


def sincronizar_snapshot_estatico(comentarios):
    payload = {
        "actualizado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "seguridad": "Filtro activo Anti-XSS, Anti-SQLi y Anti-Enlaces Maliciosos",
        "comentarios": comentarios,
    }
    target = STATIC_SNAPSHOT_PATHS[0]
    target_dir = os.path.dirname(target)
    if os.path.isdir(target_dir) and os.access(target_dir, os.W_OK):
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=".comentarios_", suffix=".json", dir=target_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, target)
        except Exception as exc:
            print(f"[WARN] No se pudo sincronizar snapshot estático: {exc}")


class ComentariosHandler(BaseHTTPRequestHandler):
    server_version = "HazelSafeComments/1.0"
    sys_version = ""

    def _enviar_json(self, status_code, data):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, fmt, *args):
        return  # Evitar guardar IPs crudas en stdout

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path not in ("/api/comentarios", "/api/comentarios/"):
            return self._enviar_json(404, {"ok": False, "error": "Ruta no encontrada."})
        comentarios = listar_comentarios(80)
        return self._enviar_json(
            200,
            {
                "ok": True,
                "modo": "servidor-protegido",
                "total": len(comentarios),
                "comentarios": comentarios,
            },
        )

    def do_POST(self):
        parsed = urlparse(self.path)
        content_type = (self.headers.get("Content-Type") or "").lower()
        if "application/json" not in content_type:
            return self._enviar_json(415, {"ok": False, "error": "Solo se acepta formato JSON seguro (sin archivos)."})

        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return self._enviar_json(400, {"ok": False, "error": "Longitud inválida."})

        if length <= 0 or length > MAX_BODY_BYTES:
            return self._enviar_json(413, {"ok": False, "error": "Tamaño de solicitud excedido (máx. 4 KB)."})

        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("Objeto inválido")
        except Exception:
            return self._enviar_json(400, {"ok": False, "error": "Formato JSON inválido."})

        ip_hash = obtener_ip_hash(self.headers, self.client_address)

        # Endpoint de "Útil / Like"
        if parsed.path in ("/api/comentarios/like", "/api/comentarios/like/"):
            if not verificar_rate_limit(_ip_like_history, ip_hash, LIKE_LIMIT_MAX):
                return self._enviar_json(429, {"ok": False, "error": "Demasiadas reacciones seguidas. Intenta más tarde."})
            cid = str(body.get("id") or "").strip()
            if not RE_ID_SEGURO.match(cid):
                return self._enviar_json(400, {"ok": False, "error": "Identificador inválido."})
            with _db_lock:
                conn = sqlite3.connect(DB_PATH)
                cur = conn.execute("UPDATE comentarios SET likes = MIN(likes + 1, 9999) WHERE id = ?", (cid,))
                conn.commit()
                updated = cur.rowcount
                row = conn.execute("SELECT likes FROM comentarios WHERE id = ?", (cid,)).fetchone()
                conn.close()
            if not updated or not row:
                return self._enviar_json(404, {"ok": False, "error": "Comentario no encontrado."})
            sincronizar_snapshot_estatico(listar_comentarios(80))
            return self._enviar_json(200, {"ok": True, "id": cid, "likes": int(row[0])})

        if parsed.path not in ("/api/comentarios", "/api/comentarios/"):
            return self._enviar_json(404, {"ok": False, "error": "Ruta no encontrada."})

        # 1. Honeypot anti-bots
        if str(body.get("website_hp") or "").strip() != "":
            return self._enviar_json(400, {"ok": False, "error": "Solicitud automatizada bloqueada."})

        # 2. Verificación humana anti-bot
        ch_id = str(body.get("challenge_id") or "").strip()
        ch_ans = unicodedata.normalize("NFKC", str(body.get("challenge_answer") or "")).strip().lower()
        # Quitar tildes para respuesta flexible (ej. veracruz)
        ch_ans_ascii = "".join(c for c in unicodedata.normalize("NFD", ch_ans) if unicodedata.category(c) != "Mn")
        if ch_id not in DESAFIOS_VALIDOS or ch_ans_ascii not in DESAFIOS_VALIDOS[ch_id]:
            return self._enviar_json(400, {"ok": False, "error": "Respuesta de verificación anti-bot incorrecta."})

        # 3. Validación estricta de autor
        autor, err_autor = limpiar_y_validar_texto(body.get("autor"), 2, 35, "nombre o apodo")
        if err_autor or not RE_AUTOR_SEGURO.match(autor):
            return self._enviar_json(
                400,
                {"ok": False, "error": err_autor or "El nombre solo puede contener letras, números y espacios (2 a 35 caracteres)."},
            )

        # 4. Validación estricta de modalidad (lista blanca cerrada)
        modalidad = str(body.get("modalidad") or "").strip()
        if modalidad not in MODALIDADES_PERMITIDAS:
            return self._enviar_json(400, {"ok": False, "error": "Modalidad seleccionada no válida."})

        # 5. Validación estricta de mensaje contra XSS, SQLi, enlaces y ejecutables
        mensaje, err_msg = limpiar_y_validar_texto(body.get("mensaje"), 10, 500, "comentario")
        if err_msg:
            return self._enviar_json(400, {"ok": False, "error": err_msg})

        # 6. Límite de frecuencia por IP
        if not verificar_rate_limit(_ip_post_history, ip_hash, RATE_LIMIT_MAX_POSTS):
            return self._enviar_json(
                429,
                {"ok": False, "error": "Has enviado varios comentarios recientemente. Espera 10 minutos por seguridad anti-spam."},
            )

        ahora_ts = int(time.time())
        fecha_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        nuevo_id = "c-" + hashlib.sha256(f"{ip_hash}:{ahora_ts}:{autor}:{mensaje[:20]}".encode("utf-8")).hexdigest()[:14]

        with _db_lock:
            conn = sqlite3.connect(DB_PATH)
            # Evitar comentarios idénticos repetidos
            dup = conn.execute(
                "SELECT 1 FROM comentarios WHERE LOWER(mensaje) = LOWER(?) LIMIT 1",
                (mensaje,),
            ).fetchone()
            if dup:
                conn.close()
                return self._enviar_json(409, {"ok": False, "error": "Este comentario ya fue publicado anteriormente."})

            conn.execute(
                """
                INSERT INTO comentarios (id, autor, modalidad, fecha, mensaje, likes, verificado, respuesta_oficial, ip_hash, creado_ts)
                VALUES (?, ?, ?, ?, ?, 1, 0, '', ?, ?)
                """,
                (nuevo_id, autor, modalidad, fecha_iso, mensaje, ip_hash, ahora_ts),
            )
            conn.commit()
            conn.close()

        comentarios_actualizados = listar_comentarios(80)
        sincronizar_snapshot_estatico(comentarios_actualizados)

        return self._enviar_json(
            201,
            {
                "ok": True,
                "comentario": {
                    "id": nuevo_id,
                    "autor": autor,
                    "modalidad": modalidad,
                    "fecha": fecha_iso,
                    "mensaje": mensaje,
                    "likes": 1,
                    "verificado": False,
                },
            },
        )


if __name__ == "__main__":
    init_db()
    httpd = ThreadingHTTPServer((HOST, PORT), ComentariosHandler)
    print(f"[OK] HazelTest Comentarios Blindados activo en http://{HOST}:{PORT}/api/comentarios")
    httpd.serve_forever()
