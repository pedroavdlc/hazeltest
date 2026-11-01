#!/usr/bin/env bash
# Script seguro e idempotente para conectar /api/comentarios de Nginx con el microservicio Python (127.0.0.1:3015)
set -euo pipefail

CONF="/etc/nginx/sites-available/hazeltest.com"

if grep -q "location /api/comentarios" "$CONF"; then
    echo "[OK] El bloque /api/comentarios ya está activo en $CONF"
    nginx -t && systemctl reload nginx
    exit 0
fi

cp "$CONF" "${CONF}.bak.$(date +%Y%m%d%H%M%S)"

python3 - <<'PY'
conf_path = "/etc/nginx/sites-available/hazeltest.com"
with open(conf_path, "r", encoding="utf-8") as f:
    content = f.read()

snippet = """    # API Blindada de Comentarios HazelTest (Anti-XSS / Anti-SQLi / Sin archivos)
    location /api/comentarios {
        client_max_body_size 8k;
        proxy_pass http://127.0.0.1:3015;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header CF-Connecting-IP $http_cf_connecting_ip;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Cache-Control "no-store, no-cache, must-revalidate" always;
    }

    # Raíz y URLs limpias"""

if "# Raíz y URLs limpias" not in content:
    raise SystemExit("No se encontró el marcador '# Raíz y URLs limpias' en " + conf_path)

updated = content.replace("    # Raíz y URLs limpias", snippet, 1)
with open(conf_path, "w", encoding="utf-8") as f:
    f.write(updated)
PY

nginx -t
systemctl reload nginx
echo "[OK] Nginx actualizado y recargado con /api/comentarios -> 127.0.0.1:3015"
