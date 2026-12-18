# SSLv3 gateway for the thermostat: terminates its SSLv3 session on :8089 and
# forwards the plaintext HTTP to the bridge. Needs OpenSSL 1.0.2 (last with SSLv3)
# patched so an SSLv3 ServerHello carries no extensions (see no-ssl3-ext.patch).
FROM debian:bookworm-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential curl ca-certificates perl && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSL https://www.openssl.org/source/old/1.0.2/openssl-1.0.2u.tar.gz | tar xz
WORKDIR /src/openssl-1.0.2u
COPY no-ssl3-ext.patch /tmp/no-ssl3-ext.patch
RUN patch -p0 < /tmp/no-ssl3-ext.patch
RUN ./config no-shared no-asm --prefix=/opt/ossl --openssldir=/opt/ossl/ssl \
 && make -j"$(nproc)" >/dev/null && make install_sw >/dev/null
COPY tlsgw.cpp /tmp/tlsgw.cpp
RUN g++ -std=c++20 -O2 -Wall -Wextra -I/opt/ossl/include /tmp/tlsgw.cpp -o /opt/ossl/bin/tlsgw \
        /opt/ossl/lib/libssl.a /opt/ossl/lib/libcrypto.a -ldl -lpthread

FROM debian:bookworm-slim
COPY --from=build /opt/ossl/bin/tlsgw /usr/local/bin/tlsgw
COPY --from=build /opt/ossl/bin/openssl /usr/local/bin/openssl-1.0.2
WORKDIR /certs
# args: cert key client-CA-names-file listen-port backend-host backend-port
CMD ["tlsgw", "leaf.crt", "leaf.key", "psv2.crt", "8089", "127.0.0.1", "8090"]
