// tlsgw: minimal SSLv3 TLS-offload gateway for the ecobee EB-STAT-02.
//
// Listens on :8089 and terminates the thermostat's SSLv3 session using the
// locally generated, ecobee-structured leaf certificate. The decrypted
// plaintext is forwarded both ways to a plain-TCP backend (default
// 127.0.0.1:8090), where the HTTP/zlib-xml protocol logic lives
// (bridge/bridge.py).
//
// Built against a patched OpenSSL 1.0.2, so the SSLv3 ServerHello carries no
// TLS extensions (the thermostat rejects any). See tlsgw/Dockerfile.
//
// Control port 127.0.0.1:<listen port + 10>. Writing "__DROP__" closes the
// thermostat's session (it reconnects within ~2 min and re-syncs). Any other
// bytes are written raw into the session (for protocol experiments only).
//
// Usage:
//   tlsgw [cert] [key] [client-CA-names] [port] [backend-host] [backend-port]
// Environment:
//   GW_IDLE=<s>          close a session idle this long (default 180)
//   GW_CLOSE_NOTIFY=1    send close_notify when the backend finishes a reply
//   GW_MIRROR_CLOSE=1    close the device session when the backend closes

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <unistd.h>

#include <openssl/err.h>
#include <openssl/ssl.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstdlib>
#include <ctime>
#include <iomanip>
#include <iostream>
#include <memory>
#include <optional>
#include <span>
#include <stdexcept>
#include <string>
#include <string_view>
#include <system_error>
#include <utility>
#include <vector>

namespace {

using namespace std::string_view_literals;

// ---- logging ---------------------------------------------------------------

template <class... Args>
void log(const Args&... args) {
    using clock = std::chrono::system_clock;
    const auto now = clock::now();
    const std::time_t t = clock::to_time_t(now);
    const auto since_epoch =
        std::chrono::duration_cast<std::chrono::milliseconds>(
            now.time_since_epoch());
    const auto ms = since_epoch % 1000;
    std::tm tm{};
    localtime_r(&t, &tm);
    std::cerr << "[tlsgw " << std::put_time(&tm, "%H:%M:%S") << '.'
              << std::setfill('0') << std::setw(3) << ms.count() << "] ";
    (std::cerr << ... << args) << std::endl;
}

void print_ssl_errors() { ERR_print_errors_fp(stderr); }

[[noreturn]] void fail_ssl(std::string_view what) {
    print_ssl_errors();
    throw std::runtime_error(std::string(what));
}

[[noreturn]] void fail_errno(std::string_view what) {
    throw std::system_error(errno, std::generic_category(), std::string(what));
}

// ---- RAII wrappers ---------------------------------------------------------

// Owns a file descriptor and closes it on destruction.
class Fd {
public:
    Fd() = default;
    explicit Fd(int fd) : fd_(fd) {}
    Fd(Fd&& o) noexcept : fd_(std::exchange(o.fd_, -1)) {}
    Fd& operator=(Fd&& o) noexcept {
        if (this != &o) reset(std::exchange(o.fd_, -1));
        return *this;
    }
    Fd(const Fd&) = delete;
    Fd& operator=(const Fd&) = delete;
    ~Fd() { reset(); }

    [[nodiscard]] int get() const { return fd_; }
    explicit operator bool() const { return fd_ >= 0; }
    void reset(int fd = -1) {
        if (fd_ >= 0) ::close(fd_);
        fd_ = fd;
    }

private:
    int fd_ = -1;
};

struct SslCtxDeleter {
    void operator()(SSL_CTX* p) const { SSL_CTX_free(p); }
};
struct SslDeleter {
    void operator()(SSL* p) const { SSL_free(p); }
};
using SslCtxPtr = std::unique_ptr<SSL_CTX, SslCtxDeleter>;
using SslPtr = std::unique_ptr<SSL, SslDeleter>;

// ---- configuration ---------------------------------------------------------

std::optional<int> env_int(const char* name) {
    if (const char* v = std::getenv(name)) return std::atoi(v);
    return std::nullopt;
}

struct Config {
    std::string cert = "certs/leaf.crt";
    std::string key = "certs/leaf.key";
    std::string client_ca = "certs/psv2.crt";
    int port = 8089;
    std::string backend_host = "127.0.0.1";
    int backend_port = 8090;
    int idle_seconds = env_int("GW_IDLE").value_or(180);
    // The device keeps the TLS session open and re-sends on it (~19 s retry),
    // ignoring close_notify. So by default we never close it ourselves, and
    // open a fresh backend connection per request burst.
    bool close_notify = env_int("GW_CLOSE_NOTIFY").value_or(0) != 0;
    // Close the device session too when the backend closes (close_notify +
    // FIN); this mirrors an upstream server's close when relaying.
    bool mirror_close = env_int("GW_MIRROR_CLOSE").value_or(0) != 0;

    [[nodiscard]] int control_port() const { return port + 10; }

    static Config from_args(std::span<char*> args) {
        Config c;
        auto arg = [&](std::size_t i) -> const char* {
            return i < args.size() ? args[i] : nullptr;
        };
        if (auto v = arg(1)) c.cert = v;
        if (auto v = arg(2)) c.key = v;
        if (auto v = arg(3)) c.client_ca = v;
        if (auto v = arg(4)) c.port = std::atoi(v);
        if (auto v = arg(5)) c.backend_host = v;
        if (auto v = arg(6)) c.backend_port = std::atoi(v);
        return c;
    }
};

// ---- sockets ---------------------------------------------------------------

sockaddr_in make_addr(in_addr_t host, int port) {
    sockaddr_in a{};
    a.sin_family = AF_INET;
    a.sin_addr.s_addr = host;
    a.sin_port = htons(static_cast<uint16_t>(port));
    return a;
}

Fd tcp_listen(in_addr_t host, int port, int backlog, std::string_view what) {
    Fd fd{::socket(AF_INET, SOCK_STREAM, 0)};
    if (!fd) fail_errno(what);
    const int one = 1;
    ::setsockopt(fd.get(), SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
    const auto a = make_addr(host, port);
    if (::bind(fd.get(), reinterpret_cast<const sockaddr*>(&a), sizeof a) < 0 ||
        ::listen(fd.get(), backlog) < 0)
        fail_errno(what);
    return fd;
}

std::optional<Fd> tcp_connect(const std::string& ip, int port) {
    auto a = make_addr(0, port);
    if (::inet_pton(AF_INET, ip.c_str(), &a.sin_addr) != 1) {
        log("backend connect: bad address ", ip);
        return std::nullopt;
    }
    Fd fd{::socket(AF_INET, SOCK_STREAM, 0)};
    if (!fd || ::connect(fd.get(), reinterpret_cast<const sockaddr*>(&a),
                         sizeof a) < 0) {
        log("backend connect: ", std::system_category().message(errno));
        return std::nullopt;
    }
    return fd;
}

// Reads until EOF or until the buffer is full.
std::vector<char> read_all(int fd, std::size_t limit) {
    std::vector<char> out(limit);
    std::size_t total = 0;
    while (total < limit) {
        const ssize_t n = ::read(fd, out.data() + total, limit - total);
        if (n <= 0) break;
        total += static_cast<std::size_t>(n);
    }
    out.resize(total);
    return out;
}

bool write_all(int fd, std::span<const char> data) {
    return ::write(fd, data.data(), data.size()) ==
           static_cast<ssize_t>(data.size());
}

bool ssl_write_all(SSL* ssl, std::span<const char> data) {
    const int n = static_cast<int>(data.size());
    return SSL_write(ssl, data.data(), n) == n;
}

// ---- TLS -------------------------------------------------------------------

SslCtxPtr make_ssl_context(const Config& cfg) {
    SSL_library_init();
    SSL_load_error_strings();
    OpenSSL_add_all_algorithms();

    SslCtxPtr ctx{SSL_CTX_new(SSLv3_server_method())};
    if (!ctx) fail_ssl("SSL_CTX_new");
    SSL_CTX_set_options(ctx.get(), SSL_OP_ALL);
    if (SSL_CTX_use_certificate_chain_file(ctx.get(), cfg.cert.c_str()) <= 0 ||
        SSL_CTX_use_PrivateKey_file(ctx.get(), cfg.key.c_str(),
                                    SSL_FILETYPE_PEM) <= 0)
        fail_ssl("loading certificate or key");
    if (SSL_CTX_set_cipher_list(ctx.get(), "AES128-SHA") <= 0)
        fail_ssl("setting cipher list");
    // Request a client certificate (accepting whatever comes back) and
    // advertise CN=PSv2 Test as the acceptable CA, like ecobee's servers.
    SSL_CTX_set_verify(ctx.get(), SSL_VERIFY_PEER,
                       [](int, X509_STORE_CTX*) { return 1; });
    SSL_CTX_set_client_CA_list(ctx.get(),
                               SSL_load_client_CA_file(cfg.client_ca.c_str()));
    return ctx;
}

// ---- one thermostat session ------------------------------------------------

class Session {
public:
    Session(const Config& cfg, SslPtr ssl, Fd device, int control_fd)
        : cfg_(cfg),
          device_(std::move(device)),
          ssl_(std::move(ssl)),
          control_fd_(control_fd) {}

    // Relays traffic until the session ends; returns the reason it ended.
    std::string_view run() {
        for (;;) {
            fd_set readable;
            FD_ZERO(&readable);
            int ready = 0;
            if (SSL_pending(ssl_.get()) > 0) {
                // Decrypted bytes are already buffered; read them first.
                FD_SET(device_.get(), &readable);
                ready = 1;
            } else {
                FD_SET(device_.get(), &readable);
                FD_SET(control_fd_, &readable);
                if (backend_) FD_SET(backend_.get(), &readable);
                const int max_fd =
                    std::max({device_.get(), control_fd_, backend_.get()});
                timeval timeout{cfg_.idle_seconds, 0};
                ready =
                    ::select(max_fd + 1, &readable, nullptr, nullptr, &timeout);
            }
            if (ready < 0) return "select error";
            if (ready == 0) return "idle timeout (we close)";

            if (FD_ISSET(control_fd_, &readable))
                if (auto why = on_control()) return *why;
            if (backend_ && FD_ISSET(backend_.get(), &readable))
                if (auto why = on_backend()) return *why;
            if (FD_ISSET(device_.get(), &readable))
                if (auto why = on_device()) return *why;
        }
    }

private:
    using Outcome = std::optional<std::string_view>;  // set: the session ends

    // The first n bytes of the receive buffer.
    std::span<const char> received(ssize_t n) const {
        return {buf_.data(), static_cast<std::size_t>(n)};
    }

    Outcome on_control() {
        Fd client{::accept(control_fd_, nullptr, nullptr)};
        if (!client) return std::nullopt;
        const auto data = read_all(client.get(), 64 * 1024);
        client.reset();
        const std::string_view text(data.data(), data.size());
        if (text.starts_with("__DROP__"sv))
            return "drop requested via inject port";
        if (!data.empty()) {
            if (!ssl_write_all(ssl_.get(), data))
                return "inject SSL_write failed";
            log("INJECTED srv->dev ", data.size(), " bytes");
        }
        return std::nullopt;
    }

    Outcome on_backend() {
        const ssize_t n = ::read(backend_.get(), buf_.data(), buf_.size());
        if (n > 0) {
            if (!ssl_write_all(ssl_.get(), received(n)))
                return "SSL_write failed";
            log("srv->dev ", n, " bytes");
            return std::nullopt;
        }
        backend_.reset();
        log("backend done (session kept open)");
        if (cfg_.mirror_close) {
            SSL_shutdown(ssl_.get());
            return "backend closed; mirrored close to device";
        }
        if (cfg_.close_notify) {
            SSL_shutdown(ssl_.get());
            log("sent close_notify");
        }
        return std::nullopt;
    }

    Outcome on_device() {
        const int n =
            SSL_read(ssl_.get(), buf_.data(), static_cast<int>(buf_.size()));
        if (n <= 0) {
            const int err = SSL_get_error(ssl_.get(), n);
            print_ssl_errors();
            switch (err) {
                case SSL_ERROR_ZERO_RETURN: return "device sent close_notify";
                case SSL_ERROR_SYSCALL:
                    return "device TCP EOF/RST (no close_notify)";
                default: return "device SSL error";
            }
        }
        log("dev->srv ", n, " bytes");
        if (!backend_) {
            // A fresh backend connection per request burst, so the bridge
            // sees every attempt.
            auto fd = tcp_connect(cfg_.backend_host, cfg_.backend_port);
            if (!fd) return "backend connect failed";
            backend_ = std::move(*fd);
        }
        if (!write_all(backend_.get(), received(n)))
            return "backend write failed";
        return std::nullopt;
    }

    const Config& cfg_;
    Fd device_;  // declared before ssl_, so the SSL object is freed first
    SslPtr ssl_;
    int control_fd_;
    Fd backend_;
    std::array<char, 16384> buf_{};
};

void serve(const Config& cfg) {
    std::signal(SIGPIPE, SIG_IGN);
    const auto ctx = make_ssl_context(cfg);
    const Fd listener = tcp_listen(htonl(INADDR_ANY), cfg.port, 8, "listen");
    const Fd control = tcp_listen(htonl(INADDR_LOOPBACK), cfg.control_port(), 4,
                                  "control port");
    std::cerr << "[tlsgw] SSLv3 on :" << cfg.port << " -> backend "
              << cfg.backend_host << ':' << cfg.backend_port << std::endl;

    for (;;) {
        sockaddr_in peer{};
        socklen_t peer_len = sizeof peer;
        Fd device{::accept(listener.get(), reinterpret_cast<sockaddr*>(&peer),
                           &peer_len)};
        if (!device) continue;
        std::array<char, INET_ADDRSTRLEN> ip{};
        ::inet_ntop(AF_INET, &peer.sin_addr, ip.data(), ip.size());
        log("conn from ", ip.data());

        SslPtr ssl{SSL_new(ctx.get())};
        SSL_set_fd(ssl.get(), device.get());
        if (SSL_accept(ssl.get()) <= 0) {
            log("SSL_accept failed");
            print_ssl_errors();
            continue;
        }
        Session session(cfg, std::move(ssl), std::move(device), control.get());
        log("session end: ", session.run());
    }
}

}  // namespace

int main(int argc, char** argv) {
    try {
        const auto args = std::span(argv, static_cast<std::size_t>(argc));
        serve(Config::from_args(args));
    } catch (const std::exception& e) {
        std::cerr << "[tlsgw] fatal: " << e.what() << std::endl;
        return 1;
    }
}
