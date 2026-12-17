/*
 * tlsgw — minimal SSLv3 TLS-offload gateway for the ecobee EB-STAT-02.
 *
 * Listens on :8089, terminates the thermostat's SSLv3 session using the
 * locally-generated ecobee-structured leaf cert, and forwards the decrypted
 * plaintext bidirectionally to a plain-TCP backend (default 127.0.0.1:8090)
 * where the HTTP/zlib-xml protocol logic lives (bridge/bridge.py).
 *
 * Built against a patched OpenSSL 1.0.2 so the SSLv3 ServerHello carries no
 * TLS extensions (the thermostat rejects any). See tlsgw/Dockerfile.
 *
 * Control port 127.0.0.1:<listen port + 10>: writing "__DROP__" closes the
 * thermostat's session (it reconnects within ~2 min and re-syncs); any other
 * bytes are written raw into the session (protocol experiments only).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <signal.h>
#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/select.h>
#include <sys/time.h>
#include <time.h>
#include <openssl/ssl.h>
#include <openssl/err.h>

static void ts(char *o, size_t n) {
    struct timeval tv; gettimeofday(&tv, NULL); struct tm tm; localtime_r(&tv.tv_sec, &tm);
    size_t k = strftime(o, n, "%H:%M:%S", &tm); snprintf(o + k, n - k, ".%03ld", (long)(tv.tv_usec / 1000));
}
#define LOG(...) do { char _t[32]; ts(_t, sizeof _t); fprintf(stderr, "[tlsgw %s] ", _t); fprintf(stderr, __VA_ARGS__); fflush(stderr); } while (0)

static int verify_ok(int ok, X509_STORE_CTX *ctx) { (void)ok; (void)ctx; return 1; }

static int tcp_listen(int port) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in a; memset(&a, 0, sizeof(a));
    a.sin_family = AF_INET; a.sin_addr.s_addr = htonl(INADDR_ANY); a.sin_port = htons(port);
    if (bind(fd, (struct sockaddr*)&a, sizeof(a)) < 0) { perror("bind"); exit(1); }
    if (listen(fd, 8) < 0) { perror("listen"); exit(1); }
    return fd;
}

static int tcp_connect(const char *ip, int port) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    struct sockaddr_in a; memset(&a, 0, sizeof(a));
    a.sin_family = AF_INET; a.sin_port = htons(port);
    inet_pton(AF_INET, ip, &a.sin_addr);
    if (connect(fd, (struct sockaddr*)&a, sizeof(a)) < 0) { perror("backend connect"); close(fd); return -1; }
    return fd;
}

int main(int argc, char **argv) {
    const char *certf = argc > 1 ? argv[1] : "certs/leaf.crt";
    const char *keyf  = argc > 2 ? argv[2] : "certs/leaf.key";
    const char *caf   = argc > 3 ? argv[3] : "certs/psv2.crt";
    int lport         = argc > 4 ? atoi(argv[4]) : 8089;
    const char *bip   = argc > 5 ? argv[5] : "127.0.0.1";
    int bport         = argc > 6 ? atoi(argv[6]) : 8090;

    signal(SIGPIPE, SIG_IGN);
    SSL_library_init(); SSL_load_error_strings(); OpenSSL_add_all_algorithms();

    SSL_CTX *ctx = SSL_CTX_new(SSLv3_server_method());
    if (!ctx) { ERR_print_errors_fp(stderr); return 1; }
    SSL_CTX_set_options(ctx, SSL_OP_ALL);
    if (SSL_CTX_use_certificate_chain_file(ctx, certf) <= 0 ||
        SSL_CTX_use_PrivateKey_file(ctx, keyf, SSL_FILETYPE_PEM) <= 0) {
        ERR_print_errors_fp(stderr); return 1;
    }
    if (SSL_CTX_set_cipher_list(ctx, "AES128-SHA") <= 0) { ERR_print_errors_fp(stderr); return 1; }
    /* Request a client cert (optional) and advertise CN=PSv2 Test, like ecobee. */
    SSL_CTX_set_verify(ctx, SSL_VERIFY_PEER, verify_ok);
    SSL_CTX_set_client_CA_list(ctx, SSL_load_client_CA_file(caf));

    int lfd = tcp_listen(lport);
    /* Injection port (127.0.0.1 only): bytes received here are written
     * verbatim into the current device TLS session -- for testing
     * server-initiated messages. Port = lport + 10 (8099). */
    int ifd = socket(AF_INET, SOCK_STREAM, 0);
    { int one = 1; setsockopt(ifd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
      struct sockaddr_in a; memset(&a, 0, sizeof(a)); a.sin_family = AF_INET;
      a.sin_addr.s_addr = htonl(INADDR_LOOPBACK); a.sin_port = htons(lport + 10);
      if (bind(ifd, (struct sockaddr*)&a, sizeof(a)) < 0 || listen(ifd, 4) < 0) { perror("inject bind"); exit(1); } }
    fprintf(stderr, "[tlsgw] SSLv3 on :%d -> backend %s:%d\n", lport, bip, bport);

    for (;;) {
        struct sockaddr_in ca; socklen_t cl = sizeof(ca);
        int cfd = accept(lfd, (struct sockaddr*)&ca, &cl);
        if (cfd < 0) continue;
        LOG("conn from %s\n", inet_ntoa(ca.sin_addr));

        SSL *ssl = SSL_new(ctx);
        SSL_set_fd(ssl, cfd);
        if (SSL_accept(ssl) <= 0) {
            fprintf(stderr, "[tlsgw] SSL_accept failed\n");
            ERR_print_errors_fp(stderr);
            SSL_free(ssl); close(cfd); continue;
        }
        /* Persistent mode: the device keeps the TLS session open and re-sends
         * on it (~19s retry), ignoring close_notify. Never close it ourselves
         * unless GW_CLOSE_NOTIFY=1; open a fresh backend conn per request burst
         * so server.py sees every attempt. Idle timeout GW_IDLE (default 180s). */
        int send_cn = getenv("GW_CLOSE_NOTIFY") && atoi(getenv("GW_CLOSE_NOTIFY"));
        /* GW_MIRROR_CLOSE=1: when the backend closes, close the device session
         * too (close_notify + FIN) -- mirrors an upstream server's close in relay mode. */
        int mirror = getenv("GW_MIRROR_CLOSE") && atoi(getenv("GW_MIRROR_CLOSE"));
        int idle = getenv("GW_IDLE") ? atoi(getenv("GW_IDLE")) : 180;
        int bfd = -1;
        char buf[16384];
        const char *why = "?";
        for (;;) {
            fd_set rf; FD_ZERO(&rf);
            FD_SET(cfd, &rf);
            if (bfd >= 0) FD_SET(bfd, &rf);
            FD_SET(ifd, &rf);
            int mx = cfd > bfd ? cfd : bfd; if (ifd > mx) mx = ifd;
            struct timeval to = { idle, 0 };
            int r;
            if (SSL_pending(ssl)) { FD_ZERO(&rf); FD_SET(cfd, &rf); r = 1; }
            else r = select(mx + 1, &rf, NULL, NULL, &to);
            if (r < 0) { why = "select error"; break; }
            if (r == 0) { why = "idle timeout (we close)"; break; }
            if (FD_ISSET(ifd, &rf)) {
                int jfd = accept(ifd, NULL, NULL);
                if (jfd >= 0) {
                    char ib[65536]; int tot = 0, k;
                    while (tot < (int)sizeof(ib) && (k = read(jfd, ib + tot, sizeof(ib) - tot)) > 0) tot += k;
                    close(jfd);
                    if (tot >= 8 && memcmp(ib, "__DROP__", 8) == 0) {
                        why = "drop requested via inject port"; break;
                    }
                    if (tot > 0) {
                        if (SSL_write(ssl, ib, tot) != tot) { why = "inject SSL_write failed"; break; }
                        LOG("INJECTED srv->dev %d bytes\n", tot);
                    }
                }
            }
            if (bfd >= 0 && FD_ISSET(bfd, &rf)) {
                int n = read(bfd, buf, sizeof(buf));
                if (n > 0) {
                    if (SSL_write(ssl, buf, n) != n) { why = "SSL_write failed"; break; }
                    LOG("srv->dev %d bytes\n", n);
                } else {
                    close(bfd); bfd = -1;
                    LOG("backend done (session kept open)\n");
                    if (mirror) { SSL_shutdown(ssl); why = "backend closed; mirrored close to device"; break; }
                    if (send_cn) { SSL_shutdown(ssl); LOG("sent close_notify\n"); }
                }
            }
            if (FD_ISSET(cfd, &rf)) {
                int n = SSL_read(ssl, buf, sizeof(buf));
                if (n > 0) {
                    LOG("dev->srv %d bytes\n", n);
                    if (bfd < 0) {
                        bfd = tcp_connect(bip, bport);
                        if (bfd < 0) { why = "backend connect failed"; break; }
                    }
                    if (write(bfd, buf, n) != n) { why = "backend write failed"; break; }
                } else {
                    int e = SSL_get_error(ssl, n);
                    why = e == SSL_ERROR_ZERO_RETURN ? "device sent close_notify"
                        : e == SSL_ERROR_SYSCALL ? "device TCP EOF/RST (no close_notify)"
                        : "device SSL error";
                    ERR_print_errors_fp(stderr);
                    break;
                }
            }
        }
        LOG("session end: %s\n", why);
        SSL_free(ssl); close(cfd); if (bfd >= 0) close(bfd);
    }
    return 0;
}
