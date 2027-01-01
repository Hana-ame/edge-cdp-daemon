// edge-cdp-daemon (C++17, zero external dependencies, single file)
//
// Transparent CDP proxy: exposes exactly the browser debugging HTTP + WS
// interface, loopback-only with Bearer token auth, and keeps one upstream WS
// to the browser. If that upstream WS drops it tears down downstream clients
// (close 1011), re-reads DevToolsActivePort and reconnects with backoff.

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <bcrypt.h>
#ifdef _MSC_VER
#pragma comment(lib, "bcrypt.lib")
#endif
using sock_t = SOCKET;
#define INVALID_SOCK INVALID_SOCKET
#define SOCK_CLOSE ::closesocket
#define SOCK_ERRNO WSAGetLastError()
#else
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <signal.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <unistd.h>
using sock_t = int;
#define INVALID_SOCK (-1)
#define SOCK_CLOSE ::close
#define SOCK_ERRNO errno
#endif

#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <deque>
#include <fstream>
#include <map>
#include <memory>
#include <mutex>
#include <random>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

#include "protocol_json.h"
#include "protocol_chrome_json.h"

static const char* WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

// ---------------------------------------------------------------------------
// logging (ASCII only; never throws, safe under redirected stdout)
// ---------------------------------------------------------------------------
static void log_line(const char* fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    std::vfprintf(stdout, fmt, ap);
    va_end(ap);
    std::fputc('\n', stdout);
    std::fflush(stdout);
}

static void log_err_line(const char* fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    std::vfprintf(stderr, fmt, ap);
    va_end(ap);
    std::fputc('\n', stderr);
    std::fflush(stderr);
}

// ---------------------------------------------------------------------------
// small utils
// ---------------------------------------------------------------------------
static std::string to_lower(std::string s) {
    for (char& c : s) {
        if (c >= 'A' && c <= 'Z') c = char(c - 'A' + 'a');
    }
    return s;
}

static std::string trim(const std::string& s) {
    size_t a = 0, b = s.size();
    while (a < b && (s[a] == ' ' || s[a] == '\t' || s[a] == '\r' || s[a] == '\n')) ++a;
    while (b > a && (s[b - 1] == ' ' || s[b - 1] == '\t' || s[b - 1] == '\r' || s[b - 1] == '\n')) --b;
    return s.substr(a, b - a);
}

static std::string url_decode(const std::string& s) {
    std::string out;
    out.reserve(s.size());
    for (size_t i = 0; i < s.size(); ++i) {
        if (s[i] == '%' && i + 2 < s.size()) {
            auto hex = [](char c) -> int {
                if (c >= '0' && c <= '9') return c - '0';
                if (c >= 'a' && c <= 'f') return c - 'a' + 10;
                if (c >= 'A' && c <= 'F') return c - 'A' + 10;
                return -1;
            };
            int h = hex(s[i + 1]), l = hex(s[i + 2]);
            if (h >= 0 && l >= 0) {
                out.push_back(char((h << 4) | l));
                i += 2;
                continue;
            }
        }
        out.push_back(s[i]);
    }
    return out;
}

static bool valid_utf8(const std::string& s) {
    size_t i = 0, n = s.size();
    while (i < n) {
        unsigned char c = (unsigned char)s[i];
        if (c < 0x80) { ++i; continue; }
        size_t extra = 0;
        if ((c & 0xE0) == 0xC0) {
            if (c < 0xC2) return false;
            extra = 1;
        } else if ((c & 0xF0) == 0xE0) {
            extra = 2;
        } else if ((c & 0xF8) == 0xF0) {
            if (c > 0xF4) return false;
            extra = 3;
        } else {
            return false;
        }
        if (i + extra >= n) return false;
        unsigned char c1 = (unsigned char)s[i + 1];
        if ((c1 & 0xC0) != 0x80) return false;
        if (c == 0xE0 && c1 < 0xA0) return false;
        if (c == 0xED && c1 >= 0xA0) return false;
        if (c == 0xF0 && c1 < 0x90) return false;
        if (c == 0xF4 && c1 >= 0x90) return false;
        for (size_t k = 2; k <= extra; ++k) {
            if ((((unsigned char)s[i + k]) & 0xC0) != 0x80) return false;
        }
        i += extra + 1;
    }
    return true;
}

static void replace_all(std::string& s, const std::string& from, const std::string& to) {
    if (from.empty()) return;
    size_t pos = 0;
    while ((pos = s.find(from, pos)) != std::string::npos) {
        s.replace(pos, from.size(), to);
        pos += to.size();
    }
}

static bool socket_write_all(sock_t s, const char* data, size_t n) {
    size_t sent = 0;
    while (sent < n) {
#ifdef _WIN32
        int k = ::send(s, data + sent, (int)std::min<size_t>(n - sent, 1 << 20), 0);
#else
        ssize_t k = ::send(s, data + sent, n - sent, 0);
#endif
        if (k < 0) {
#ifndef _WIN32
            if (errno == EINTR) continue;
#endif
            return false;
        }
        if (k == 0) return false;
        sent += (size_t)k;
    }
    return true;
}

static bool socket_write_all(sock_t s, const std::string& data) {
    return socket_write_all(s, data.data(), data.size());
}

static long long socket_recv_some(sock_t s, char* buf, size_t n) {
    for (;;) {
#ifdef _WIN32
        int k = ::recv(s, buf, (int)std::min<size_t>(n, 1 << 20), 0);
        if (k < 0) {
            int e = WSAGetLastError();
            if (e == WSAEINTR) continue;
        }
        return k;
#else
        ssize_t k = ::recv(s, buf, n, 0);
        if (k < 0 && errno == EINTR) continue;
        return k;
#endif
    }
}

static bool set_nonblocking(sock_t s, bool nb) {
#ifdef _WIN32
    u_long on = nb ? 1 : 0;
    return ioctlsocket(s, FIONBIO, &on) == 0;
#else
    int flags = fcntl(s, F_GETFL, 0);
    if (flags < 0) return false;
    if (nb) flags |= O_NONBLOCK;
    else flags &= ~O_NONBLOCK;
    return fcntl(s, F_SETFL, flags) == 0;
#endif
}

static void set_nodelay(sock_t s) {
    int one = 1;
    setsockopt(s, IPPROTO_TCP, TCP_NODELAY, (const char*)&one, sizeof(one));
}

// timeout_ms < 0: infinite
static int wait_socket(sock_t s, bool for_write, long long timeout_ms) {
    fd_set fds;
    FD_ZERO(&fds);
    FD_SET(s, &fds);
    struct timeval tv;
    struct timeval* ptv = nullptr;
    if (timeout_ms >= 0) {
        tv.tv_sec = (long)(timeout_ms / 1000);
        tv.tv_usec = (long)((timeout_ms % 1000) * 1000);
        ptv = &tv;
    }
#ifdef _WIN32
    int n = select(0, for_write ? nullptr : &fds, for_write ? &fds : nullptr, nullptr, ptv);
#else
    int n = select((int)s + 1, for_write ? nullptr : &fds, for_write ? &fds : nullptr, nullptr, ptv);
#endif
    if (n < 0) return -1;
    return n;
}

static long long now_ms() {
    using namespace std::chrono;
    return duration_cast<milliseconds>(steady_clock::now().time_since_epoch()).count();
}

static std::string sockaddr_to_ip(const sockaddr_storage& ss) {
    char host[NI_MAXHOST] = {0};
    int len = 0;
    if (ss.ss_family == AF_INET) len = (int)sizeof(sockaddr_in);
    else if (ss.ss_family == AF_INET6) len = (int)sizeof(sockaddr_in6);
    else return "";
    if (getnameinfo((const sockaddr*)&ss, len, host, sizeof(host), nullptr, 0, NI_NUMERICHOST) != 0) return "";
    std::string h(host);
    if (h.rfind("::ffff:", 0) == 0) h = h.substr(7);
    return h;
}

static sock_t connect_tcp(const std::string& host, int port, long long timeout_ms) {
    struct addrinfo hints;
    std::memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_protocol = IPPROTO_TCP;
    struct addrinfo* res = nullptr;
    std::string portstr = std::to_string(port);
    if (getaddrinfo(host.c_str(), portstr.c_str(), &hints, &res) != 0 || !res) {
        throw std::runtime_error("resolve failed");
    }
    sock_t s = INVALID_SOCK;
    for (struct addrinfo* ai = res; ai; ai = ai->ai_next) {
        sock_t fd = ::socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
        if (fd == INVALID_SOCK) continue;
        if (timeout_ms < 0) {
            if (::connect(fd, ai->ai_addr, (int)ai->ai_addrlen) == 0) {
                set_nodelay(fd);
                s = fd;
                break;
            }
            SOCK_CLOSE(fd);
        } else {
            set_nonblocking(fd, true);
#ifdef _WIN32
            int rc = ::connect(fd, ai->ai_addr, (int)ai->ai_addrlen);
            bool inprog = (rc != 0 && WSAGetLastError() == WSAEWOULDBLOCK);
#else
            int rc = ::connect(fd, ai->ai_addr, ai->ai_addrlen);
            bool inprog = (rc != 0 && (errno == EINPROGRESS || errno == EWOULDBLOCK));
#endif
            if (rc == 0) {
                set_nonblocking(fd, false);
                s = fd;
                break;
            }
            if (!inprog) {
                SOCK_CLOSE(fd);
                continue;
            }
            int w = wait_socket(fd, true, timeout_ms);
            if (w <= 0) {
                SOCK_CLOSE(fd);
                continue;
            }
            int err = 0;
#ifdef _WIN32
            int elen = (int)sizeof(err);
#else
            socklen_t elen = sizeof(err);
#endif
            if (getsockopt(fd, SOL_SOCKET, SO_ERROR, (char*)&err, &elen) != 0 || err != 0) {
                SOCK_CLOSE(fd);
                continue;
            }
            set_nonblocking(fd, false);
            set_nodelay(fd);
            s = fd;
            break;
        }
    }
    freeaddrinfo(res);
    if (s == INVALID_SOCK) throw std::runtime_error("connect failed");
    return s;
}

static sock_t listen_tcp(const std::string& host, int port) {
    struct addrinfo hints;
    std::memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_INET;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_PASSIVE;
    struct addrinfo* res = nullptr;
    std::string portstr = std::to_string(port);
    const char* h = (host.empty() || host == "0.0.0.0") ? "0.0.0.0" : host.c_str();
    if (getaddrinfo(h, portstr.c_str(), &hints, &res) != 0 || !res) {
        throw std::runtime_error("resolve listen address failed");
    }
    sock_t s = INVALID_SOCK;
    for (struct addrinfo* ai = res; ai; ai = ai->ai_next) {
        sock_t fd = ::socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
        if (fd == INVALID_SOCK) continue;
#ifdef _WIN32
#ifdef SO_EXCLUSIVEADDRUSE
        int excl = 1;
        setsockopt(fd, SOL_SOCKET, SO_EXCLUSIVEADDRUSE, (const char*)&excl, sizeof(excl));
#endif
#else
        int yes = 1;
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, (const char*)&yes, sizeof(yes));
#endif
        if (::bind(fd, ai->ai_addr, (int)ai->ai_addrlen) == 0 && ::listen(fd, 64) == 0) {
            s = fd;
            break;
        }
        SOCK_CLOSE(fd);
    }
    freeaddrinfo(res);
    if (s == INVALID_SOCK) throw std::runtime_error("bind/listen failed");
    return s;
}

// ---------------------------------------------------------------------------
// SHA1 + Base64
// ---------------------------------------------------------------------------
struct Sha1 {
    uint32_t h[5] = {0x67452301u, 0xEFCDAB89u, 0x98BADCFEu, 0x10325476u, 0xC3D2E1F0u};
    std::string buf;
    uint64_t total = 0;

    static uint32_t rol(uint32_t v, int b) { return (v << b) | (v >> (32 - b)); }

    void block(const unsigned char* p) {
        uint32_t w[80];
        for (int i = 0; i < 16; ++i) {
            w[i] = ((uint32_t)p[i * 4] << 24) | ((uint32_t)p[i * 4 + 1] << 16) |
                   ((uint32_t)p[i * 4 + 2] << 8) | (uint32_t)p[i * 4 + 3];
        }
        for (int i = 16; i < 80; ++i) w[i] = rol(w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16], 1);
        uint32_t a = h[0], b = h[1], c = h[2], d = h[3], e = h[4];
        for (int i = 0; i < 80; ++i) {
            uint32_t f, k;
            if (i < 20) { f = (b & c) | ((~b) & d); k = 0x5A827999u; }
            else if (i < 40) { f = b ^ c ^ d; k = 0x6ED9EBA1u; }
            else if (i < 60) { f = (b & c) | (b & d) | (c & d); k = 0x8F1BBCDCu; }
            else { f = b ^ c ^ d; k = 0xCA62C1D6u; }
            uint32_t t = rol(a, 5) + f + e + k + w[i];
            e = d; d = c; c = rol(b, 30); b = a; a = t;
        }
        h[0] += a; h[1] += b; h[2] += c; h[3] += d; h[4] += e;
    }

    void update(const char* data, size_t n) {
        total += n;
        buf.append(data, n);
        size_t off = 0;
        while (buf.size() - off >= 64) {
            block((const unsigned char*)buf.data() + off);
            off += 64;
        }
        if (off) buf.erase(0, off);
    }

    std::string digest() {
        uint64_t bits = total * 8;
        std::string pad = buf;
        pad.push_back((char)0x80);
        while (pad.size() % 64 != 56) pad.push_back((char)0);
        for (int i = 7; i >= 0; --i) pad.push_back((char)((bits >> (i * 8)) & 0xFF));
        for (size_t off = 0; off < pad.size(); off += 64) block((const unsigned char*)pad.data() + off);
        std::string out(20, '\0');
        for (int i = 0; i < 5; ++i) {
            out[i * 4] = (char)((h[i] >> 24) & 0xFF);
            out[i * 4 + 1] = (char)((h[i] >> 16) & 0xFF);
            out[i * 4 + 2] = (char)((h[i] >> 8) & 0xFF);
            out[i * 4 + 3] = (char)(h[i] & 0xFF);
        }
        return out;
    }
};

static std::string sha1_raw(const std::string& data) {
    Sha1 s;
    s.update(data.data(), data.size());
    return s.digest();
}

static std::string base64_encode(const std::string& in) {
    static const char* tbl = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    size_t i = 0;
    while (i + 2 < in.size()) {
        unsigned v = ((unsigned char)in[i] << 16) | ((unsigned char)in[i + 1] << 8) | (unsigned char)in[i + 2];
        out.push_back(tbl[(v >> 18) & 63]);
        out.push_back(tbl[(v >> 12) & 63]);
        out.push_back(tbl[(v >> 6) & 63]);
        out.push_back(tbl[v & 63]);
        i += 3;
    }
    if (i + 1 == in.size()) {
        unsigned v = ((unsigned char)in[i] << 16);
        out.push_back(tbl[(v >> 18) & 63]);
        out.push_back(tbl[(v >> 12) & 63]);
        out += "==";
    } else if (i + 2 == in.size()) {
        unsigned v = ((unsigned char)in[i] << 16) | ((unsigned char)in[i + 1] << 8);
        out.push_back(tbl[(v >> 18) & 63]);
        out.push_back(tbl[(v >> 12) & 63]);
        out.push_back(tbl[(v >> 6) & 63]);
        out.push_back('=');
    }
    return out;
}

static std::string random_bytes(size_t n) {
    std::string out(n, '\0');
    if (n == 0) return out;
#ifdef _WIN32
    if (BCryptGenRandom(nullptr, (PUCHAR)&out[0], (ULONG)n, BCRYPT_USE_SYSTEM_PREFERRED_RNG) == 0) {
        return out;
    }
#else
    int fd = ::open("/dev/urandom", O_RDONLY);
    if (fd >= 0) {
        size_t got = 0;
        while (got < n) {
            ssize_t r = ::read(fd, &out[got], n - got);
            if (r < 0) {
                if (errno == EINTR) continue;
                break;
            }
            if (r == 0) break;
            got += (size_t)r;
        }
        ::close(fd);
        if (got == n) return out;
    }
#endif
    throw std::runtime_error("system CSPRNG unavailable");
}

// ---------------------------------------------------------------------------
// minimal JSON parser / serializer
// ---------------------------------------------------------------------------
struct Json {
    enum Type { NUL, BOOL, NUM, STR, ARR, OBJ } type = NUL;
    bool b = false;
    std::string s;  // string value or raw number token
    std::vector<Json> a;
    std::vector<std::pair<std::string, Json>> o;

    static Json null() { return Json(); }
    static Json boolean(bool v) { Json j; j.type = BOOL; j.b = v; return j; }
    static Json num(long long v) { Json j; j.type = NUM; j.s = std::to_string(v); return j; }
    static Json str(const std::string& v) { Json j; j.type = STR; j.s = v; return j; }
    static Json arr() { Json j; j.type = ARR; return j; }
    static Json obj() { Json j; j.type = OBJ; return j; }

    bool is_obj() const { return type == OBJ; }
    bool is_arr() const { return type == ARR; }
    bool is_str() const { return type == STR; }
    bool is_null() const { return type == NUL; }

    const Json* get(const std::string& key) const {
        if (type != OBJ) return nullptr;
        for (size_t i = o.size(); i > 0; --i) if (o[i - 1].first == key) return &o[i - 1].second;
        return nullptr;
    }
    Json* find(const std::string& key) {
        if (type != OBJ) return nullptr;
        for (size_t i = o.size(); i > 0; --i) if (o[i - 1].first == key) return &o[i - 1].second;
        return nullptr;
    }
    void set(const std::string& key, Json v) {
        if (type != OBJ) { type = OBJ; o.clear(); }
        for (auto& kv : o) {
            if (kv.first == key) { kv.second = std::move(v); return; }
        }
        o.emplace_back(key, std::move(v));
    }
    void erase(const std::string& key) {
        if (type != OBJ) return;
        for (size_t i = 0; i < o.size(); ++i) {
            if (o[i].first == key) { o.erase(o.begin() + (long)i); return; }
        }
    }
    long long as_i64() const {
        if (type != NUM) return 0;
        char* end = nullptr;
        long long v = std::strtoll(s.c_str(), &end, 10);
        if (!end || *end != '\0') return 0;
        return v;
    }

    static std::string escape_str(const std::string& v) {
        std::string out;
        out.reserve(v.size() + 2);
        out.push_back('"');
        for (unsigned char c : v) {
            switch (c) {
                case '"': out += "\\\""; break;
                case '\\': out += "\\\\"; break;
                case '\b': out += "\\b"; break;
                case '\f': out += "\\f"; break;
                case '\n': out += "\\n"; break;
                case '\r': out += "\\r"; break;
                case '\t': out += "\\t"; break;
                default:
                    if (c < 0x20) {
                        char buf[8];
                        std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                        out += buf;
                    } else {
                        out.push_back((char)c);
                    }
            }
        }
        out.push_back('"');
        return out;
    }

    std::string dump() const {
        switch (type) {
            case NUL: return "null";
            case BOOL: return b ? "true" : "false";
            case NUM: return s.empty() ? "0" : s;
            case STR: return escape_str(s);
            case ARR: {
                std::string out = "[";
                for (size_t i = 0; i < a.size(); ++i) {
                    if (i) out.push_back(',');
                    out += a[i].dump();
                }
                out.push_back(']');
                return out;
            }
            case OBJ: {
                std::string out = "{";
                for (size_t i = 0; i < o.size(); ++i) {
                    if (i) out.push_back(',');
                    out += escape_str(o[i].first);
                    out.push_back(':');
                    out += o[i].second.dump();
                }
                out.push_back('}');
                return out;
            }
        }
        return "null";
    }

    struct Parser {
        const std::string& src;
        size_t p = 0;
        int depth = 0;
        explicit Parser(const std::string& s) : src(s) {}
        void ws() {
            while (p < src.size() && (src[p] == ' ' || src[p] == '\t' || src[p] == '\r' || src[p] == '\n')) ++p;
        }
        static void append_utf8(std::string& out, unsigned cp) {
            if (cp >= 0xD800 && cp <= 0xDFFF) cp = 0xFFFD;
            if (cp <= 0x7F) out.push_back((char)cp);
            else if (cp <= 0x7FF) {
                out.push_back((char)(0xC0 | (cp >> 6)));
                out.push_back((char)(0x80 | (cp & 0x3F)));
            } else if (cp <= 0xFFFF) {
                out.push_back((char)(0xE0 | (cp >> 12)));
                out.push_back((char)(0x80 | ((cp >> 6) & 0x3F)));
                out.push_back((char)(0x80 | (cp & 0x3F)));
            } else {
                out.push_back((char)(0xF0 | (cp >> 18)));
                out.push_back((char)(0x80 | ((cp >> 12) & 0x3F)));
                out.push_back((char)(0x80 | ((cp >> 6) & 0x3F)));
                out.push_back((char)(0x80 | (cp & 0x3F)));
            }
        }
        bool parse_hex4(unsigned& v) {
            if (p + 4 > src.size()) return false;
            v = 0;
            for (int i = 0; i < 4; ++i) {
                char c = src[p++];
                int h;
                if (c >= '0' && c <= '9') h = c - '0';
                else if (c >= 'a' && c <= 'f') h = c - 'a' + 10;
                else if (c >= 'A' && c <= 'F') h = c - 'A' + 10;
                else return false;
                v = (v << 4) | (unsigned)h;
            }
            return true;
        }
        bool parse_string(std::string& out) {
            if (p >= src.size() || src[p] != '"') return false;
            ++p;
            out.clear();
            while (p < src.size()) {
                unsigned char c = (unsigned char)src[p++];
                if (c == '"') return true;
                if (c == '\\') {
                    if (p >= src.size()) return false;
                    char e = src[p++];
                    switch (e) {
                        case '"': out.push_back('"'); break;
                        case '\\': out.push_back('\\'); break;
                        case '/': out.push_back('/'); break;
                        case 'b': out.push_back('\b'); break;
                        case 'f': out.push_back('\f'); break;
                        case 'n': out.push_back('\n'); break;
                        case 'r': out.push_back('\r'); break;
                        case 't': out.push_back('\t'); break;
                        case 'u': {
                            unsigned cp;
                            if (!parse_hex4(cp)) return false;
                            if (cp >= 0xD800 && cp <= 0xDBFF) {
                                if (p + 2 <= src.size() && src[p] == '\\' && src[p + 1] == 'u') {
                                    p += 2;
                                    unsigned lo;
                                    if (!parse_hex4(lo)) return false;
                                    if (lo >= 0xDC00 && lo <= 0xDFFF) {
                                        cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                                    } else {
                                        append_utf8(out, cp);
                                        cp = lo;
                                    }
                                }
                            }
                            append_utf8(out, cp);
                            break;
                        }
                        default: return false;
                    }
                } else if (c < 0x20) {
                    return false;
                } else {
                    out.push_back((char)c);
                }
            }
            return false;
        }
        bool parse_value(Json& out) {
            ws();
            if (p >= src.size()) return false;
            if (++depth > 1024) return false;
            bool ok = false;
            char c = src[p];
            if (c == '{') {
                ++p;
                out = Json::obj();
                ws();
                if (p < src.size() && src[p] == '}') { ++p; ok = true; }
                else {
                    while (true) {
                        ws();
                        std::string key;
                        if (!parse_string(key)) break;
                        ws();
                        if (p >= src.size() || src[p] != ':') break;
                        ++p;
                        Json v;
                        if (!parse_value(v)) break;
                        out.o.emplace_back(std::move(key), std::move(v));
                        ws();
                        if (p >= src.size()) break;
                        if (src[p] == ',') { ++p; continue; }
                        if (src[p] == '}') { ++p; ok = true; }
                        break;
                    }
                }
            } else if (c == '[') {
                ++p;
                out = Json::arr();
                ws();
                if (p < src.size() && src[p] == ']') { ++p; ok = true; }
                else {
                    while (true) {
                        Json v;
                        if (!parse_value(v)) break;
                        out.a.push_back(std::move(v));
                        ws();
                        if (p >= src.size()) break;
                        if (src[p] == ',') { ++p; continue; }
                        if (src[p] == ']') { ++p; ok = true; }
                        break;
                    }
                }
            } else if (c == '"') {
                std::string v;
                if (parse_string(v)) { out = Json::str(v); ok = true; }
            } else if (c == 't') {
                if (src.compare(p, 4, "true") == 0) { p += 4; out = Json::boolean(true); ok = true; }
            } else if (c == 'f') {
                if (src.compare(p, 5, "false") == 0) { p += 5; out = Json::boolean(false); ok = true; }
            } else if (c == 'n') {
                if (src.compare(p, 4, "null") == 0) { p += 4; out = Json::null(); ok = true; }
            } else if (c == '-' || (c >= '0' && c <= '9')) {
                size_t start = p;
                bool num_ok = true;
                if (src[p] == '-') ++p;
                if (p >= src.size() || src[p] < '0' || src[p] > '9') {
                    num_ok = false;
                } else if (src[p] == '0') {
                    ++p;
                } else {
                    while (p < src.size() && src[p] >= '0' && src[p] <= '9') ++p;
                }
                if (num_ok && p < src.size() && src[p] == '.') {
                    ++p;
                    if (p >= src.size() || src[p] < '0' || src[p] > '9') num_ok = false;
                    else while (p < src.size() && src[p] >= '0' && src[p] <= '9') ++p;
                }
                if (num_ok && p < src.size() && (src[p] == 'e' || src[p] == 'E')) {
                    ++p;
                    if (p < src.size() && (src[p] == '+' || src[p] == '-')) ++p;
                    if (p >= src.size() || src[p] < '0' || src[p] > '9') num_ok = false;
                    else while (p < src.size() && src[p] >= '0' && src[p] <= '9') ++p;
                }
                if (num_ok) {
                    out = Json(); out.type = NUM; out.s = src.substr(start, p - start); ok = true;
                }
            }
            --depth;
            return ok;
        }
    };

    static bool parse(const std::string& text, Json& out) {
        Parser ps(text);
        Json v;
        if (!ps.parse_value(v)) return false;
        ps.ws();
        if (ps.p != text.size()) return false;
        out = std::move(v);
        return true;
    }
};

// ---------------------------------------------------------------------------
// security / audit configuration helpers
// ---------------------------------------------------------------------------
static const size_t MAX_WS_FRAME = 128u * 1024u * 1024u;
static const size_t MAX_WS_MESSAGE = 128u * 1024u * 1024u;
static const size_t MAX_HTTP_HEAD = 64u * 1024u;
static const size_t MAX_HTTP_BODY = 64u * 1024u * 1024u;
static std::string AUTH_TOKEN;
static std::string AUDIT_LOG_PATH;
static std::ofstream AUDIT_FILE;
static bool AUDIT_OPEN = false;
static bool NO_FOCUS = false;
static std::mutex AUDIT_MUTEX;

struct WsTooLargeException : std::runtime_error {
    WsTooLargeException() : std::runtime_error("ws message too large") {}
};

static std::string utc_iso() {
    using namespace std::chrono;
    auto now = system_clock::now();
    auto ms = duration_cast<milliseconds>(now.time_since_epoch()) % 1000;
    if (ms.count() < 0) ms += milliseconds(1000);
    std::time_t t = system_clock::to_time_t(now);
    std::tm tm{};
#ifdef _WIN32
    gmtime_s(&tm, &t);
#else
    gmtime_r(&t, &tm);
#endif
    char buf[80];
    std::snprintf(buf, sizeof(buf), "%04d-%02d-%02dT%02d:%02d:%02d.%03lldZ",
                  tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday,
                  tm.tm_hour, tm.tm_min, tm.tm_sec, (long long)ms.count());
    return std::string(buf);
}

// Metadata-only JSONL audit log: never write token, headers, bodies or CDP params.
static void audit_event(const std::string& event, Json fields) {
    if (!AUDIT_OPEN) return;
    Json rec = Json::obj();
    rec.set("ts", Json::str(utc_iso()));
    rec.set("event", Json::str(event));
    if (fields.is_obj()) {
        for (const auto& kv : fields.o) rec.set(kv.first, kv.second);
    }
    std::string line = rec.dump() + "\n";
    std::lock_guard<std::mutex> lk(AUDIT_MUTEX);
    if (!AUDIT_OPEN) return;
    AUDIT_FILE.write(line.data(), (std::streamsize)line.size());
    AUDIT_FILE.flush();
}

static std::string strip_query(const std::string& target) {
    size_t pos = target.find_first_of("?#");
    return pos == std::string::npos ? target : target.substr(0, pos);
}

static std::string LISTEN_HOST = "0.0.0.0";

static bool is_loopback_listen() {
    std::string lh = to_lower(trim(LISTEN_HOST));
    return lh == "127.0.0.1" || lh == "localhost" || lh == "::1";
}

static bool is_valid_host_header(const std::string& value) {
    std::string h = trim(value);
    if (h.empty()) return false;
    for (unsigned char c : h) {
        if (c < 0x21 || c > 0x7e) return false;
    }
    if (h[0] == '[') {
        size_t end = h.find(']');
        if (end == std::string::npos || end < 2) return false;
        std::string rest = h.substr(end + 1);
        if (!rest.empty()) {
            if (rest.size() < 2 || rest[0] != ':') return false;
            for (size_t i = 1; i < rest.size(); ++i) {
                if (rest[i] < '0' || rest[i] > '9') return false;
            }
            try {
                int p = std::stoi(rest.substr(1));
                if (p < 1 || p > 65535) return false;
            } catch (...) { return false; }
        }
        return true;
    }
    size_t colon = h.find(':');
    if (colon != std::string::npos) {
        if (h.find(':', colon + 1) != std::string::npos) return false;
        std::string name = h.substr(0, colon);
        std::string ps = h.substr(colon + 1);
        if (name.empty() || ps.empty()) return false;
        for (char c : ps) {
            if (c < '0' || c > '9') return false;
        }
        try {
            int p = std::stoi(ps);
            if (p < 1 || p > 65535) return false;
        } catch (...) { return false; }
    }
    return true;
}

static bool is_loopback_host(const std::string& value) {
    std::string h = to_lower(trim(value));
    if (h.empty()) return false;
    for (char c : h) {
        if (c == ' ' || c == '\t' || c == '\r' || c == '\n') return false;
    }
    if (h[0] == '[') {
        size_t end = h.find(']');
        if (end == std::string::npos) return false;
        std::string name = h.substr(1, end - 1);
        std::string rest = h.substr(end + 1);
        if (!rest.empty()) {
            if (rest.size() < 2 || rest[0] != ':') return false;
            for (size_t i = 1; i < rest.size(); ++i) {
                if (rest[i] < '0' || rest[i] > '9') return false;
            }
            try {
                int p = std::stoi(rest.substr(1));
                if (p < 1 || p > 65535) return false;
            } catch (...) { return false; }
        }
        return name == "::1";
    }
    size_t colon = h.find(':');
    if (colon != std::string::npos) {
        if (h.find(':', colon + 1) != std::string::npos) return false;
        std::string name = h.substr(0, colon);
        std::string ps = h.substr(colon + 1);
        if (ps.empty()) return false;
        for (char c : ps) {
            if (c < '0' || c > '9') return false;
        }
        try {
            int p = std::stoi(ps);
            if (p < 1 || p > 65535) return false;
        } catch (...) { return false; }
        return name == "127.0.0.1" || name == "localhost";
    }
    return h == "127.0.0.1" || h == "localhost";
}

static bool constant_time_eq(const std::string& a, const std::string& b) {
    if (a.size() != b.size()) return false;
    unsigned char diff = 0;
    for (size_t i = 0; i < a.size(); ++i) {
        diff |= (unsigned char)(a[i] ^ b[i]);
    }
    return diff == 0;
}

static bool bearer_ok(const std::string& header_value) {
    std::string h = trim(header_value);
    if (h.size() < 7) return false;
    std::string scheme = to_lower(h.substr(0, 6));
    if (scheme != "bearer") return false;
    if (h[6] != ' ' && h[6] != '\t') return false;
    std::string got = trim(h.substr(7));
    return constant_time_eq(got, AUTH_TOKEN);
}

// ---------------------------------------------------------------------------
// WebSocket framing helpers
// ---------------------------------------------------------------------------
struct WsFrame {
    bool fin = false;
    int opcode = 0;
    std::string payload;
};

static std::string ws_encode_frame(int opcode, const std::string& payload, bool mask) {
    std::string out;
    out.reserve(payload.size() + 14);
    out.push_back((char)(0x80 | (opcode & 0x0F)));
    size_t n = payload.size();
    unsigned char mbit = mask ? 0x80 : 0;
    if (n < 126) {
        out.push_back((char)(mbit | (unsigned char)n));
    } else if (n < 65536) {
        out.push_back((char)(mbit | 126));
        out.push_back((char)((n >> 8) & 0xFF));
        out.push_back((char)(n & 0xFF));
    } else {
        out.push_back((char)(mbit | 127));
        uint64_t len64 = (uint64_t)n;
        for (int i = 7; i >= 0; --i) out.push_back((char)((len64 >> (i * 8)) & 0xFF));
    }
    if (mask) {
        unsigned char key[4];
        std::string r = random_bytes(4);
        for (int i = 0; i < 4; ++i) key[i] = (unsigned char)r[i];
        out.append((char*)key, 4);
        size_t start = out.size();
        out.append(payload);
        for (size_t i = 0; i < n; ++i) out[start + i] = (char)((unsigned char)out[start + i] ^ key[i & 3]);
    } else {
        out.append(payload);
    }
    return out;
}

// Returns false if the buffer does not contain a complete frame yet.
// Throws std::runtime_error on invalid/oversized frames.
static bool ws_try_pop(std::string& buf, WsFrame& out) {
    if (buf.size() < 2) return false;
    unsigned char b0 = (unsigned char)buf[0];
    unsigned char b1 = (unsigned char)buf[1];
    bool fin = (b0 & 0x80) != 0;
    int opcode = b0 & 0x0F;
    bool masked = (b1 & 0x80) != 0;
    uint64_t len = (uint64_t)(b1 & 0x7F);
    size_t idx = 2;
    if (len == 126) {
        if (buf.size() < 4) return false;
        len = ((uint64_t)(unsigned char)buf[2] << 8) | (unsigned char)buf[3];
        idx = 4;
    } else if (len == 127) {
        if (buf.size() < 10) return false;
        len = 0;
        for (int i = 0; i < 8; ++i) len = (len << 8) | (unsigned char)buf[2 + i];
        idx = 10;
    }
    if (len > (uint64_t)MAX_WS_FRAME) throw WsTooLargeException();
    unsigned char mask[4] = {0, 0, 0, 0};
    if (masked) {
        if (buf.size() < idx + 4) return false;
        for (int i = 0; i < 4; ++i) mask[i] = (unsigned char)buf[idx + i];
        idx += 4;
    }
    if (buf.size() < idx + (size_t)len) return false;
    std::string payload = buf.substr(idx, (size_t)len);
    if (masked) {
        for (size_t i = 0; i < payload.size(); ++i) payload[i] = (char)((unsigned char)payload[i] ^ mask[i & 3]);
    }
    out.fin = fin;
    out.opcode = opcode;
    out.payload = std::move(payload);
    buf.erase(0, idx + (size_t)len);
    return true;
}

static bool recv_until_delim(sock_t s, std::string& buf, const std::string& delim,
                             long long timeout_ms, std::string& head, size_t max_bytes = 0) {
    long long deadline = (timeout_ms >= 0) ? now_ms() + timeout_ms : -1;
    for (;;) {
        size_t pos = buf.find(delim);
        if (pos != std::string::npos) {
            if (max_bytes > 0 && pos > max_bytes) return false;
            head = buf.substr(0, pos);
            buf.erase(0, pos + delim.size());
            return true;
        }
        if (max_bytes > 0 && buf.size() > max_bytes + delim.size()) return false;
        if (timeout_ms >= 0) {
            long long rem = deadline - now_ms();
            if (rem <= 0) return false;
            int w = wait_socket(s, false, rem);
            if (w <= 0) return false;
        }
        char tmp[65536];
        long long n = socket_recv_some(s, tmp, sizeof(tmp));
        if (n <= 0) return false;
        buf.append(tmp, (size_t)n);
    }
}

static bool recv_at_least(sock_t s, std::string& buf, size_t need, long long deadline) {
    while (buf.size() < need) {
        if (deadline >= 0) {
            long long rem = deadline - now_ms();
            if (rem <= 0) return false;
            if (wait_socket(s, false, rem) <= 0) return false;
        }
        char tmp[65536];
        long long n = socket_recv_some(s, tmp, sizeof(tmp));
        if (n <= 0) return false;
        buf.append(tmp, (size_t)n);
    }
    return true;
}

// ---------------------------------------------------------------------------
// HTTP header / request / response helpers
// ---------------------------------------------------------------------------
struct Header {
    std::string name;
    std::string value;
};

static const Header* find_header(const std::vector<Header>& headers, const std::string& lower_name) {
    for (const auto& h : headers) {
        if (to_lower(h.name) == lower_name) return &h;
    }
    return nullptr;
}

static std::string get_header(const std::vector<Header>& headers, const std::string& lower_name,
                              const std::string& def = "") {
    const Header* h = find_header(headers, lower_name);
    return h ? h->value : def;
}

struct HttpRequest {
    std::string method;
    std::string target;
    std::string version;
    std::vector<Header> headers;
    std::string body;
};

struct HttpResponse {
    int status = 0;
    std::string reason;
    std::vector<Header> headers;
    std::string body;
};

static void parse_headers(const std::string& head, size_t first_line_end, std::vector<Header>& out) {
    size_t pos = first_line_end;
    while (pos < head.size()) {
        size_t eol = head.find("\r\n", pos);
        if (eol == std::string::npos) eol = head.size();
        std::string line = head.substr(pos, eol - pos);
        pos = eol + 2;
        if (line.empty()) continue;
        size_t colon = line.find(':');
        if (colon == std::string::npos) continue;
        Header h;
        h.name = trim(line.substr(0, colon));
        h.value = trim(line.substr(colon + 1));
        out.push_back(std::move(h));
    }
}

static int count_header(const std::vector<Header>& hs, const std::string& lower_name);

static bool read_http_request(sock_t s, std::string& buf, HttpRequest& req, int& err_status) {
    err_status = 0;
    std::string head;
    if (!recv_until_delim(s, buf, "\r\n\r\n", 60000, head, MAX_HTTP_HEAD)) return false;
    size_t line_end = head.find("\r\n");
    std::string first = (line_end == std::string::npos) ? head : head.substr(0, line_end);
    std::istringstream iss(first);
    if (!(iss >> req.method >> req.target >> req.version)) return false;
    parse_headers(head, line_end == std::string::npos ? head.size() : line_end + 2, req.headers);
    long long deadline = now_ms() + 60000;
    std::string te = to_lower(get_header(req.headers, "transfer-encoding"));
    if (te.find("chunked") != std::string::npos) {
        std::string body;
        for (;;) {
            std::string size_line;
            long long rem = deadline - now_ms();
            if (rem <= 0 || !recv_until_delim(s, buf, "\r\n", rem, size_line, 4096)) {
                err_status = 400;
                return false;
            }
            size_t semi = size_line.find(';');
            if (semi != std::string::npos) size_line = size_line.substr(0, semi);
            size_line = trim(size_line);
            if (size_line.empty()) { err_status = 400; return false; }
            size_t chunk = 0;
            try {
                size_t idx = 0;
                chunk = (size_t)std::stoull(size_line, &idx, 16);
                if (idx != size_line.size()) throw std::runtime_error("bad");
            } catch (...) { err_status = 400; return false; }
            if (chunk == 0) {
                std::string trailer;
                while (true) {
                    long long trem = deadline - now_ms();
                    if (trem <= 0 || !recv_until_delim(s, buf, "\r\n", trem, trailer, 4096)) break;
                    if (trailer.empty()) break;
                }
                break;
            }
            if (chunk > MAX_HTTP_BODY || body.size() + chunk > MAX_HTTP_BODY) {
                err_status = 413;
                return false;
            }
            if (!recv_at_least(s, buf, chunk + 2, deadline)) return false;
            body.append(buf, 0, chunk);
            buf.erase(0, chunk + 2);
        }
        req.body = std::move(body);
        return true;
    }
    int cl_count = count_header(req.headers, "content-length");
    if (cl_count > 1) { err_status = 400; return false; }
    size_t cl = 0;
    if (cl_count == 1) {
        std::string v = trim(get_header(req.headers, "content-length"));
        if (v.empty()) { err_status = 400; return false; }
        for (char c : v) {
            if (c < '0' || c > '9') { err_status = 400; return false; }
        }
        try {
            unsigned long long uv = std::stoull(v);
            if (uv > MAX_HTTP_BODY) { err_status = 413; return false; }
            cl = (size_t)uv;
        } catch (...) { err_status = 413; return false; }
    }
    if (!recv_at_least(s, buf, cl, deadline)) return false;
    req.body = buf.substr(0, cl);
    buf.erase(0, cl);
    return true;
}

static bool read_http_response(sock_t s, std::string& buf, bool head_request, HttpResponse& resp) {
    long long deadline = now_ms() + 90000;
    std::string head;
    if (!recv_until_delim(s, buf, "\r\n\r\n", 90000, head, MAX_HTTP_HEAD)) return false;
    size_t line_end = head.find("\r\n");
    std::string first = (line_end == std::string::npos) ? head : head.substr(0, line_end);
    size_t sp1 = first.find(' ');
    if (sp1 == std::string::npos) return false;
    size_t sp2 = first.find(' ', sp1 + 1);
    std::string status_s = first.substr(sp1 + 1, (sp2 == std::string::npos ? first.size() : sp2) - sp1 - 1);
    try { resp.status = std::stoi(status_s); } catch (...) { return false; }
    resp.reason = (sp2 == std::string::npos) ? "" : first.substr(sp2 + 1);
    parse_headers(head, line_end == std::string::npos ? head.size() : line_end + 2, resp.headers);
    if (head_request) return true;

    std::string te = to_lower(get_header(resp.headers, "transfer-encoding"));
    if (te.find("chunked") != std::string::npos) {
        std::string body;
        for (;;) {
            std::string size_line;
            long long rem = deadline - now_ms();
            if (rem <= 0 || !recv_until_delim(s, buf, "\r\n", rem, size_line, 4096)) return false;
            size_t semi = size_line.find(';');
            if (semi != std::string::npos) size_line = size_line.substr(0, semi);
            size_line = trim(size_line);
            if (size_line.empty()) return false;
            size_t chunk = 0;
            try { chunk = (size_t)std::stoull(size_line, nullptr, 16); } catch (...) { return false; }
            if (chunk == 0) {
                std::string trailer;
                while (true) {
                    long long trem = deadline - now_ms();
                    if (trem <= 0 || !recv_until_delim(s, buf, "\r\n", trem, trailer, 4096)) break;
                    if (trailer.empty()) break;
                }
                break;
            }
            if (chunk > MAX_HTTP_BODY || body.size() + chunk > MAX_HTTP_BODY) return false;
            if (!recv_at_least(s, buf, chunk + 2, deadline)) return false;
            body.append(buf, 0, chunk);
            buf.erase(0, chunk + 2);
        }
        resp.body = std::move(body);
        return true;
    }

    const Header* clh = find_header(resp.headers, "content-length");
    if (clh) {
        size_t cl = 0;
        try {
            unsigned long long uv = std::stoull(trim(clh->value));
            if (uv > MAX_HTTP_BODY) return false;
            cl = (size_t)uv;
        } catch (...) { return false; }
        if (!recv_at_least(s, buf, cl, deadline)) return false;
        if (buf.size() > cl) buf.resize(cl);
        resp.body = buf;
        buf.clear();
        return true;
    }
    // No Content-Length: read until EOF with timeout and cap.
    std::string body = buf;
    buf.clear();
    char tmp[65536];
    for (;;) {
        long long rem = deadline - now_ms();
        if (rem <= 0) return false;
        if (wait_socket(s, false, rem) <= 0) return false;
        long long n = socket_recv_some(s, tmp, sizeof(tmp));
        if (n <= 0) break;
        if (body.size() + (size_t)n > MAX_HTTP_BODY) return false;
        body.append(tmp, (size_t)n);
    }
    resp.body = std::move(body);
    return true;
}

static std::string reason_for(int code) {
    switch (code) {
        case 200: return "OK";
        case 204: return "No Content";
        case 301: return "Moved Permanently";
        case 302: return "Found";
        case 400: return "Bad Request";
        case 401: return "Unauthorized";
        case 403: return "Forbidden";
        case 404: return "Not Found";
        case 405: return "Method Not Allowed";
        case 413: return "Payload Too Large";
        case 421: return "Misdirected Request";
        case 500: return "Internal Server Error";
        case 502: return "Bad Gateway";
        default: return "OK";
    }
}

static void send_plain(sock_t s, int code, const std::string& reason, const std::string& text,
                       const std::string& extra_headers = "", bool include_body = true,
                       bool keep_alive = false) {
    std::string body = text;
    std::string out = "HTTP/1.1 " + std::to_string(code) + " " + reason + "\r\n";
    out += "Content-Type: text/plain; charset=utf-8\r\n";
    out += "Content-Length: " + std::to_string(body.size()) + "\r\n";
    out += extra_headers;
    out += keep_alive ? "Connection: keep-alive\r\n\r\n" : "Connection: close\r\n\r\n";
    if (include_body && code != 101) out += body;
    socket_write_all(s, out);
}

static bool client_wants_keepalive(const HttpRequest& req) {
    std::string conn = to_lower(get_header(req.headers, "connection"));
    if (req.version == "HTTP/1.1") return conn.find("close") == std::string::npos;
    return conn.find("keep-alive") != std::string::npos;
}

static void audit_http_req(const std::string& remote, const std::string& method,
                           const std::string& target, int status, const std::string& reason = "") {
    Json f = Json::obj();
    f.set("remote", Json::str(remote));
    f.set("method", Json::str(method));
    f.set("path", Json::str(strip_query(target)));
    f.set("status", Json::num((long long)status));
    if (!reason.empty()) f.set("reason", Json::str(reason));
    audit_event("http", f);
}

struct SecurityReject {
    int status = 0;
    std::string message;
    std::string reason;
    std::string extra_headers;
};

static int count_header(const std::vector<Header>& hs, const std::string& lower_name) {
    int n = 0;
    for (const auto& h : hs) if (to_lower(h.name) == lower_name) ++n;
    return n;
}

static bool security_check(const HttpRequest& req, SecurityReject& rej) {
    // Unconditionally reject any request carrying an Origin header (HTTP or WS).
    if (count_header(req.headers, "origin") > 0) {
        rej.status = 403;
        rej.message = "cross-origin request forbidden: Origin header is not allowed";
        rej.reason = "origin_header";
        return false;
    }
    bool host_ok = is_loopback_listen()
        ? is_loopback_host(get_header(req.headers, "host"))
        : is_valid_host_header(get_header(req.headers, "host"));
    if (count_header(req.headers, "host") != 1 || !host_ok) {
        rej.status = 421;
        rej.message = is_loopback_listen()
            ? "misdirected request: Host must be a loopback address"
            : "misdirected request: invalid Host header";
        rej.reason = "invalid_host";
        return false;
    }
    if (!AUTH_TOKEN.empty()) {
        if (count_header(req.headers, "authorization") != 1 || !bearer_ok(get_header(req.headers, "authorization"))) {
            rej.status = 401;
            rej.message = "unauthorized: auth is ON; pass header \"Authorization: Bearer <token>\" (configured via --token or CDP_DAEMON_TOKEN)";
            rej.reason = "unauthorized";
            rej.extra_headers = "WWW-Authenticate: Bearer\r\nX-CDP-Daemon-Auth: on\r\n";
            return false;
        }
    }
    return true;
}

// ---------------------------------------------------------------------------
// global configuration
// ---------------------------------------------------------------------------
static std::string PORT_FILE;
static int LISTEN_PORT = 9413;
static int BROWSER_PORT = 0;
static std::string BROWSER_WS_PATH;
static long long CONNECT_TIMEOUT_MS = -1;  // -1 = infinite
static const char* DEFAULT_CPP_PORT = "9413";

// The browser endpoint is re-read from DevToolsActivePort on every reconnect,
// so HTTP handler threads and the reconnect thread share it under a mutex.
static std::mutex g_endpoint_mu;
static int endpoint_port() {
    std::lock_guard<std::mutex> lk(g_endpoint_mu);
    return BROWSER_PORT;
}
static std::string endpoint_path() {
    std::lock_guard<std::mutex> lk(g_endpoint_mu);
    return BROWSER_WS_PATH;
}
static void set_browser_endpoint(int port, const std::string& ws_path) {
    std::lock_guard<std::mutex> lk(g_endpoint_mu);
    BROWSER_PORT = port;
    BROWSER_WS_PATH = ws_path;
}

// DevToolsActivePort: line 1 = debugging port, line 2 = browser ws path.
static bool read_devtools_active_port(const std::string& file, int& port,
                                      std::string& ws_path, std::string& err) {
    try {
        std::ifstream f(file);
        if (!f) throw std::runtime_error("cannot open file");
        std::vector<std::string> lines;
        std::string line;
        while (std::getline(f, line)) {
            std::string t = trim(line);
            if (!t.empty()) lines.push_back(t);
        }
        if (lines.size() < 2) throw std::runtime_error("missing lines");
        int p = std::stoi(lines[0]);
        if (p < 1 || p > 65535) throw std::runtime_error("invalid port");
        if (lines[1].empty() || lines[1][0] != '/') throw std::runtime_error("invalid websocket path");
        port = p;
        ws_path = lines[1];
        return true;
    } catch (const std::exception& e) {
        err = e.what();
        return false;
    }
}

// ---------------------------------------------------------------------------
// downstream WS connection + Client
// ---------------------------------------------------------------------------
static const size_t MAX_SEND_QUEUE = 64u * 1024u * 1024u;

// Per-connection downstream writer: every send only enqueues, a dedicated
// writer thread drains the queue, so one client that stops reading can never
// block the upstream reader thread or any other client. A client that exceeds
// MAX_SEND_QUEUE (64 MB) is dropped.
class WsConn {
public:
    explicit WsConn(sock_t s) : sock_(s) {
        writer_ = std::thread([this] { writer_loop(); });
    }
    ~WsConn() {
        shutdown_and_join();
        if (sock_ != INVALID_SOCK) {
            SOCK_CLOSE(sock_);
            sock_ = INVALID_SOCK;
        }
    }
    WsConn(const WsConn&) = delete;
    WsConn& operator=(const WsConn&) = delete;

    sock_t fd() const { return sock_; }

    void send_frame(int opcode, const std::string& payload) {
        if (!accepting_.load()) return;
        std::string frame = ws_encode_frame(opcode, payload, false);
        std::lock_guard<std::mutex> lk(qmu_);
        if (!accepting_.load() || stop_) return;
        if (queued_ + frame.size() > MAX_SEND_QUEUE) {
            // Slow/stalled client: drop it instead of buffering without bound.
            accepting_.store(false);
            closed_.store(true);
            stop_ = true;
            q_.clear();
            queued_ = 0;
            cv_.notify_all();
            drained_cv_.notify_all();
            if (sock_ != INVALID_SOCK) {
#ifdef _WIN32
                ::shutdown(sock_, SD_BOTH);
#else
                ::shutdown(sock_, SHUT_RDWR);
#endif
            }
            return;
        }
        queued_ += frame.size();
        q_.push_back(Item{std::move(frame), false});
        cv_.notify_one();
    }
    void send_text(const std::string& text) { send_frame(0x1, text); }
    void send_pong(const std::string& payload) { send_frame(0xA, payload); }
    void send_close(int code, const std::string& reason) {
        std::string payload;
        payload.push_back((char)((code >> 8) & 0xFF));
        payload.push_back((char)(code & 0xFF));
        payload.append(reason.substr(0, 120));
        std::string frame = ws_encode_frame(0x8, payload, false);
        std::lock_guard<std::mutex> lk(qmu_);
        if (!accepting_.load() || stop_) return;
        accepting_.store(false);
        queued_ += frame.size();
        q_.push_back(Item{std::move(frame), true});
        cv_.notify_one();
    }
    void shutdown_now() {
        std::lock_guard<std::mutex> lk(qmu_);
        accepting_.store(false);
        closed_.store(true);
        stop_ = true;
        q_.clear();
        queued_ = 0;
        cv_.notify_all();
        drained_cv_.notify_all();
        if (sock_ != INVALID_SOCK) {
#ifdef _WIN32
            ::shutdown(sock_, SD_BOTH);
#else
            ::shutdown(sock_, SHUT_RDWR);
#endif
        }
    }
    void shutdown_and_join() {
        {
            std::lock_guard<std::mutex> lk(qmu_);
            accepting_.store(false);
            closed_.store(true);
            stop_ = true;
            q_.clear();
            queued_ = 0;
            cv_.notify_all();
            drained_cv_.notify_all();
            if (sock_ != INVALID_SOCK) {
#ifdef _WIN32
                ::shutdown(sock_, SD_BOTH);
#else
                ::shutdown(sock_, SHUT_RDWR);
#endif
            }
        }
        if (writer_.joinable() && writer_.get_id() != std::this_thread::get_id()) writer_.join();
    }
    // Wait until everything enqueued so far has been written (or timeout).
    void drain(int timeout_ms) {
        std::unique_lock<std::mutex> lk(qmu_);
        drained_cv_.wait_for(lk, std::chrono::milliseconds(timeout_ms),
                             [&] { return (q_.empty() && !writer_busy_) || writer_done_; });
    }
    bool is_closed() const { return closed_.load(); }

private:
    struct Item {
        std::string data;
        bool terminal = false;
    };

    sock_t sock_;
    std::thread writer_;
    std::mutex qmu_;
    std::condition_variable cv_;
    std::condition_variable drained_cv_;
    std::deque<Item> q_;
    size_t queued_ = 0;
    bool stop_ = false;
    bool writer_busy_ = false;
    bool writer_done_ = false;
    std::atomic<bool> accepting_{true};
    std::atomic<bool> closed_{false};

    void writer_loop() {
        for (;;) {
            Item it;
            {
                std::unique_lock<std::mutex> lk(qmu_);
                cv_.wait(lk, [&] { return !q_.empty() || stop_; });
                if (!q_.empty()) {
                    it = std::move(q_.front());
                    q_.pop_front();
                    queued_ -= it.data.size();
                    writer_busy_ = true;
                } else {
                    writer_done_ = true;
                    drained_cv_.notify_all();
                    return;
                }
            }
            bool ok = socket_write_all(sock_, it.data);
            bool term = it.terminal;
            {
                std::lock_guard<std::mutex> lk(qmu_);
                writer_busy_ = false;
                if (!ok) {
                    closed_.store(true);
                    accepting_.store(false);
                    stop_ = true;
                    q_.clear();
                    queued_ = 0;
                } else if (term) {
                    closed_.store(true);
                    accepting_.store(false);
                    stop_ = true;
                }
                drained_cv_.notify_all();
            }
            if (!ok || term) {
                if (sock_ != INVALID_SOCK) {
#ifdef _WIN32
                    ::shutdown(sock_, SD_BOTH);
#else
                    ::shutdown(sock_, SHUT_RDWR);
#endif
                }
                std::lock_guard<std::mutex> lk(qmu_);
                writer_done_ = true;
                drained_cv_.notify_all();
                return;
            }
        }
    }
};

struct Client {
    WsConn wsconn;
    std::string kind;  // "browser" | "page"
    std::string main_session;
    std::string remote;
    std::set<std::string> owned;
    std::set<std::string> contexts;  // BrowserContexts created by this client
    std::atomic<bool> closed{false};
    std::mutex send_mu;
    bool ready = false;
    std::vector<std::string> outbox;

    Client(sock_t s, std::string k, std::string ms, std::string rem)
        : wsconn(s), kind(std::move(k)), main_session(std::move(ms)), remote(std::move(rem)) {}

    void send_json(const Json& j) {
        if (closed.load()) return;
        std::string text = j.dump();
        std::lock_guard<std::mutex> lk(send_mu);
        if (closed.load()) return;
        if (!ready) {
            outbox.push_back(std::move(text));
            return;
        }
        wsconn.send_text(text);
    }

    void mark_ready() {
        std::lock_guard<std::mutex> lk(send_mu);
        if (closed.load() || ready) return;
        ready = true;
        for (const auto& text : outbox) {
            if (closed.load()) break;
            wsconn.send_text(text);
        }
        outbox.clear();
    }
};

struct PtrLess {
    bool operator()(const std::shared_ptr<Client>& a, const std::shared_ptr<Client>& b) const {
        return a.get() < b.get();
    }
};

// ---------------------------------------------------------------------------
// upstream WS client (daemon -> browser)
// ---------------------------------------------------------------------------
class WsUpstream {
public:
    WsUpstream() = default;
    WsUpstream(int port, const std::string& path, long long timeout_ms) {
        connect_to(port, path, timeout_ms);
    }
    ~WsUpstream() { close(); }

    // (Re)connect to ws://127.0.0.1:port/path. Any previous socket is closed
    // first. Throws on failure (socket left closed; call again to retry).
    void connect_to(int port, const std::string& path, long long timeout_ms) {
        std::lock_guard<std::mutex> lk(wmu_);
        if (s_ != INVALID_SOCK) {
            SOCK_CLOSE(s_);
            s_ = INVALID_SOCK;
        }
        buf_.clear();
        closed_.store(false);
        s_ = connect_tcp("127.0.0.1", port, timeout_ms);
        try {
            handshake(port, path, timeout_ms);
        } catch (...) {
            SOCK_CLOSE(s_);
            s_ = INVALID_SOCK;
            closed_.store(true);
            throw;
        }
    }

    void send_text(const std::string& text) { send_frame(0x1, text); }

    void send_pong(const std::string& payload) {
        try { send_frame(0xA, payload); } catch (...) {}
    }

    bool recv_message(std::string& out) {
        std::string parts;
        for (;;) {
            WsFrame fr;
            while (ws_try_pop(buf_, fr)) {
                if (fr.opcode == 0x8) throw std::runtime_error("upstream close frame");
                if (fr.opcode == 0x9) {
                    send_pong(fr.payload);
                    continue;
                }
                if (fr.opcode == 0xA) continue;
                if (fr.opcode == 0x0 || fr.opcode == 0x1 || fr.opcode == 0x2) {
                    if (parts.size() + fr.payload.size() > MAX_WS_MESSAGE) throw WsTooLargeException();
                    parts += fr.payload;
                    if (fr.fin) {
                        out = std::move(parts);
                        return true;
                    }
                } else {
                    throw std::runtime_error("unsupported ws opcode");
                }
            }
            char tmp[65536];
            long long n = socket_recv_some(s_, tmp, sizeof(tmp));
            if (n <= 0) throw std::runtime_error("upstream connection closed");
            buf_.append(tmp, (size_t)n);
        }
    }

    void close() {
        std::lock_guard<std::mutex> lk(wmu_);
        closed_.store(true);
        if (s_ != INVALID_SOCK) {
            // shutdown() first so a reader thread blocked in recv() wakes up.
#ifdef _WIN32
            ::shutdown(s_, SD_BOTH);
#else
            ::shutdown(s_, SHUT_RDWR);
#endif
            SOCK_CLOSE(s_);
            s_ = INVALID_SOCK;
        }
    }

private:
    sock_t s_ = INVALID_SOCK;
    std::string buf_;
    std::mutex wmu_;
    std::atomic<bool> closed_{false};

    void send_frame(int opcode, const std::string& payload) {
        std::string frame = ws_encode_frame(opcode, payload, true);
        std::lock_guard<std::mutex> lk(wmu_);
        if (closed_.load()) throw std::runtime_error("upstream closed");
        if (!socket_write_all(s_, frame)) {
            closed_.store(true);
            throw std::runtime_error("upstream send failed");
        }
    }

    void handshake(int port, const std::string& path, long long timeout_ms) {
        std::string key = base64_encode(random_bytes(16));
        std::string req = "GET " + path + " HTTP/1.1\r\n";
        req += "Host: 127.0.0.1:" + std::to_string(port) + "\r\n";
        req += "Upgrade: websocket\r\n";
        req += "Connection: Upgrade\r\n";
        req += "Sec-WebSocket-Key: " + key + "\r\n";
        req += "Sec-WebSocket-Version: 13\r\n\r\n";
        if (!socket_write_all(s_, req)) throw std::runtime_error("handshake send failed");
        std::string head;
        if (!recv_until_delim(s_, buf_, "\r\n\r\n", timeout_ms, head)) {
            throw std::runtime_error("handshake timeout/closed");
        }
        size_t eol = head.find("\r\n");
        std::string first = (eol == std::string::npos) ? head : head.substr(0, eol);
        if (first.find(" 101 ") == std::string::npos) {
            throw std::runtime_error("handshake failed: " + first.substr(0, 200));
        }
        // Verify Sec-WebSocket-Accept (mandatory, case-sensitive Base64).
        std::vector<Header> hs;
        parse_headers(head, eol == std::string::npos ? head.size() : eol + 2, hs);
        std::string acc = trim(get_header(hs, "sec-websocket-accept"));
        std::string expect = base64_encode(sha1_raw(key + WS_GUID));
        if (acc.empty() || acc != expect) {
            throw std::runtime_error("handshake bad accept");
        }
    }
};

// ---------------------------------------------------------------------------
// Upstream multiplexer
// ---------------------------------------------------------------------------
struct Pending {
    enum Kind { CLIENT, FIRE, INVOKE } kind = FIRE;
    std::shared_ptr<Client> conn;
    Json orig_id;
    std::string wrapped_main;
    std::string method;

    std::mutex mu;
    std::condition_variable cv;
    bool done = false;
    Json result;
    Json error;
    bool has_error = false;
};

class Upstream {
public:
    Upstream(int port, const std::string& path, long long timeout_ms)
        : ws_(port, path, timeout_ms) {
        reader_ = std::thread([this] { reader_loop(); });
    }

    void add_client(const std::shared_ptr<Client>& conn, const std::string& main_session = "") {
        std::lock_guard<std::mutex> lk(mu_);
        clients_.insert(conn);
        if (conn->kind == "browser") browser_clients_.insert(conn);
        if (!main_session.empty()) {
            // A page-level endpoint owns exactly the session created for it.
            reset_session_owner_locked(main_session, conn);
            pending_attach_events_.erase(main_session);
        }
    }

    Json invoke(const std::string& method, Json params, long long timeout_ms) {
        auto p = std::make_shared<Pending>();
        p->kind = Pending::INVOKE;
        long long iid;
        {
            std::lock_guard<std::mutex> lk(mu_);
            if (closed_.load()) throw std::runtime_error("upstream closed");
            iid = ++next_id_;
            pending_[iid] = p;
        }
        Json msg = Json::obj();
        msg.set("id", Json::num(iid));
        msg.set("method", Json::str(method));
        msg.set("params", std::move(params));
        write_ws(msg.dump());
        std::unique_lock<std::mutex> lk(p->mu);
        bool ok;
        if (timeout_ms > 0) {
            ok = p->cv.wait_for(lk, std::chrono::milliseconds(timeout_ms), [&] { return p->done; });
        } else {
            p->cv.wait(lk, [&] { return p->done; });
            ok = true;
        }
        if (!ok) {
            lk.unlock();
            std::lock_guard<std::mutex> g(mu_);
            pending_.erase(iid);
            throw std::runtime_error(method + " timeout");
        }
        if (p->has_error) throw std::runtime_error(method + " -> " + p->error.dump());
        return p->result.type == Json::OBJ ? p->result : Json::obj();
    }

    void send_fire(const std::string& method, Json params) {
        long long iid;
        {
            std::lock_guard<std::mutex> lk(mu_);
            if (closed_.load()) return;
            iid = ++next_id_;
            auto p = std::make_shared<Pending>();
            p->kind = Pending::FIRE;
            pending_[iid] = p;
        }
        Json msg = Json::obj();
        msg.set("id", Json::num(iid));
        msg.set("method", Json::str(method));
        msg.set("params", std::move(params));
        write_ws(msg.dump());
    }

    void handle_client_text(const std::shared_ptr<Client>& conn, const std::string& raw) {
        if (conn->closed.load() || closed_.load()) return;
        Json msg;
        if (!Json::parse(raw, msg) || !msg.is_obj()) return;
        const Json* idv = msg.get("id");
        bool has_id = (idv && idv->type != Json::NUL);
        const Json* mv = msg.get("method");
        std::string method = (mv && mv->type == Json::STR) ? mv->s : "";
        const Json* orig_sv = msg.get("sessionId");
        bool has_orig_sid = (orig_sv && orig_sv->type != Json::NUL);
        {
            Json f = Json::obj();
            f.set("remote", Json::str(conn->remote));
            f.set("kind", Json::str(conn->kind));
            f.set("method", Json::str(method));
            audit_event("cdp_request", f);
        }
        auto local_reply = [&](const std::string& reason) {
            Json bf = Json::obj();
            bf.set("remote", Json::str(conn->remote));
            bf.set("kind", Json::str(conn->kind));
            bf.set("method", Json::str(method));
            bf.set("reason", Json::str(reason));
            audit_event("cdp_blocked", bf);
            if (!has_id) return;
            Json resp = Json::obj();
            resp.set("id", *idv);
            resp.set("result", Json::obj());
            if (has_orig_sid) resp.set("sessionId", *orig_sv);
            conn->send_json(resp);
        };
        // Safety: scripts often call Browser.close on exit; swallow it locally (even without id).
        if (method == "Browser.close") {
            local_reply("browser_close");
            return;
        }
        // --no-focus: block focus-stealing commands locally (even without id).
        if (NO_FOCUS && (method == "Target.activateTarget" || method == "Page.bringToFront")) {
            local_reply("no_focus");
            return;
        }
        Json out = msg;
        // --no-focus: force background:true when creating tabs.
        if (NO_FOCUS && method == "Target.createTarget") {
            Json params = Json::obj();
            const Json* pv = out.get("params");
            if (pv && pv->is_obj()) params = *pv;
            params.set("background", Json::boolean(true));
            out.set("params", params);
            Json rf = Json::obj();
            rf.set("remote", Json::str(conn->remote));
            rf.set("kind", Json::str(conn->kind));
            rf.set("method", Json::str(method));
            rf.set("param", Json::str("background"));
            audit_event("cdp_rewrite", rf);
        }
        // A client may only issue commands against sessions it owns.
        if (has_orig_sid && orig_sv && orig_sv->type == Json::STR && !orig_sv->s.empty()) {
            bool owned = false;
            {
                std::lock_guard<std::mutex> lk(mu_);
                owned = conn->owned.count(orig_sv->s) > 0;
            }
            if (!owned) {
                Json ef = Json::obj();
                ef.set("remote", Json::str(conn->remote));
                ef.set("kind", Json::str(conn->kind));
                ef.set("method", Json::str(method));
                ef.set("reason", Json::str("session_not_owned"));
                audit_event("cdp_blocked", ef);
                if (has_id) {
                    Json resp = Json::obj();
                    resp.set("id", *idv);
                    Json err = Json::obj();
                    err.set("code", Json::num(-32000));
                    err.set("message", Json::str("No session with given id"));
                    resp.set("error", err);
                    resp.set("sessionId", *orig_sv);
                    conn->send_json(resp);
                }
                return;
            }
        }
        // Shared upstream auto-attach: multiple browser clients can subscribe at
        // once; the browser is only told to turn it off when the last one leaves.
        if (conn->kind == "browser" && !has_orig_sid && method == "Target.setAutoAttach") {
            const Json* pv = out.get("params");
            const Json* av = (pv && pv->is_obj()) ? pv->get("autoAttach") : nullptr;
            if (av && av->type == Json::BOOL) {
                bool fake_ok = false;
                {
                    std::lock_guard<std::mutex> lk(mu_);
                    if (av->b) {
                        auto_attach_clients_.insert(conn);
                        upstream_auto_attach_ = true;
                    } else {
                        auto_attach_clients_.erase(conn);
                        if (upstream_auto_attach_ && !auto_attach_clients_.empty()) {
                            fake_ok = true;  // other clients still subscribe; keep upstream enabled
                        } else {
                            upstream_auto_attach_ = false;
                        }
                    }
                }
                if (fake_ok) {
                    if (has_id) {
                        Json resp = Json::obj();
                        resp.set("id", *idv);
                        resp.set("result", Json::obj());
                        conn->send_json(resp);
                    }
                    return;
                }
            }
        }
        if (method == "Target.disposeBrowserContext") {
            const Json* pv = out.get("params");
            if (pv && pv->is_obj()) {
                const Json* cv = pv->get("browserContextId");
                if (cv && cv->type == Json::STR) {
                    std::lock_guard<std::mutex> lk(mu_);
                    conn->contexts.erase(cv->s);
                }
            }
        }
        if (!has_id) {
            if (conn->kind == "page" && !has_orig_sid) {
                out.set("sessionId", Json::str(conn->main_session));
            }
            write_ws(out.dump());
            return;
        }
        long long iid;
        std::string wrapped;
        {
            std::lock_guard<std::mutex> lk(mu_);
            iid = ++next_id_;
            if (conn->kind == "page") {
                const Json* sv = out.get("sessionId");
                if (!sv || sv->type == Json::NUL) {
                    wrapped = conn->main_session;
                    out.set("sessionId", Json::str(wrapped));
                }
            }
            out.set("id", Json::num(iid));
            auto p = std::make_shared<Pending>();
            p->kind = Pending::CLIENT;
            p->conn = conn;
            p->orig_id = *idv;
            p->wrapped_main = wrapped;
            p->method = method;
            pending_[iid] = p;
        }
        write_ws(out.dump());
    }

    void cleanup_client(const std::shared_ptr<Client>& conn) {
        if (conn->closed.exchange(true)) return;
        std::vector<std::string> owned;
        std::vector<std::string> contexts;
        bool disable_upstream_auto = false;
        {
            std::lock_guard<std::mutex> lk(mu_);
            clients_.erase(conn);
            browser_clients_.erase(conn);
            if (auto_attach_clients_.erase(conn) && auto_attach_clients_.empty() && upstream_auto_attach_) {
                upstream_auto_attach_ = false;
                disable_upstream_auto = true;
            }
            for (auto it = pending_.begin(); it != pending_.end();) {
                if (it->second->kind == Pending::CLIENT && it->second->conn == conn) {
                    if (it->second->method == "Target.createBrowserContext" ||
                        it->second->method == "Target.attachToTarget") {
                        // Response may still be in flight; keep the entry so we can clean up orphan context/session.
                        it->second->conn.reset();
                        ++it;
                    } else {
                        it = pending_.erase(it);
                    }
                } else {
                    ++it;
                }
            }
            for (auto it = session_owners_.begin(); it != session_owners_.end();) {
                if (it->second.erase(conn)) conn->owned.erase(it->first);
                if (it->second.empty()) {
                    owned.push_back(it->first);
                    it = session_owners_.erase(it);
                } else {
                    ++it;
                }
            }
            conn->owned.clear();
            for (const auto& cid : conn->contexts) contexts.push_back(cid);
            conn->contexts.clear();
        }
        conn->wsconn.shutdown_now();
        if (!closed_.load()) {
            for (const auto& sid : owned) {
                Json params = Json::obj();
                params.set("sessionId", Json::str(sid));
                send_fire("Target.detachFromTarget", std::move(params));
            }
            for (const auto& cid : contexts) {
                Json params = Json::obj();
                params.set("browserContextId", Json::str(cid));
                send_fire("Target.disposeBrowserContext", std::move(params));
            }
            if (disable_upstream_auto) {
                Json params = Json::obj();
                params.set("autoAttach", Json::boolean(false));
                params.set("flatten", Json::boolean(true));
                send_fire("Target.setAutoAttach", std::move(params));
            }
        }
        Json f = Json::obj();
        f.set("remote", Json::str(conn->remote));
        f.set("kind", Json::str(conn->kind));
        f.set("sessions_detached", Json::num((long long)owned.size()));
        f.set("contexts_disposed", Json::num((long long)contexts.size()));
        audit_event("ws_close", f);
    }

    bool is_closed() const { return closed_.load(); }

    // Upstream WS dropped: close every downstream client (1011), wake pending
    // callers, then reconnect (re-reading DevToolsActivePort). Only the first
    // caller wins; concurrent callers just return.
    void dead(const std::string& why) {
        if (closed_.exchange(true)) return;
        log_line("[daemon] upstream closed: %s; reconnecting", why.c_str());
        std::vector<std::shared_ptr<Client>> clients;
        std::vector<std::shared_ptr<Pending>> waiters;
        {
            std::lock_guard<std::mutex> lk(mu_);
            for (auto& c : clients_) clients.push_back(c);
            for (auto& kv : pending_) {
                if (kv.second && kv.second->kind == Pending::INVOKE) waiters.push_back(kv.second);
            }
            clients_.clear();
            browser_clients_.clear();
            auto_attach_clients_.clear();
            pending_.clear();
            session_owners_.clear();
            pending_attach_events_.clear();
            upstream_auto_attach_ = false;
        }
        for (auto& p : waiters) {
            {
                std::lock_guard<std::mutex> lk(p->mu);
                if (p->done) continue;
                p->has_error = true;
                p->error = Json::obj();
                p->error.set("code", Json::num(-32000));
                p->error.set("message", Json::str("upstream closed"));
                p->done = true;
            }
            p->cv.notify_all();
        }
        for (auto& c : clients) c->closed.store(true);
        for (auto& c : clients) {
            try { c->wsconn.send_close(1011, "upstream closed"); } catch (...) {}
        }
        for (auto& c : clients) {
            try { c->wsconn.drain(300); } catch (...) {}
            Json f = Json::obj();
            f.set("remote", Json::str(c->remote));
            f.set("kind", Json::str(c->kind));
            f.set("sessions_detached", Json::num(0));
            f.set("contexts_disposed", Json::num(0));
            f.set("reason", Json::str("upstream_closed"));
            audit_event("ws_close", f);
        }
        try { ws_.close(); } catch (...) {}

        // Make sure the old reader thread is gone before the socket is reused.
        if (reader_.joinable()) {
            if (reader_.get_id() == std::this_thread::get_id()) {
                reader_.detach();
            } else {
                reader_.join();
            }
        }
        reconnect_loop();
    }

    // Reconnect with exponential backoff (200ms -> 5s). Each attempt re-reads
    // DevToolsActivePort so a restarted browser (new port / new ws path) is
    // picked up; if the file is unreadable the last known endpoint is retried.
    void reconnect_loop() {
        long long delay_ms = 200;
        for (;;) {
            int port = 0;
            std::string path;
            std::string ferr;
            if (!read_devtools_active_port(PORT_FILE, port, path, ferr)) {
                port = endpoint_port();
                path = endpoint_path();
                log_line("[daemon] reconnect: cannot read DevToolsActivePort (%s); retry ws://127.0.0.1:%d%s",
                         ferr.c_str(), port, path.c_str());
            }
            try {
                ws_.connect_to(port, path, CONNECT_TIMEOUT_MS);
                set_browser_endpoint(port, path);
                log_line("[daemon] reconnected ws://127.0.0.1:%d%s", port, path.c_str());
                Json rf = Json::obj();
                rf.set("port", Json::num(port));
                rf.set("path", Json::str(path));
                audit_event("reconnect", rf);
                reader_ = std::thread([this] { reader_loop(); });
                closed_.store(false);
                return;
            } catch (const std::exception& e) {
                log_line("[daemon] reconnect failed: %s; retry in %lld ms", e.what(), delay_ms);
                std::this_thread::sleep_for(std::chrono::milliseconds(delay_ms));
                delay_ms = std::min<long long>(delay_ms * 2, 5000);
            }
        }
    }

private:
    WsUpstream ws_;
    std::thread reader_;
    std::mutex mu_;
    long long next_id_ = 0;
    std::unordered_map<long long, std::shared_ptr<Pending>> pending_;
    std::set<std::shared_ptr<Client>, PtrLess> clients_;
    std::set<std::shared_ptr<Client>, PtrLess> browser_clients_;
    std::set<std::shared_ptr<Client>, PtrLess> auto_attach_clients_;
    bool upstream_auto_attach_ = false;
    std::unordered_map<std::string, std::set<std::shared_ptr<Client>, PtrLess>> session_owners_;
    std::map<std::string, Json> pending_attach_events_;
    std::atomic<bool> closed_{false};

    void write_ws(const std::string& raw) {
        if (closed_.load()) return;
        try {
            ws_.send_text(raw);
        } catch (const std::exception& e) {
            dead(std::string("send failed: ") + e.what());
        }
    }

    void add_owner_locked(const std::string& sid, const std::shared_ptr<Client>& conn) {
        if (sid.empty() || !conn) return;
        session_owners_[sid].insert(conn);
        conn->owned.insert(sid);
    }

    void register_session_locked(const std::string& sid, const std::shared_ptr<Client>& conn) {
        add_owner_locked(sid, conn);
    }

    // Give a session to exactly one client (page-level endpoints).
    void reset_session_owner_locked(const std::string& sid, const std::shared_ptr<Client>& conn) {
        if (sid.empty() || !conn) return;
        auto it = session_owners_.find(sid);
        if (it != session_owners_.end()) {
            for (auto& o : it->second) {
                if (o && o != conn) o->owned.erase(sid);
            }
            it->second.clear();
        }
        session_owners_[sid].insert(conn);
        conn->owned.insert(sid);
    }

    void forget_session_locked(const std::string& sid) {
        auto it = session_owners_.find(sid);
        if (it == session_owners_.end()) return;
        for (auto& o : it->second) {
            if (o) o->owned.erase(sid);
        }
        session_owners_.erase(it);
    }

    void broadcast_browser(const Json& msg) {
        std::vector<std::shared_ptr<Client>> targets;
        {
            std::lock_guard<std::mutex> lk(mu_);
            for (auto& c : browser_clients_) targets.push_back(c);
        }
        for (auto& c : targets) c->send_json(msg);
    }

    void reader_loop() {
        try {
            for (;;) {
                std::string raw;
                ws_.recv_message(raw);
                on_upstream_text(raw);
            }
        } catch (const std::exception& e) {
            dead(std::string("reader error: ") + e.what());
        } catch (...) {
            dead("reader error: unknown");
        }
    }

    void on_upstream_text(const std::string& raw) {
        Json msg;
        if (!Json::parse(raw, msg) || !msg.is_obj()) {
            log_err_line("[daemon] warning: failed to parse upstream JSON (%zu bytes)", raw.size());
            return;
        }
        const Json* idv = msg.get("id");
        if (idv && idv->type != Json::NUL) {
            if (idv->type != Json::NUM) return;
            long long iid = idv->as_i64();
            std::shared_ptr<Pending> p;
            {
                std::lock_guard<std::mutex> lk(mu_);
                auto it = pending_.find(iid);
                if (it == pending_.end()) return;
                p = it->second;
                pending_.erase(it);
            }
            if (p->kind == Pending::INVOKE) {
                std::string inv_sid;
                {
                    std::lock_guard<std::mutex> lk(p->mu);
                    const Json* rv = msg.get("result");
                    p->result = (rv && rv->is_obj()) ? *rv : Json::obj();
                    const Json* ev = msg.get("error");
                    if (ev && ev->type != Json::NUL) {
                        p->has_error = true;
                        p->error = *ev;
                    } else if (p->result.is_obj()) {
                        const Json* rs = p->result.get("sessionId");
                        if (rs && rs->type == Json::STR) inv_sid = rs->s;
                    }
                    p->done = true;
                }
                if (!inv_sid.empty()) {
                    // Daemon-originated attach (page endpoint): drop any stashed
                    // top-level attachedToTarget for this session; the owner is
                    // registered by add_client() in handle_ws.
                    std::lock_guard<std::mutex> lk(mu_);
                    pending_attach_events_.erase(inv_sid);
                }
                p->cv.notify_all();
                return;
            }
            if (p->kind == Pending::FIRE) return;
            auto conn = p->conn;
            if (!conn || conn->closed.load()) {
                const Json* ev = msg.get("error");
                if (p->kind == Pending::CLIENT && (!ev || ev->type == Json::NUL)) {
                    const Json* res = msg.get("result");
                    if (res && res->is_obj()) {
                        if (p->method == "Target.createBrowserContext") {
                            const Json* cid = res->get("browserContextId");
                            if (cid && cid->type == Json::STR && !cid->s.empty()) {
                                Json params = Json::obj();
                                params.set("browserContextId", Json::str(cid->s));
                                send_fire("Target.disposeBrowserContext", std::move(params));
                            }
                        } else if (p->method == "Target.attachToTarget") {
                            const Json* rsid = res->get("sessionId");
                            if (rsid && rsid->type == Json::STR && !rsid->s.empty()) {
                                Json params = Json::obj();
                                params.set("sessionId", Json::str(rsid->s));
                                send_fire("Target.detachFromTarget", std::move(params));
                            }
                        }
                    }
                }
                return;
            }
            Json out = msg;
            out.set("id", p->orig_id);
            if (!p->wrapped_main.empty()) {
                const Json* sv = out.get("sessionId");
                if (sv && sv->type == Json::STR && sv->s == p->wrapped_main) out.erase("sessionId");
            }
            std::string orphan_sid;
            std::string orphan_cid;
            Json stashed_event;
            bool has_stashed = false;
            const Json* ev = msg.get("error");
            if (!ev || ev->type == Json::NUL) {
                const Json* res = out.get("result");
                if (res && res->is_obj()) {
                    const Json* rsid = res->get("sessionId");
                    if (rsid && rsid->type == Json::STR && !rsid->s.empty()) {
                        std::lock_guard<std::mutex> lk(mu_);
                        auto pe = pending_attach_events_.find(rsid->s);
                        if (pe != pending_attach_events_.end()) {
                            stashed_event = pe->second;
                            has_stashed = true;
                            pending_attach_events_.erase(pe);
                        }
                        if (!conn->closed.load()) register_session_locked(rsid->s, conn);
                        else orphan_sid = rsid->s;
                    }
                    if (p->method == "Target.createBrowserContext") {
                        const Json* rcid = res->get("browserContextId");
                        if (rcid && rcid->type == Json::STR && !rcid->s.empty()) {
                            std::lock_guard<std::mutex> lk(mu_);
                            if (!conn->closed.load()) conn->contexts.insert(rcid->s);
                            else orphan_cid = rcid->s;
                        }
                    }
                }
            }
            if (!orphan_sid.empty()) {
                {
                    std::lock_guard<std::mutex> lk(mu_);
                    pending_attach_events_.erase(orphan_sid);
                }
                Json params = Json::obj();
                params.set("sessionId", Json::str(orphan_sid));
                send_fire("Target.detachFromTarget", std::move(params));
            }
            if (!orphan_cid.empty()) {
                Json params = Json::obj();
                params.set("browserContextId", Json::str(orphan_cid));
                send_fire("Target.disposeBrowserContext", std::move(params));
            }
            if (has_stashed && !conn->closed.load() && conn->kind == "browser") conn->send_json(stashed_event);
            if (!conn->closed.load()) conn->send_json(out);
            return;
        }

        // Event (no id)
        const Json* mv = msg.get("method");
        std::string method = (mv && mv->type == Json::STR) ? mv->s : "";
        Json empty_params = Json::obj();
        const Json* params = msg.get("params");
        if (!params || !params->is_obj()) params = &empty_params;
        const Json* sv = msg.get("sessionId");
        if (sv && sv->type == Json::STR) {
            std::string sid = sv->s;
            std::vector<std::shared_ptr<Client>> owners;
            {
                std::lock_guard<std::mutex> lk(mu_);
                auto it = session_owners_.find(sid);
                if (it != session_owners_.end()) owners.assign(it->second.begin(), it->second.end());
                if (method == "Target.attachedToTarget") {
                    const Json* cv = params->get("sessionId");
                    if (cv && cv->type == Json::STR && !cv->s.empty()) {
                        for (auto& o : owners) add_owner_locked(cv->s, o);
                    }
                } else if (method == "Target.detachedFromTarget") {
                    const Json* cv = params->get("sessionId");
                    if (cv && cv->type == Json::STR) forget_session_locked(cv->s);
                }
            }
            if (!owners.empty()) {
                for (auto& owner : owners) {
                    if (owner->kind == "page" && sid == owner->main_session) {
                        Json out = msg;
                        out.erase("sessionId");
                        owner->send_json(out);
                    } else {
                        owner->send_json(msg);
                    }
                }
            } else {
                broadcast_browser(msg);
            }
            return;
        }

        // Browser top-level event (no sessionId)
        std::vector<std::shared_ptr<Client>> deliver;
        bool stashed = false;
        {
            std::lock_guard<std::mutex> lk(mu_);
            if (method == "Target.attachedToTarget") {
                const Json* cv = params->get("sessionId");
                if (cv && cv->type == Json::STR && !cv->s.empty()) {
                    const std::string& csid = cv->s;
                    auto it = session_owners_.find(csid);
                    if (it != session_owners_.end() && !it->second.empty()) {
                        deliver.assign(it->second.begin(), it->second.end());
                    } else if (!auto_attach_clients_.empty()) {
                        for (auto& c : auto_attach_clients_) {
                            add_owner_locked(csid, c);
                            deliver.push_back(c);
                        }
                    } else {
                        // Arrived before the attachToTarget response that identifies
                        // the owner: hold it until the response tells us who owns it.
                        if (pending_attach_events_.size() >= 128) {
                            pending_attach_events_.erase(pending_attach_events_.begin());
                        }
                        pending_attach_events_[csid] = msg;
                        stashed = true;
                    }
                }
            } else if (method == "Target.detachedFromTarget") {
                const Json* cv = params->get("sessionId");
                if (cv && cv->type == Json::STR) forget_session_locked(cv->s);
            }
            if (deliver.empty() && !stashed) {
                for (auto& c : browser_clients_) deliver.push_back(c);
            }
        }
        for (auto& c : deliver) c->send_json(msg);
    }
};

// ---------------------------------------------------------------------------
// HTTP proxy + WS endpoint handlers
// ---------------------------------------------------------------------------
static std::string query_param(const std::string& target, const std::string& key) {
    size_t q = target.find('?');
    if (q == std::string::npos) return "";
    size_t i = q + 1;
    while (i <= target.size()) {
        size_t amp = target.find('&', i);
        if (amp == std::string::npos) amp = target.size();
        std::string part = target.substr(i, amp - i);
        size_t eq = part.find('=');
        std::string k = (eq == std::string::npos) ? part : part.substr(0, eq);
        if (k == key) {
            std::string v = (eq == std::string::npos) ? "" : part.substr(eq + 1);
            for (char& c : v) if (c == '+') c = ' ';
            return url_decode(v);
        }
        if (amp >= target.size()) break;
        i = amp + 1;
    }
    return "";
}

// Raw query string of a request target (between '?' and an optional '#').
static std::string raw_query_string(const std::string& target) {
    size_t q = target.find('?');
    if (q == std::string::npos) return "";
    size_t hash = target.find('#', q + 1);
    return hash == std::string::npos ? target.substr(q + 1) : target.substr(q + 1, hash - q - 1);
}

// Split the query on '&' into non-empty components (Chromium's SplitStringPiece
// with KEEP_WHITESPACE | SPLIT_WANT_NONEMPTY).
static std::vector<std::string> query_components(const std::string& target) {
    std::vector<std::string> parts;
    std::string q = raw_query_string(target);
    size_t i = 0;
    while (i < q.size()) {
        size_t amp = q.find('&', i);
        if (amp == std::string::npos) amp = q.size();
        if (amp > i) parts.push_back(q.substr(i, amp - i));
        i = amp + 1;
    }
    return parts;
}

static bool query_has_for_tab(const std::string& target) {
    for (const auto& c : query_components(target)) {
        if (c == "for_tab") return true;
    }
    return false;
}

// /json/new query parsing: Chromium treats the raw query component (minus a
// standalone for_tab flag) as the target URL, without percent-decoding or
// url= legacy translation. Both Chrome 159 and Edge 159 open about:blank for
// /json/new?url=https%3A%2F%2F... because the browser rejects that raw URL.
static void parse_json_new_query(const std::string& target, std::string& out_url, bool& out_for_tab) {
    out_url.clear();
    out_for_tab = false;
    for (const auto& c : query_components(target)) {
        if (c == "for_tab") { out_for_tab = true; continue; }
        if (out_url.empty()) out_url = c;
    }
    if (out_url.empty()) out_url = "about:blank";
}

struct FrontendTemplate {
    bool edge = false;
    std::string revision;  // e.g. "@61046c966d521af1a09faa023fb22cbcbb7fe70e"
};

static FrontendTemplate fetch_frontend_template(Upstream* upstream) {
    FrontendTemplate ft;
    if (!upstream) return ft;
    try {
        Json r = upstream->invoke("Browser.getVersion", Json::obj(), 5000);
        const Json* prod = r.get("product");
        const Json* rev = r.get("revision");
        if (prod && prod->type == Json::STR) {
            ft.edge = (prod->s.rfind("Edg/", 0) == 0);
        }
        if (rev && rev->type == Json::STR && !rev->s.empty()) {
            ft.revision = rev->s;
        }
    } catch (...) {}
    return ft;
}

static std::string target_frontend_url(const Json& ti, const std::string& id, const std::string& req_host,
                                       const FrontendTemplate& ft) {
    std::string page = "inspector.html";
    const Json* tp = ti.get("type");
    if (tp && tp->type == Json::STR && (tp->s == "service_worker" || tp->s == "shared_worker")) {
        page = "worker_app.html";
    }
    if (!ft.revision.empty()) {
        // Chromium's kRemoteUrlPattern uses the Chrome DevTools frontend host;
        // Edge's embedder replaces it with aka.ms/docs-landing-page.
        const std::string host = ft.edge
            ? "https://aka.ms/docs-landing-page/serve_rev/"
            : "https://chrome-devtools-frontend.appspot.com/serve_rev/";
        return host + ft.revision + "/" + page + "?ws=" + req_host + "/devtools/page/" + id;
    }
    return "devtools://devtools/bundled/" + page + "?ws=" + req_host + "/devtools/page/" + id;
}

static Json synth_target_entry(const Json& ti, const std::string& req_host, const FrontendTemplate& ft) {
    auto s = [&](const char* key) -> std::string {
        const Json* v = ti.get(key);
        return (v && v->type == Json::STR) ? v->s : "";
    };
    std::string id = s("targetId");
    if (id.empty()) id = s("id");
    Json e = Json::obj();
    e.set("description", Json::str(s("description")));
    e.set("devtoolsFrontendUrl", Json::str(target_frontend_url(ti, id, req_host, ft)));
    e.set("id", Json::str(id));
    e.set("title", Json::str(s("title")));
    e.set("type", Json::str(s("type")));
    e.set("url", Json::str(s("url")));
    e.set("webSocketDebuggerUrl", Json::str("ws://" + req_host + "/devtools/page/" + id));
    const Json* attached = ti.get("attached");
    if (attached && attached->type == Json::BOOL) e.set("attached", Json::boolean(attached->b));
    const Json* opener = ti.get("openerId");
    if (opener && opener->type == Json::STR && !opener->s.empty()) e.set("openerId", Json::str(opener->s));
    const Json* ctx = ti.get("browserContextId");
    if (ctx && ctx->type == Json::STR && !ctx->s.empty()) e.set("browserContextId", Json::str(ctx->s));
    const Json* cao = ti.get("canAccessOpener");
    if (cao && cao->type == Json::BOOL) e.set("canAccessOpener", Json::boolean(cao->b));
    const Json* fav = ti.get("faviconUrl");
    if (fav && fav->type == Json::STR && !fav->s.empty()) e.set("faviconUrl", Json::str(fav->s));
    const Json* pid = ti.get("parentId");
    if (pid && pid->type == Json::STR && !pid->s.empty()) e.set("parentId", Json::str(pid->s));
    return e;
}

static std::string synth_json_version(const std::string& req_host, Upstream* upstream) {
    Json v = Json::obj();
    v.set("webSocketDebuggerUrl", Json::str("ws://" + req_host + endpoint_path()));
    if (upstream) {
        try {
            Json r = upstream->invoke("Browser.getVersion", Json::obj(), 5000);
            static const char* const fields[][2] = {
                {"product", "Browser"}, {"protocolVersion", "Protocol-Version"},
                {"userAgent", "User-Agent"}, {"jsVersion", "V8-Version"},
            };
            for (const auto& f : fields) {
                const Json* val = r.get(f[0]);
                if (val && val->type == Json::STR && !val->s.empty()) v.set(f[1], Json::str(val->s));
            }
            // Chromium's HTTP /json/version reports WebKit-Version as
            // "537.36 (<revision>)"; Browser.getVersion returns revision alone
            // on Edge (e.g. "@61046c..."), so wrap it the same way.
            const Json* rev = r.get("revision");
            if (rev && rev->type == Json::STR && !rev->s.empty()) {
                std::string wv = rev->s;
                if (wv.find("537.36") == std::string::npos) wv = "537.36 (" + wv + ")";
                v.set("WebKit-Version", Json::str(wv));
            }
        } catch (...) {
            // Upstream metadata is best-effort; webSocketDebuggerUrl alone is enough for CDP clients.
        }
    }
#ifdef _WIN32
    v.set("File-Path-Style", Json::str("windows"));
#else
    v.set("File-Path-Style", Json::str("posix"));
#endif
    return v.dump();
}

static Json synth_json_list(const std::string& req_host, Upstream* upstream, bool for_tab) {
    Json arr = Json::arr();
    if (!upstream) return arr;
    try {
        Json r = upstream->invoke("Target.getTargets", Json::obj(), 5000);
        FrontendTemplate ft = fetch_frontend_template(upstream);
        const Json* infos = r.get("targetInfos");
        if (infos && infos->type == Json::ARR) {
            for (const Json& ti : infos->a) {
                const Json* tp = ti.get("type");
                if (tp && tp->type == Json::STR) {
                    if (tp->s == "browser") continue;
                    if (tp->s == "tab" && !for_tab) continue;
                }
                arr.a.push_back(synth_target_entry(ti, req_host, ft));
            }
        }
    } catch (...) {
        // Empty list is still valid JSON; the browser WS itself is the source of truth.
    }
    return arr;
}

static const std::string& embedded_protocol_json(bool edge) {
    static const std::string edge_cached = []() {
        std::string s;
        for (const char* part : kProtocolJsonParts) s += part;
        return s;
    }();
    static const std::string chrome_cached = []() {
        std::string s;
        for (const char* part : kProtocolJsonChromeParts) s += part;
        return s;
    }();
    return edge ? edge_cached : chrome_cached;
}

static std::string synth_json_protocol(Upstream* upstream) {
    FrontendTemplate ft = fetch_frontend_template(upstream);
    return embedded_protocol_json(ft.edge);
}

static bool synth_json_new(const std::string& req_host, const std::string& url, bool for_tab,
                           Upstream* upstream, int& out_status, std::string& out_body) {
    if (!upstream) { out_status = 502; out_body = "upstream unavailable"; return false; }
    try {
        std::string u = url.empty() ? "about:blank" : url;
        Json p = Json::obj();
        p.set("url", Json::str(u));
        if (NO_FOCUS) p.set("background", Json::boolean(true));
        if (for_tab) p.set("forTab", Json::boolean(true));
        Json r = upstream->invoke("Target.createTarget", std::move(p), 15000);
        const Json* tv = r.get("targetId");
        std::string id = (tv && tv->type == Json::STR) ? tv->s : "";
        if (id.empty()) throw std::runtime_error("createTarget returned no targetId");
        Json ti = Json::obj();
        ti.set("targetId", Json::str(id));
        ti.set("type", Json::str(for_tab ? "tab" : "page"));
        ti.set("title", Json::str(""));
        ti.set("url", Json::str(u));
        // Prefer the browser's own target descriptor (canonical URL/title/type,
        // e.g. Edge canonicalizes spaces back to %20 and gives tab targets url "").
        try {
            Json gp = Json::obj();
            gp.set("targetId", Json::str(id));
            Json gr = upstream->invoke("Target.getTargetInfo", std::move(gp), 5000);
            const Json* info = gr.get("targetInfo");
            if (info && info->type == Json::OBJ) ti = *info;
        } catch (...) {}
        FrontendTemplate ft = fetch_frontend_template(upstream);
        out_status = 200;
        out_body = synth_target_entry(ti, req_host, ft).dump();
        return true;
    } catch (const std::exception& e) {
        out_status = 500;
        out_body = std::string("Failed to create target: ") + e.what();
        return false;
    }
}

static bool synth_json_activate(const std::string& id, Upstream* upstream) {
    if (!upstream) return false;
    try {
        Json p = Json::obj();
        p.set("targetId", Json::str(id));
        upstream->invoke("Target.activateTarget", std::move(p), 5000);
        return true;
    } catch (...) {
        return false;
    }
}

static bool synth_json_close(const std::string& id, Upstream* upstream) {
    if (!upstream) return false;
    try {
        Json p = Json::obj();
        p.set("targetId", Json::str(id));
        Json r = upstream->invoke("Target.closeTarget", std::move(p), 10000);
        const Json* ok = r.get("success");
        return ok && ok->type == Json::BOOL && ok->b;
    } catch (...) {
        return false;
    }
}

static bool proxy_http(sock_t client, const HttpRequest& req, const std::string& remote, Upstream* upstream) {
    const int bport = endpoint_port();
    std::string req_path = strip_query(req.target);
    if (NO_FOCUS && req_path.rfind("/json/activate/", 0) == 0) {
        Json bf = Json::obj();
        bf.set("remote", Json::str(remote));
        bf.set("kind", Json::str("http"));
        bf.set("method", Json::str("Target.activateTarget"));
        bf.set("reason", Json::str("no_focus"));
        audit_event("cdp_blocked", bf);
        audit_http_req(remote, req.method, req.target, 200, "no_focus");
        bool ka = client_wants_keepalive(req);
        send_plain(client, 200, "OK", "Target activated", "", req.method != "HEAD", ka);
        return ka;
    }
    std::string head = req.method + " " + req.target + " HTTP/1.1\r\n";
    bool has_cl = false;
    for (const auto& h : req.headers) {
        std::string kl = to_lower(h.name);
        if (kl == "host" || kl == "connection" || kl == "proxy-connection" || kl == "keep-alive" ||
            kl == "authorization" || kl == "transfer-encoding" || kl == "te" || kl == "trailer" ||
            kl == "upgrade" || kl == "accept-encoding") {
            continue;
        }
        if (kl == "content-length") has_cl = true;
        head += h.name + ": " + h.value + "\r\n";
    }
    head += "Host: 127.0.0.1:" + std::to_string(bport) + "\r\n";
    if (!req.body.empty() && !has_cl) {
        head += "Content-Length: " + std::to_string(req.body.size()) + "\r\n";
    }
    head += "Connection: close\r\n\r\n";
    head += req.body;

    sock_t up = INVALID_SOCK;
    HttpResponse resp;
    bool ok = false;
    std::string err;
    try {
        up = connect_tcp("127.0.0.1", bport, 60000);
        if (!socket_write_all(up, head)) throw std::runtime_error("write request failed");
        std::string buf;
        ok = read_http_response(up, buf, req.method == "HEAD", resp);
        if (!ok) throw std::runtime_error("bad response");
    } catch (const std::exception& e) {
        err = e.what();
    }
    if (up != INVALID_SOCK) SOCK_CLOSE(up);
    if (!ok) {
        audit_http_req(remote, req.method, req.target, 502, "upstream_error");
        send_plain(client, 502, "Bad Gateway", std::string("upstream debug port error: ") + err, "", req.method != "HEAD");
        return false;
    }

    std::string fallback_host = "127.0.0.1:" + std::to_string(LISTEN_PORT);
    std::string req_host = trim(get_header(req.headers, "host"));
    if (req_host.empty()) req_host = fallback_host;

    // Edge's "Allow remote debugging" channel (edge://inspect) accepts only the
    // DevTools WebSocket and returns 404 for every HTTP endpoint. Answer the standard
    // discovery/control API locally from browser-level CDP so browserURL /
    // connectOverCDP / Puppeteer / DevTools clients keep working; if upstream does
    // serve HTTP (normal --remote-debugging-port), its response is passed through.
    if (resp.status == 404) {
        bool handled = false;
        int syn_status = 200;
        std::string syn_reason = "OK";
        std::string syn_ctype;
        std::string syn_location;
        std::string sbody;
        bool m_get_head = (req.method == "GET" || req.method == "HEAD");
        if (m_get_head && req_path == "/json/version") {
            sbody = synth_json_version(req_host, upstream);
            syn_ctype = "application/json; charset=UTF-8";
            handled = true;
        } else if (m_get_head && (req_path == "/json" || req_path == "/json/list")) {
            sbody = synth_json_list(req_host, upstream, query_has_for_tab(req.target)).dump();
            syn_ctype = "application/json; charset=UTF-8";
            handled = true;
        } else if (m_get_head && req_path == "/json/protocol") {
            sbody = synth_json_protocol(upstream);
            syn_ctype = "application/json; charset=UTF-8";
            handled = true;
        } else if (req_path == "/json/new") {
            if (to_lower(req.method) != "put") {
                syn_status = 405;
                syn_reason = "Method Not Allowed";
                sbody = "Using unsafe HTTP verb " + req.method + " to invoke /json/new. "
                        "This action supports only PUT verb.";
                syn_ctype = "application/json; charset=UTF-8";
                handled = true;
            } else {
                std::string url;
                bool for_tab = false;
                parse_json_new_query(req.target, url, for_tab);
                if (!synth_json_new(req_host, url, for_tab, upstream, syn_status, sbody)) {
                    syn_reason = (syn_status == 500) ? "Internal Server Error" : "Bad Gateway";
                    syn_ctype = "text/plain; charset=UTF-8";
                } else {
                    syn_ctype = "application/json; charset=UTF-8";
                }
                handled = true;
            }
        } else if (req.method == "GET" && req_path.rfind("/json/activate/", 0) == 0 &&
                   req_path.size() > std::strlen("/json/activate/")) {
            std::string id = url_decode(req_path.substr(std::strlen("/json/activate/")));
            if (synth_json_activate(id, upstream)) {
                sbody = "Target activated";
                syn_ctype = "application/json; charset=UTF-8";
            } else {
                syn_status = 404;
                syn_reason = "Not Found";
                sbody = "No such target id: " + id;
                syn_ctype = "application/json; charset=UTF-8";
            }
            handled = true;
        } else if (req.method == "GET" && req_path.rfind("/json/close/", 0) == 0 &&
                   req_path.size() > std::strlen("/json/close/")) {
            std::string id = url_decode(req_path.substr(std::strlen("/json/close/")));
            if (synth_json_close(id, upstream)) {
                sbody = "Target is closing";
                syn_ctype = "application/json; charset=UTF-8";
            } else {
                syn_status = 404;
                syn_reason = "Not Found";
                sbody = "No such target id: " + id;
                syn_ctype = "application/json; charset=UTF-8";
            }
            handled = true;
        } else if (m_get_head && req_path.rfind("/devtools/", 0) == 0 &&
                   req_path.rfind("/devtools/page/", 0) != 0 &&
                   req_path.rfind("/devtools/browser", 0) != 0) {
            // Chromium serves the bundled DevTools frontend under /devtools/* when
            // the HTTP handler is available; on the edge://inspect channel HTTP is
            // 404, so point clients at the browser's built-in devtools:// bundle
            // (same file path + query string, e.g. /devtools/inspector.html?ws=...).
            std::string suffix = req.target.substr(std::strlen("/devtools/"));
            bool safe = !suffix.empty();
            for (unsigned char c : suffix) {
                if (c < 0x21 || c == 0x7f) { safe = false; break; }
            }
            if (safe) {
                syn_location = "devtools://devtools/bundled/" + suffix;
                syn_status = 302;
                syn_reason = "Found";
                syn_ctype = "text/plain; charset=UTF-8";
                handled = true;
            }
        } else if (m_get_head && req_path == "/") {
            // Both Chrome and Edge return 200 text/html; charset=UTF-8 with an empty body.
            syn_ctype = "text/html; charset=UTF-8";
            handled = true;
        } else {
            // Both Chrome and Edge return 404 text/html with an empty body for unknown paths.
            syn_status = 404;
            syn_reason = "Not Found";
            syn_ctype = "text/html";
            handled = true;
        }
        if (handled) {
            bool ka = client_wants_keepalive(req);
            std::string out = "HTTP/1.1 " + std::to_string(syn_status) + " " + syn_reason + "\r\n";
            out += "Content-Type: " + syn_ctype + "\r\n";
            // Same security headers Chromium's DevToolsHttpHandler adds to every response.
            out += "Cross-Origin-Opener-Policy: same-origin\r\n";
            out += "Cross-Origin-Embedder-Policy: require-corp\r\n";
            out += "Cross-Origin-Resource-Policy: same-origin\r\n";
            out += "X-Frame-Options: DENY\r\n";
            out += "Content-Security-Policy: frame-ancestors 'none'\r\n";
            if (!syn_location.empty()) out += "Location: " + syn_location + "\r\n";
            out += "Content-Length: " + std::to_string(sbody.size()) + "\r\n";
            out += ka ? "Connection: keep-alive\r\n\r\n" : "Connection: close\r\n\r\n";
            if (req.method != "HEAD") out += sbody;
            bool sent = socket_write_all(client, out);
            audit_http_req(remote, req.method, req.target, syn_status, "synthesized");
            return ka && sent;
        }
    }

    std::string body = resp.body;
    std::string bp = std::to_string(bport);
    replace_all(body, "127.0.0.1:" + bp, req_host);
    replace_all(body, "localhost:" + bp, req_host);
    replace_all(body, "[::1]:" + bp, req_host);
    std::string out = "HTTP/1.1 " + std::to_string(resp.status) + " " +
                      (resp.reason.empty() ? reason_for(resp.status) : resp.reason) + "\r\n";
    for (const auto& h : resp.headers) {
        std::string kl = to_lower(h.name);
        if (kl == "transfer-encoding" || kl == "content-length" || kl == "connection" ||
            kl == "keep-alive" || kl == "x-cdp-daemon-auth") {
            continue;
        }
        out += h.name + ": " + h.value + "\r\n";
    }
    bool keep_alive = client_wants_keepalive(req);
    out += "Content-Length: " + std::to_string(body.size()) + "\r\n";
    out += keep_alive ? "Connection: keep-alive\r\n\r\n" : "Connection: close\r\n\r\n";
    if (req.method != "HEAD") out += body;
    bool sent = socket_write_all(client, out);
    audit_http_req(remote, req.method, req.target, resp.status);
    return keep_alive && sent;
}

static void handle_ws(sock_t& client, const HttpRequest& req, std::string& leftover,
                      Upstream* upstream, const std::string& remote) {
    std::string key = trim(get_header(req.headers, "sec-websocket-key"));
    if (key.empty()) {
        audit_http_req(remote, req.method, req.target, 400, "missing_key");
        send_plain(client, 400, "Bad Request", "missing Sec-WebSocket-Key");
        return;
    }
    std::string target = req.target;
    size_t q = target.find_first_of("?#");
    if (q != std::string::npos) target.resize(q);
    if (upstream->is_closed()) {
        audit_http_req(remote, req.method, req.target, 503, "upstream_reconnecting");
        send_plain(client, 503, "Service Unavailable", "upstream reconnecting");
        return;
    }

    std::string kind;
    std::string main_session;
    if (target == endpoint_path()) {
        kind = "browser";
    } else if (target.rfind("/devtools/page/", 0) == 0 && target.size() > std::strlen("/devtools/page/")) {
        std::string target_id = url_decode(target.substr(std::strlen("/devtools/page/")));
        if (!valid_utf8(target_id)) {
            audit_http_req(remote, req.method, req.target, 400, "bad_url");
            send_plain(client, 400, "Bad Request", "bad request url");
            return;
        }
        try {
            Json params = Json::obj();
            params.set("targetId", Json::str(target_id));
            params.set("flatten", Json::boolean(true));
            Json res = upstream->invoke("Target.attachToTarget", std::move(params), 30000);
            const Json* sv = res.get("sessionId");
            if (!sv || sv->type != Json::STR || sv->s.empty()) {
                throw std::runtime_error("attachToTarget returned no sessionId");
            }
            main_session = sv->s;
        } catch (const std::exception& e) {
            audit_http_req(remote, req.method, req.target, 404, "no_such_target");
            send_plain(client, 404, "Not Found",
                       "no such target: " + target_id + " (" + e.what() + ")");
            return;
        }
        kind = "page";
    } else {
        audit_http_req(remote, req.method, req.target, 404, "unknown_ws_path");
        send_plain(client, 404, "Not Found", "unknown websocket path");
        return;
    }

    std::string accept = base64_encode(sha1_raw(key + WS_GUID));
    std::string hs = "HTTP/1.1 101 Switching Protocols\r\n";
    hs += "Upgrade: websocket\r\n";
    hs += "Connection: Upgrade\r\n";
    hs += "Sec-WebSocket-Accept: " + accept + "\r\n\r\n";
    auto conn = std::make_shared<Client>(client, kind, main_session, remote);
    client = INVALID_SOCK;  // WsConn now owns the socket fd until last shared_ptr<Client> drops
    upstream->add_client(conn, main_session);
    if (!socket_write_all(conn->wsconn.fd(), hs)) {
        upstream->cleanup_client(conn);
        return;
    }
    {
        Json wf = Json::obj();
        wf.set("remote", Json::str(remote));
        wf.set("kind", Json::str(kind));
        wf.set("path", Json::str(strip_query(req.target)));
        wf.set("status", Json::num(101));
        audit_event("ws_open", wf);
    }
    conn->mark_ready();

    std::string buf = leftover;
    std::string parts;
    for (;;) {
        try {
            WsFrame fr;
            while (ws_try_pop(buf, fr)) {
                if (fr.opcode == 0x8) {
                    conn->wsconn.send_close(1000, "");
                    conn->wsconn.drain(200);
                    goto done;
                }
                if (fr.opcode == 0x9) {
                    conn->wsconn.send_pong(fr.payload);
                    continue;
                }
                if (fr.opcode == 0xA) continue;
                if (fr.opcode == 0x0 || fr.opcode == 0x1 || fr.opcode == 0x2) {
                    if (parts.size() + fr.payload.size() > MAX_WS_MESSAGE) throw WsTooLargeException();
                    parts += fr.payload;
                    if (fr.fin) {
                        std::string raw = std::move(parts);
                        parts.clear();
                        upstream->handle_client_text(conn, raw);
                    }
                } else {
                    conn->wsconn.send_close(1002, "protocol error");
                    conn->wsconn.drain(200);
                    goto done;
                }
            }
        } catch (const WsTooLargeException&) {
            conn->wsconn.send_close(1009, "message too big");
            conn->wsconn.drain(200);
            break;
        } catch (...) {
            break;
        }
        char tmp[65536];
        long long n = socket_recv_some(conn->wsconn.fd(), tmp, sizeof(tmp));
        if (n <= 0) break;
        buf.append(tmp, (size_t)n);
    }
done:
    upstream->cleanup_client(conn);
    conn->wsconn.shutdown_and_join();
    conn.reset();
}

static std::atomic<int> g_active_conns{0};
static const int MAX_ACTIVE_CONNS = 512;

static void handle_connection(sock_t client, const std::string& remote, Upstream* upstream) {
    struct ConnGuard {
        ~ConnGuard() { g_active_conns.fetch_sub(1); }
    };
    if (g_active_conns.fetch_add(1) + 1 > MAX_ACTIVE_CONNS) {
        g_active_conns.fetch_sub(1);
        SOCK_CLOSE(client);
        return;
    }
    ConnGuard guard;
    try {
        std::string buf;
        for (;;) {
            HttpRequest req;
            int err_status = 0;
            if (!read_http_request(client, buf, req, err_status)) {
                if (err_status != 0) {
                    audit_http_req(remote, req.method, req.target, err_status,
                                   err_status == 413 ? "payload_too_large" : "bad_request");
                    send_plain(client, err_status, reason_for(err_status),
                               err_status == 413 ? "payload too large" : "bad request", "", req.method != "HEAD");
                }
                break;
            }
            SecurityReject rej;
            if (!security_check(req, rej)) {
                audit_http_req(remote, req.method, req.target, rej.status, rej.reason);
                send_plain(client, rej.status, reason_for(rej.status), rej.message, rej.extra_headers, req.method != "HEAD");
                break;
            }
            std::string upgrade = to_lower(trim(get_header(req.headers, "upgrade")));
            if (req.method == "GET" && upgrade == "websocket") {
                handle_ws(client, req, buf, upstream, remote);
                break;
            }
            bool keep = proxy_http(client, req, remote, upstream);
            if (!keep) break;
        }
    } catch (...) {
        // swallow connection-level errors
    }
    if (client != INVALID_SOCK) SOCK_CLOSE(client);
}

// ---------------------------------------------------------------------------
// config / main
// ---------------------------------------------------------------------------
static std::string default_port_file() {
#ifdef _WIN32
    const char* base = std::getenv("LOCALAPPDATA");
    if (!base || !*base) base = std::getenv("USERPROFILE");
    std::string b = (base && *base) ? base : ".";
    return b + "\\Microsoft\\Edge\\User Data\\DevToolsActivePort";
#elif defined(__APPLE__)
    const char* home = std::getenv("HOME");
    std::string b = (home && *home) ? home : ".";
    return b + "/Library/Application Support/Microsoft Edge/DevToolsActivePort";
#else
    const char* home = std::getenv("HOME");
    std::string b = (home && *home) ? home : ".";
    return b + "/.config/microsoft-edge/DevToolsActivePort";
#endif
}

static long long parse_connect_timeout_env(const char* raw) {
    if (!raw) return -1;
    std::string s = to_lower(trim(raw));
    if (s.empty() || s == "0" || s == "inf" || s == "infinity" || s == "forever" ||
        s == "never" || s == "none") {
        return -1;
    }
    try {
        size_t idx = 0;
        double v = std::stod(s, &idx);
        if (idx != s.size()) throw std::runtime_error("bad");
        if (!(v > 0)) return -1;
        double ms = v * 1000.0;
        if (ms > 1e12) ms = 1e12;
        if (ms < 1) ms = 1;
        return (long long)ms;
    } catch (...) {
        log_err_line("[daemon] invalid CDP_CONNECT_TIMEOUT: %s", raw);
        std::exit(1);
    }
}

int main(int argc, char** argv) {
#ifdef _WIN32
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) {
        log_err_line("[daemon] WSAStartup failed");
        return 1;
    }
#else
    signal(SIGPIPE, SIG_IGN);
#endif

    std::string host;
    int port = -1;
    std::string token;
    std::string log_path;
    bool no_focus = false;
    for (int i = 1; i < argc; ++i) {
        std::string a = argv[i];
        if (a == "--host" && i + 1 < argc) {
            host = argv[++i];
        } else if (a.rfind("--host=", 0) == 0) {
            host = a.substr(7);
        } else if (a == "--port" && i + 1 < argc) {
            try { port = std::stoi(argv[++i]); } catch (...) { port = -2; }
        } else if (a.rfind("--port=", 0) == 0) {
            try { port = std::stoi(a.substr(7)); } catch (...) { port = -2; }
        } else if (a == "--token" && i + 1 < argc) {
            token = argv[++i];
        } else if (a.rfind("--token=", 0) == 0) {
            token = a.substr(8);
        } else if (a == "--log" && i + 1 < argc) {
            log_path = argv[++i];
        } else if (a.rfind("--log=", 0) == 0) {
            log_path = a.substr(6);
        } else if (a == "--no-focus") {
            no_focus = true;
        } else {
            log_err_line("usage: %s [--host HOST] [--port PORT] [--token TOKEN] [--log PATH] [--no-focus]", argv[0]);
            return 2;
        }
    }
    if (token.empty()) {
        const char* et = std::getenv("CDP_DAEMON_TOKEN");
        if (et && *et) token = trim(et);
    }
    if (!token.empty()) token = trim(token);
    for (unsigned char c : token) {
        if (c < 0x21 || c > 0x7e) {
            log_err_line("[daemon] invalid token: only visible ASCII characters allowed");
            return 2;
        }
    }
    if (!no_focus) {
        const char* nf = std::getenv("CDP_DAEMON_NO_FOCUS");
        if (nf) {
            std::string v = to_lower(trim(nf));
            no_focus = (v == "1" || v == "true" || v == "yes" || v == "on");
        }
    }
    if (log_path.empty()) {
        const char* el = std::getenv("CDP_DAEMON_LOG");
        if (el && *el) log_path = trim(el);
    }
    log_path = trim(log_path);
    if (port == -1) {
        const char* ep = std::getenv("CDP_DAEMON_PORT");
        if (ep && *ep) {
            try { port = std::stoi(trim(ep)); } catch (...) { port = -2; }
        } else {
            port = std::stoi(DEFAULT_CPP_PORT);
        }
    }
    if (port < 1 || port > 65535) {
        log_err_line("[daemon] invalid port");
        return 2;
    }
    AUTH_TOKEN = token;
    AUDIT_LOG_PATH = log_path;
    NO_FOCUS = no_focus;
    if (!AUDIT_LOG_PATH.empty()) {
        AUDIT_FILE.open(AUDIT_LOG_PATH, std::ios::app | std::ios::binary);
        if (!AUDIT_FILE.is_open()) {
            log_err_line("[daemon] cannot open audit log %s", AUDIT_LOG_PATH.c_str());
            return 1;
        }
        AUDIT_OPEN = true;
    }
    if (host.empty()) {
        const char* eh = std::getenv("CDP_DAEMON_HOST");
        if (eh && *eh) host = trim(eh);
    }
    host = trim(host);
    LISTEN_HOST = host.empty() ? "0.0.0.0" : host;
    LISTEN_PORT = port;
    const char* pf = std::getenv("CDP_DEVTOOLS_PORT_FILE");
    PORT_FILE = (pf && *pf) ? std::string(pf) : default_port_file();
    CONNECT_TIMEOUT_MS = parse_connect_timeout_env(std::getenv("CDP_CONNECT_TIMEOUT"));

    {
        std::string ferr;
        if (!read_devtools_active_port(PORT_FILE, BROWSER_PORT, BROWSER_WS_PATH, ferr)) {
            log_err_line("[daemon] cannot read DevToolsActivePort %s: %s", PORT_FILE.c_str(), ferr.c_str());
            return 1;
        }
    }

    sock_t server = INVALID_SOCK;
    try {
        server = listen_tcp(LISTEN_HOST, LISTEN_PORT);
    } catch (const std::exception& e) {
        log_err_line("[daemon] listen failed: %s", e.what());
        return 1;
    }
    log_line("[daemon] connecting ws://127.0.0.1:%d%s ...", BROWSER_PORT, BROWSER_WS_PATH.c_str());
    std::unique_ptr<Upstream> upstream;
    try {
        upstream = std::make_unique<Upstream>(BROWSER_PORT, BROWSER_WS_PATH, CONNECT_TIMEOUT_MS);
    } catch (const std::exception& e) {
        log_err_line("[daemon] connect failed: %s", e.what());
        SOCK_CLOSE(server);
        return 1;
    }
    if (!AUTH_TOKEN.empty()) {
        log_line("[daemon] auth: ON (Bearer token configured via --token / CDP_DAEMON_TOKEN)");
    } else {
        log_line("[daemon] auth: OFF (open mode; set --token or CDP_DAEMON_TOKEN to enable Bearer auth)");
    }
    {
        Json sf = Json::obj();
        sf.set("listen", Json::str("http://" + LISTEN_HOST + ":" + std::to_string(LISTEN_PORT)));
        sf.set("auth", Json::str(AUTH_TOKEN.empty() ? "none" : "bearer"));
        sf.set("no_focus", Json::boolean(NO_FOCUS));
        audit_event("startup", sf);
    }
    log_line("[daemon] connected (auto-reconnect on upstream close); listening http://%s:%d (%s)",
             LISTEN_HOST.c_str(), LISTEN_PORT,
             AUTH_TOKEN.empty() ? "auth OFF" : "Bearer auth ON");

    for (;;) {
        sockaddr_storage ss{};
#ifdef _WIN32
        int slen = sizeof(ss);
#else
        socklen_t slen = sizeof(ss);
#endif
        sock_t c = ::accept(server, (sockaddr*)&ss, &slen);
        if (c == INVALID_SOCK) {
#ifndef _WIN32
            if (errno == EINTR) continue;
#endif
            continue;
        }
        set_nodelay(c);
        std::string remote = sockaddr_to_ip(ss);
        try {
            std::thread([c, remote, up = upstream.get()] { handle_connection(c, remote, up); }).detach();
        } catch (...) {
            SOCK_CLOSE(c);
        }
    }
    return 0;
}



