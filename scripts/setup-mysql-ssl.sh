#!/bin/bash
# Generates the dev stack's MySQL TLS material into the shared mysql_certs
# volume. Run by the compose `ssl-setup` service BEFORE mysql starts.
#
# MySQL's auto-generated server certificate names no host, and the client
# library verifies the host name whenever a CA is configured, so the server
# needs a certificate issued for the name the app connects to ("mysql").
set -euo pipefail

CERTS=${1:-/certs}
cd "$CERTS"

if [ -f server-cert.pem ] && [ -f server-key.pem ] && [ -f ca.pem ]; then
    echo "MySQL TLS certificates already present."
    exit 0
fi

echo "Generating MySQL TLS certificates in $CERTS ..."
rm -f ca.pem ca-key.pem server-cert.pem server-key.pem client-cert.pem client-key.pem

openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
    -subj "/CN=puzzleboss-dev-ca" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -keyout ca-key.pem -out ca.pem

openssl req -newkey rsa:2048 -nodes -subj "/CN=mysql" \
    -keyout server-key.pem -out server.csr
printf 'subjectAltName=DNS:mysql,DNS:localhost,IP:127.0.0.1\n' > server.ext
openssl x509 -req -in server.csr -CA ca.pem -CAkey ca-key.pem -CAcreateserial \
    -days 3650 -extfile server.ext -out server-cert.pem
rm -f server.csr server.ext ca.srl

# mysqld runs as uid 999 in the official image and must read its key; the app
# container only needs ca.pem.
chown 999:999 server-key.pem
chmod 600 server-key.pem ca-key.pem
chmod 644 ca.pem server-cert.pem
ls -la "$CERTS"
