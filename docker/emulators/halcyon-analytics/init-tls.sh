#!/bin/sh
set -eu

CERT_DIR="/pg-certs"
SRV_DIR="/var/lib/postgresql/ssl"
mkdir -p "$CERT_DIR" "$SRV_DIR"

if [ ! -f "$CERT_DIR/ca.crt" ] || [ ! -f "$SRV_DIR/server.crt" ]; then
  openssl req -x509 -newkey rsa:2048 -nodes \
    -keyout "$SRV_DIR/ca.key" \
    -out "$CERT_DIR/ca.crt" \
    -days 3650 \
    -subj "/CN=Halcyon Local Analytics CA"

  openssl req -newkey rsa:2048 -nodes \
    -keyout "$SRV_DIR/server.key" \
    -out "$SRV_DIR/server.csr" \
    -subj "/CN=halcyon-analytics.internal"

  printf "subjectAltName=DNS:halcyon-analytics.internal\nextendedKeyUsage=serverAuth\n" > "$SRV_DIR/ext.cnf"
  openssl x509 -req -in "$SRV_DIR/server.csr" \
    -CA "$CERT_DIR/ca.crt" -CAkey "$SRV_DIR/ca.key" -CAcreateserial \
    -out "$SRV_DIR/server.crt" -days 3650 -extfile "$SRV_DIR/ext.cnf"

  rm -f "$SRV_DIR/ca.key" "$SRV_DIR/server.csr" "$SRV_DIR/ext.cnf"
fi

chown -R postgres:postgres "$SRV_DIR"
chmod 600 "$SRV_DIR/server.key"
chmod 644 "$SRV_DIR/server.crt" "$CERT_DIR/ca.crt"

exec docker-entrypoint.sh postgres \
  -c ssl=on \
  -c ssl_cert_file="$SRV_DIR/server.crt" \
  -c ssl_key_file="$SRV_DIR/server.key"
