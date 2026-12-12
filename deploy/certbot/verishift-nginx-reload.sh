#!/bin/sh
# certbot deploy hook: reload nginx in the VeriShift web container after a certificate was renewed.
# Install (as root):
#   install -m 0755 /opt/verishift/deploy/certbot/verishift-nginx-reload.sh \
#       /etc/letsencrypt/renewal-hooks/deploy/verishift-nginx-reload.sh
# certbot runs every executable in renewal-hooks/deploy/ only after a successful renewal.
set -eu
exec docker compose -f /opt/verishift/docker-compose.yml --env-file /etc/verishift/web.env --profile proxy \
    exec -T web nginx -s reload
