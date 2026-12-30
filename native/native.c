/* The only native code in urlchecker: TLS on memory buffers, and opening an ICMP socket.
 *
 * Rules this file keeps:
 * - No network I/O, no clock of its own, no globals, no signals. Blood moves the bytes.
 * - Every pointer from the caller is used during the call and never kept.
 * - A TLS handle is freed by exactly one uc_tls_free call, from its linear owner in native.blood.
 *   A root set that loaded is never freed; see Roots there.
 * - The AWS-LC error queue is cleared on the way into every call that reads it.
 */
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <openssl/bio.h>
#include <openssl/err.h>
#include <openssl/pem.h>
#include <openssl/ssl.h>
#include <openssl/x509.h>
#include <openssl/x509v3.h>

#ifndef OPENSSL_IS_AWSLC
#error "urlchecker is written against AWS-LC"
#endif

/* ---- trust roots ------------------------------------------------------------------------- */

typedef struct uc_roots {
    X509_STORE *store;
    STACK_OF(X509) *denied; /* certificates the OS explicitly distrusts */
} uc_roots;

void uc_roots_free(uc_roots *r) {
    if (r == NULL) return;
    X509_STORE_free(r->store);
    sk_X509_pop_free(r->denied, X509_free);
    free(r);
}

uc_roots *uc_roots_new(void) {
    uc_roots *r = calloc(1, sizeof *r);
    if (r == NULL) return NULL;
    r->store = X509_STORE_new();
    r->denied = sk_X509_new_null();
    if (r->store == NULL || r->denied == NULL) {
        uc_roots_free(r);
        return NULL;
    }
    return r;
}

/* Adds every certificate of a PEM bundle; returns how many. Like Go, it skips a block that does
 * not parse, so one odd certificate does not disable the rest. */
int32_t uc_roots_add_pem(uc_roots *r, const uint8_t *pem, size_t len) {
    if (len > INT_MAX) return 0;
    BIO *bio = BIO_new_mem_buf(pem, (int)len);
    if (bio == NULL) return 0;
    int32_t n = 0;
    char *name = NULL, *header = NULL;
    unsigned char *der = NULL;
    long der_len = 0;
    while (PEM_read_bio(bio, &name, &header, &der, &der_len) == 1) {
        if (strcmp(name, "CERTIFICATE") == 0) {
            const uint8_t *p = der;
            X509 *x = d2i_X509(NULL, &p, der_len);
            if (x != NULL && X509_STORE_add_cert(r->store, x) == 1 && n < INT32_MAX) n++;
            X509_free(x);
        }
        OPENSSL_free(name);
        OPENSSL_free(header);
        OPENSSL_free(der);
    }
    BIO_free(bio);
    ERR_clear_error();
    return n;
}

/* Adds one DER certificate as a root, or as a denied certificate. ca_only skips a certificate that
 * is not a self-issued CA. Returns 1 when added. */
int32_t uc_roots_add_der(uc_roots *r, const uint8_t *der, size_t len, int32_t ca_only, int32_t deny) {
    if (len > LONG_MAX) return 0;
    const uint8_t *p = der;
    X509 *x = d2i_X509(NULL, &p, (long)len);
    int32_t ok = 0;
    if (x != NULL) {
        if (deny) {
            if (sk_X509_push(r->denied, x)) {
                x = NULL; /* the stack owns it now */
                ok = 1;
            }
        } else if (!ca_only || (X509_check_ca(x) &&
                                X509_NAME_cmp(X509_get_subject_name(x), X509_get_issuer_name(x)) == 0)) {
            ok = X509_STORE_add_cert(r->store, x) == 1;
        }
    }
    X509_free(x);
    ERR_clear_error();
    return ok;
}

/* ---- TLS client -------------------------------------------------------------------------- */

enum { UC_DONE = 0, UC_WANT_READ = -1, UC_ERROR = -2 };

typedef struct uc_tls {
    SSL_CTX *ctx;
    SSL *ssl;
    BIO *in;  /* network -> SSL; owned by ssl */
    BIO *out; /* SSL -> network; owned by ssl */
    char err[256];
} uc_tls;

void uc_tls_free(uc_tls *t) {
    if (t == NULL) return;
    SSL_free(t->ssl);
    SSL_CTX_free(t->ctx);
    free(t);
}

static int is_ip(const char *host) {
    ASN1_OCTET_STRING *ip = a2i_IPADDRESS(host);
    ERR_clear_error();
    if (ip == NULL) return 0;
    ASN1_OCTET_STRING_free(ip);
    return 1;
}

/* host is NUL-terminated by the caller of this helper. */
static int configure(uc_tls *t, const char *host, int h2) {
    t->ctx = SSL_CTX_new(TLS_client_method());
    if (t->ctx == NULL) return 0;
    if (!SSL_CTX_set_min_proto_version(t->ctx, TLS1_2_VERSION) ||
        !SSL_CTX_set_max_proto_version(t->ctx, TLS1_3_VERSION)) return 0;
    /* uc_tls_verify checks the chain after the handshake and before any request is sent, so the
     * expiry of a bad certificate can still be reported. The server's proof that it holds the
     * key is checked during the handshake whatever this mode is. */
    SSL_CTX_set_verify(t->ctx, SSL_VERIFY_NONE, NULL);
    SSL_CTX_set_session_cache_mode(t->ctx, SSL_SESS_CACHE_OFF);
    t->ssl = SSL_new(t->ctx);
    if (t->ssl == NULL) return 0;
    static const uint8_t both[] = "\x02h2\x08http/1.1";
    const uint8_t *alpn = h2 ? both : both + 3;
    if (SSL_set_alpn_protos(t->ssl, alpn, h2 ? 12 : 9) != 0) return 0;
    if (!is_ip(host) && SSL_set_tlsext_host_name(t->ssl, host) != 1) return 0;
    t->in = BIO_new(BIO_s_mem());
    t->out = BIO_new(BIO_s_mem());
    if (t->in == NULL || t->out == NULL) {
        BIO_free(t->in);
        BIO_free(t->out);
        return 0;
    }
    BIO_set_mem_eof_return(t->in, -1); /* empty means "wait", not "closed" */
    BIO_set_mem_eof_return(t->out, -1);
    SSL_set_bio(t->ssl, t->in, t->out);
    SSL_set_connect_state(t->ssl);
    return 1;
}

/* Copies a host name without its trailing dot; 0 when it is empty, too long or holds a NUL. */
static int copy_host(char out[256], const uint8_t *host, size_t len) {
    if (len > 0 && host[len - 1] == '.') len--;
    if (len == 0 || len > 255 || memchr(host, 0, len) != NULL) return 0;
    memcpy(out, host, len);
    out[len] = 0;
    return 1;
}

uc_tls *uc_tls_new(const uint8_t *host, size_t host_len, int32_t h2) {
    char name[256];
    if (!copy_host(name, host, host_len)) return NULL;
    ERR_clear_error();
    uc_tls *t = calloc(1, sizeof *t);
    if (t == NULL) return NULL;
    if (!configure(t, name, h2)) {
        uc_tls_free(t);
        ERR_clear_error();
        return NULL;
    }
    return t;
}

static int32_t fail(uc_tls *t, const char *fallback) {
    uint32_t e = ERR_peek_error();
    const char *why = e ? ERR_reason_error_string(e) : NULL;
    snprintf(t->err, sizeof t->err, "%s", why ? why : fallback);
    ERR_clear_error();
    return UC_ERROR;
}

/* Copies the last error's text; returns its length. */
int32_t uc_tls_error(const uc_tls *t, uint8_t *out, size_t cap) {
    size_t n = strlen(t->err);
    if (n > cap) n = cap;
    if (n > 0) memcpy(out, t->err, n);
    return (int32_t)n;
}

/* Bytes from the network. */
int32_t uc_tls_feed(uc_tls *t, const uint8_t *data, size_t len) {
    if (len == 0) return UC_DONE;
    if (len > INT_MAX) return UC_ERROR;
    ERR_clear_error();
    return BIO_write(t->in, data, (int)len) == (int)len ? UC_DONE : fail(t, "out of memory");
}

/* Bytes for the network; returns how many were copied, 0 when there are none. */
int32_t uc_tls_take(uc_tls *t, uint8_t *out, size_t cap) {
    if (cap == 0 || BIO_pending(t->out) == 0) return 0;
    int n = BIO_read(t->out, out, cap > INT_MAX ? INT_MAX : (int)cap);
    return n > 0 ? n : 0;
}

int32_t uc_tls_handshake(uc_tls *t) {
    ERR_clear_error();
    int rc = SSL_do_handshake(t->ssl);
    if (rc == 1) return UC_DONE;
    return SSL_get_error(t->ssl, rc) == SSL_ERROR_WANT_READ ? UC_WANT_READ : fail(t, "handshake failed");
}

/* 1 when the server chose HTTP/2. */
int32_t uc_tls_is_h2(const uc_tls *t) {
    const uint8_t *p = NULL;
    unsigned n = 0;
    SSL_get0_alpn_selected(t->ssl, &p, &n);
    return n == 2 && memcmp(p, "h2", 2) == 0;
}

/* The earliest expiry in the chain the server sent, as Unix seconds. 0 when it sent none. */
int64_t uc_tls_not_after(const uc_tls *t) {
    STACK_OF(X509) *chain = SSL_get_peer_full_cert_chain(t->ssl);
    int64_t first = 0;
    for (size_t i = 0; chain != NULL && i < sk_X509_num(chain); i++) {
        int64_t at = 0;
        if (ASN1_TIME_to_posix(X509_get0_notAfter(sk_X509_value(chain, i)), &at) == 1 &&
            (first == 0 || at < first)) first = at;
    }
    ERR_clear_error();
    return first;
}

/* Whether the leaf is for host. AWS-LC refuses two wildcard forms that Go accepts and internal
 * CAs issue: a matched label with an underscore, and a wildcard right under the top level. */
static int is_for(X509 *leaf, const char *host) {
    if (is_ip(host)) return X509_check_ip_asc(leaf, host, 0) == 1;
    size_t len = strlen(host);
    if (len > 0 && host[len - 1] == '.') len--;
    if (len == 0) return 0;
    if (X509_check_host(leaf, host, len, X509_CHECK_FLAG_NEVER_CHECK_SUBJECT |
                                             X509_CHECK_FLAG_NO_PARTIAL_WILDCARDS, NULL) == 1) return 1;
    const char *dot = memchr(host, '.', len);
    if (dot == NULL || dot == host) return 0;
    size_t rest = len - (size_t)(dot - host); /* ".example.com" */
    GENERAL_NAMES *names = X509_get_ext_d2i(leaf, NID_subject_alt_name, NULL, NULL);
    int ok = 0;
    for (size_t i = 0; !ok && names != NULL && i < sk_GENERAL_NAME_num(names); i++) {
        const GENERAL_NAME *n = sk_GENERAL_NAME_value(names, i);
        if (n->type != GEN_DNS) continue;
        const char *p = (const char *)ASN1_STRING_get0_data(n->d.dNSName);
        size_t plen = (size_t)ASN1_STRING_length(n->d.dNSName);
        /* "*" and then exactly the rest of the host. A NUL in the name cannot match one in host. */
        ok = plen == rest + 1 && rest > 1 && p[0] == '*' && OPENSSL_strncasecmp(p + 1, dot, rest) == 0;
    }
    GENERAL_NAMES_free(names);
    return ok;
}

/* The name of the broken digest a certificate is signed with, or NULL. */
static const char *weak_digest(const X509 *cert) {
    int digest = NID_undef;
    if (!OBJ_find_sigid_algs(X509_get_signature_nid(cert), &digest, NULL)) return NULL;
    switch (digest) {
        case NID_md4: return "MD4";
        case NID_md5: return "MD5";
        case NID_sha1: return "SHA-1";
        default: return NULL;
    }
}

/* Checks the server's chain against roots and its name against host. */
int32_t uc_tls_verify(uc_tls *t, const uc_roots *roots, const uint8_t *host, size_t host_len) {
    char name[256];
    if (!copy_host(name, host, host_len)) {
        snprintf(t->err, sizeof t->err, "invalid host name");
        return UC_ERROR;
    }
    ERR_clear_error();
    STACK_OF(X509) *chain = SSL_get_peer_full_cert_chain(t->ssl);
    if (chain == NULL || sk_X509_num(chain) == 0) {
        snprintf(t->err, sizeof t->err, "server sent no certificate");
        return UC_ERROR;
    }
    int32_t rc = UC_ERROR;
    X509_STORE_CTX *ctx = X509_STORE_CTX_new();
    if (ctx == NULL || !X509_STORE_CTX_init(ctx, roots->store, sk_X509_value(chain, 0), chain) ||
        !X509_STORE_CTX_set_default(ctx, "ssl_server")) {
        fail(t, "out of memory");
        goto done;
    }
    X509_VERIFY_PARAM *param = X509_STORE_CTX_get0_param(ctx);
    /* As in Go, any certificate in the root set is trusted, self-signed or not. */
    X509_VERIFY_PARAM_set_flags(param, X509_V_FLAG_PARTIAL_CHAIN);
    if (X509_verify_cert(ctx) != 1) {
        int code = X509_STORE_CTX_get_error(ctx);
        /* Never let a failure without a code read as "ok". */
        snprintf(t->err, sizeof t->err, "%s",
                 code == X509_V_OK ? "verification failed" : X509_verify_cert_error_string(code));
        goto done;
    }
    STACK_OF(X509) *path = X509_STORE_CTX_get0_chain(ctx);
    size_t depth = sk_X509_num(path);
    if (depth == 0) {
        snprintf(t->err, sizeof t->err, "verification failed");
        goto done;
    }
    if (!is_for(sk_X509_value(path, 0), name)) {
        snprintf(t->err, sizeof t->err, "certificate hostname mismatch: not valid for %s", name);
        goto done;
    }
    /* The last one is trusted for being in the root set, not for its signature. */
    for (size_t i = 0; i + 1 < depth; i++) {
        const char *weak = weak_digest(sk_X509_value(path, i));
        if (weak != NULL) {
            snprintf(t->err, sizeof t->err, "certificate signed with insecure algorithm %s", weak);
            goto done;
        }
    }
    for (size_t i = 0; i < depth; i++) {
        for (size_t j = 0; j < sk_X509_num(roots->denied); j++) {
            if (X509_cmp(sk_X509_value(path, i), sk_X509_value(roots->denied, j)) == 0) {
                snprintf(t->err, sizeof t->err, "certificate is distrusted by the system");
                goto done;
            }
        }
    }
    rc = UC_DONE;
done:
    X509_STORE_CTX_free(ctx);
    ERR_clear_error();
    return rc;
}

/* Decrypted bytes: > 0 how many, 0 the server closed cleanly, or UC_WANT_READ / UC_ERROR. */
int32_t uc_tls_read(uc_tls *t, uint8_t *out, size_t cap) {
    if (cap == 0) return UC_ERROR;
    ERR_clear_error();
    int n = SSL_read(t->ssl, out, cap > INT_MAX ? INT_MAX : (int)cap);
    if (n > 0) return n;
    switch (SSL_get_error(t->ssl, n)) {
        case SSL_ERROR_ZERO_RETURN: return 0;
        case SSL_ERROR_WANT_READ: return UC_WANT_READ;
        default: return fail(t, "read failed");
    }
}

/* Encrypts all of data into the outgoing buffer, which grows as needed. */
int32_t uc_tls_write(uc_tls *t, const uint8_t *data, size_t len) {
    if (len == 0) return UC_DONE;
    if (len > INT_MAX) return UC_ERROR;
    ERR_clear_error();
    return SSL_write(t->ssl, data, (int)len) == (int)len ? UC_DONE : fail(t, "write failed");
}

/* ---- ICMP socket ------------------------------------------------------------------------- */

/* Opens a non-blocking ICMP socket and returns it, or -errno. A raw socket needs CAP_NET_RAW; the
 * unprivileged datagram socket needs the process GID in net.ipv4.ping_group_range. *raw says which
 * one it is. df sets don't-fragment on every packet (Linux only; -ENOTSUP elsewhere). */
int32_t uc_icmp_open(int32_t v6, int32_t df, int32_t *raw) {
    int family = v6 ? AF_INET6 : AF_INET;
    int proto = v6 ? IPPROTO_ICMPV6 : IPPROTO_ICMP;
    *raw = 1;
#ifndef __linux__
    if (df) return -ENOTSUP;
#endif
    int fd = socket(family, SOCK_RAW, proto);
    if (fd < 0) {
        *raw = 0;
        fd = socket(family, SOCK_DGRAM, proto);
        if (fd < 0) return -errno;
    }
    int flags = fcntl(fd, F_GETFL);
    int ok = flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 && fcntl(fd, F_SETFD, FD_CLOEXEC) == 0;
#ifdef __linux__
    if (ok && df) {
        int val = v6 ? IPV6_PMTUDISC_DO : IP_PMTUDISC_DO;
        ok = v6 ? setsockopt(fd, IPPROTO_IPV6, IPV6_MTU_DISCOVER, &val, sizeof val) == 0
                : setsockopt(fd, IPPROTO_IP, IP_MTU_DISCOVER, &val, sizeof val) == 0;
    }
#endif
    if (!ok) {
        int e = errno;
        close(fd);
        return -e;
    }
    return fd;
}
