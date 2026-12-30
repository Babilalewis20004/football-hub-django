"""Generate docker/nginx/tls.conf from docker/nginx/default.conf.

    python docker/nginx/build_tls_conf.py

tls.conf is default.conf with HTTPS added: the same maps, limits and
locations served on :443 with TLS, and :80 reduced to a redirect. It is
generated, not hand-edited, so the two cannot drift; the test
config.test_consolidated_deploy checks tls.conf is up to date.
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLAIN_SERVER = "server {\n    listen 80;\n    server_name _;\n"
TLS_SERVERS = """# Plain HTTP only redirects (consolidated brief J). The ACME path stays
# reachable over HTTP for certificate renewal if a client uses webroot.
server {
    listen 80;
    server_name _;
    server_tokens off;
    location /.well-known/acme-challenge/ {
        root /var/www/acme;
    }
    location / {
        return 301 https://$host$request_uri;
    }
}

server {
    listen 443 ssl;
    http2 on;
    server_name _;

    # Mounted by docker-compose.tls.yml. Use a real certificate in
    # production; the test stack mounts a synthetic one.
    ssl_certificate     /etc/nginx/tls/fullchain.pem;
    ssl_certificate_key /etc/nginx/tls/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;
    ssl_session_cache shared:fh_tls:10m;
    ssl_session_timeout 1d;
    ssl_session_tickets off;
    # HSTS is sent by Django (SECURE_HSTS_SECONDS) with every page. Uploaded
    # pictures and errors that nginx answers itself come without it.
"""
HEADER = ("# GENERATED from default.conf by build_tls_conf.py - do not edit by hand.\n"
          "# HTTPS variant of default.conf; see docker-compose.tls.yml.\n\n")


def build(source: str) -> str:
    if source.count(PLAIN_SERVER) != 1:
        raise SystemExit("default.conf: expected exactly one plain :80 server block")
    return HEADER + source.replace(PLAIN_SERVER, TLS_SERVERS)


def main():
    source = (HERE / "default.conf").read_text(encoding="utf-8")
    (HERE / "tls.conf").write_text(build(source), encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
