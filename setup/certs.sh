#!/usr/bin/env bash
# The certificate between Pedro's bridge and its client, both on this Mac. Made if it is missing or
# runs out within 30 days. No browser or keychain has to trust it.
. "$(dirname "$0")/lib.sh"
C=$DEMO/certs
if [ -f "$C/key.pem" ] && /usr/bin/openssl x509 -in "$C/cert.pem" -noout -checkend 2592000 >/dev/null 2>&1; then
	echo "certificate: here"
	exit 0
fi
mkdir -p "$C"
/usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj /CN=localhost \
	-addext subjectAltName=DNS:localhost -keyout "$C/key.pem" -out "$C/cert.pem" 2>/dev/null ||
	die "could not make the certificate in $C"
chmod 600 "$C/key.pem"
echo "certificate: made in $C"
