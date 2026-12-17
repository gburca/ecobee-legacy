#!/bin/sh
# Generate the TLS certificates the thermostat accepts, into ./certs.
# Only needed on a fresh install (existing certs keep working until 2034).
#
# The thermostat does not check signatures, but it rejects certificates that do
# not look like the old ecobee server's: same subject/issuer names, CA:FALSE,
# SKI/AKI extensions, sha256/RSA-2048, validity 2014-01-23 .. 2034-01-18.
# psv2.crt only supplies the CA name (CN=PSv2 Test) the gateway must list in its
# CertificateRequest; nobody ever presents a certificate signed by it.
set -e
cd "$(dirname "$0")"
mkdir -p certs data
[ -e certs/leaf.key ] && { echo "certs/leaf.key exists; remove certs/* first to regenerate"; exit 1; }
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
cat > "$work/ca.cnf" <<CNF
[ca]
default_ca = CA_default
[CA_default]
dir = $work
database = $work/index.txt
serial = $work/serial
new_certs_dir = $work
certificate = $work/rootCA.crt
private_key = $work/rootCA.key
default_md = sha256
policy = pol_any
x509_extensions = leaf_ext
copy_extensions = none
unique_subject = no
[pol_any]
countryName = optional
stateOrProvinceName = optional
localityName = optional
organizationName = optional
commonName = optional
[req]
distinguished_name = dn
[dn]
[leaf_ext]
basicConstraints = CA:FALSE
nsComment = "OpenSSL Generated Certificate"
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
CNF
: > "$work/index.txt"; echo 1000 > "$work/serial"
openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 7300 \
  -subj "/C=CA/ST=Ontario/L=Toronto/O=ecobee apps root CA" \
  -keyout "$work/rootCA.key" -out "$work/rootCA.crt" 2>/dev/null
openssl req -new -newkey rsa:2048 -nodes -sha256 \
  -subj "/C=CA/ST=Ontario/L=Toronto/O=ecobee communicator prod" \
  -keyout certs/leaf.key -out "$work/leaf.csr" 2>/dev/null
openssl ca -batch -config "$work/ca.cnf" -notext \
  -startdate 20140123191438Z -enddate 20340118191438Z \
  -in "$work/leaf.csr" -out certs/leaf.crt 2>/dev/null
openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 7300 -subj "/CN=PSv2 Test" \
  -keyout "$work/psv2.key" -out certs/psv2.crt 2>/dev/null
chmod 644 certs/leaf.crt certs/psv2.crt; chmod 600 certs/leaf.key
openssl x509 -in certs/leaf.crt -noout -subject -issuer -dates
