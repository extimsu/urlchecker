#!/usr/bin/env python3
"""End-to-end tests: runs a urlchecker binary against local servers.

    python3 tests/e2e.py ./dist/urlchecker

Needs only the Python standard library and the openssl command. The ICMP and Kubernetes cases need
Linux and root; elsewhere they are skipped.
"""
import http.server
import gzip
import json
import os
import re
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

BIN = os.path.abspath(sys.argv[1])
ONLY = sys.argv[2] if len(sys.argv) > 2 else ""
ROOT_LINUX = sys.platform == "linux" and os.geteuid() == 0
TMP = tempfile.mkdtemp(prefix="urlchecker-e2e-")
ENV = {**os.environ, "SSL_CERT_FILE": f"{TMP}/ca.pem"}

# ---- servers ------------------------------------------------------------------------------------


def openssl(*args):
    subprocess.run(["openssl", *args], check=True, capture_output=True, cwd=TMP)


def make_certs():
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "365",
            "-subj", "/CN=e2e CA", "-keyout", "ca.key", "-out", "ca.pem",
            "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign")
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "90",
            "-subj", "/CN=localhost", "-keyout", "self.key", "-out", "self.pem", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1")
    for name, san, dates in [
        ("good", "DNS:localhost,IP:127.0.0.1", ["-days", "30"]),
        ("wrong", "DNS:other.test", ["-days", "30"]),
        ("expired", "DNS:localhost,IP:127.0.0.1", ["-startdate", "20200101000000Z", "-enddate", "20200201000000Z"]),
        ("client", "DNS:localhost,IP:127.0.0.1", ["-days", "30"]),
        ("sha1", "DNS:localhost,IP:127.0.0.1", ["-days", "30", "-sha1"]),
        ("wild", "DNS:*.test,DNS:*.a.test", ["-days", "30"]),
    ]:
        openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-subj", "/CN=localhost",
                "-keyout", f"{name}.key", "-out", f"{name}.csr")
        eku = "clientAuth" if name == "client" else "serverAuth"
        with open(f"{TMP}/{name}.ext", "w") as f:
            f.write(f"subjectAltName={san}\nextendedKeyUsage={eku}\n")
        if name == "expired":
            # Only "ca" sets a start date in every OpenSSL version.
            open(f"{TMP}/index.txt", "w").close()
            write("ca.cnf", f"[ca]\ndefault_ca=c\n[c]\ndatabase={TMP}/index.txt\nnew_certs_dir={TMP}\nrand_serial=yes\n"
                            "default_md=sha256\npolicy=p\n[p]\ncommonName=supplied\n")
            openssl("ca", "-batch", "-notext", "-config", "ca.cnf", "-in", f"{name}.csr", "-cert", "ca.pem", "-keyfile", "ca.key",
                    "-extfile", f"{name}.ext", "-out", f"{name}.pem", *dates)
            continue
        openssl("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
                "-extfile", f"{name}.ext", "-out", f"{name}.pem", *dates)


class Site(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *a):
        pass

    def reply(self, code, body=b"", **headers):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        Site.seen.append((self.command, self.path, self.headers.get("Host"), self.headers.get("User-Agent")))
        p = self.path.split("?")[0]
        if p == "/ok":
            self.reply(200, b'{"database": "ok"}')
        elif p == "/500":
            self.reply(500, b"broken")
        elif p == "/needslength":
            self.reply(200 if self.headers.get("Content-Length") == "0" else 411)
        elif p == "/redirect":
            self.reply(302, Location="/ok")
        elif p == "/loop":
            self.reply(302, Location="/loop")
        elif p == "/badredirect":
            self.reply(302, Location="ftp://x/")
        elif p == "/noloc":
            self.reply(302)
        elif p == "/big":
            self.reply(200, b"needle" + b"x" * (3 << 20) + b"tail")
        elif p == "/chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in (b"hel", b"lo wor", b"ld"):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.write(b"0\r\n\r\n")
        elif p == "/truncated":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nshort")
            self.close_connection = True
        elif p == "/untilclose":
            self.wfile.write(b"HTTP/1.0 200 OK\r\n\r\nold server")
            self.close_connection = True
        elif p == "/junk":
            self.wfile.write(b"SSH-2.0-OpenSSH_9.9\r\n\r\n")
            self.close_connection = True
        elif p == "/continue":
            self.wfile.write(b"HTTP/1.1 103 Early Hints\r\nLink: </x>\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            self.close_connection = True
        elif p == "/slow":
            time.sleep(3)
            self.reply(200)
        elif p == "/drip":  # never finishes, but always sends something
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b"x")
                    time.sleep(0.05)
            except OSError:
                pass
        else:
            self.reply(404)

    do_HEAD = do_POST = do_PUT = do_PATCH = do_GET


class Quiet(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, *a):
        pass


def serve_http(cert=None, tls=None, handler=Site):
    srv = Quiet(("127.0.0.1", 0), handler)
    if cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if cert == "sha1":
            ctx.set_ciphers("ALL:@SECLEVEL=0")  # OpenSSL would refuse to serve it
        ctx.load_cert_chain(f"{TMP}/{cert}.pem", f"{TMP}/{cert}.key")
        if tls:
            ctx.minimum_version = ctx.maximum_version = tls
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]


def serve_raw(reply):
    """Answers every connection with these bytes."""
    srv = socket.create_server(("127.0.0.1", 0))

    def loop():
        while True:
            c, _ = srv.accept()
            try:
                c.recv(65536)
                c.sendall(reply)
            except OSError:
                pass
            c.close()

    threading.Thread(target=loop, daemon=True).start()
    return srv.getsockname()[1]


def serve_h2():
    """A TLS server that speaks only HTTP/2: any request gets 200 and "over h2" in two frames."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(f"{TMP}/good.pem", f"{TMP}/good.key")
    ctx.set_alpn_protocols(["h2"])
    srv = socket.create_server(("127.0.0.1", 0))

    def frame(kind, flags, stream, data=b""):
        return struct.pack(">I", len(data))[1:] + bytes([kind, flags]) + struct.pack(">I", stream) + data

    def handle(c):
        with ctx.wrap_socket(c, server_side=True) as t:
            r = t.makefile("rb")
            assert r.read(24) == b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n"
            t.sendall(frame(4, 0, 0))
            while head := r.read(9):
                size, kind, stream = int.from_bytes(head[:3]), head[3], int.from_bytes(head[5:])
                r.read(size)
                if kind == 1:  # HEADERS; 0x88 is ":status: 200" in HPACK
                    t.sendall(frame(1, 4, stream, b"\x88") + frame(0, 0, stream, b"over ") + frame(0, 1, stream, b"h2"))

    def quietly(c):
        try:
            handle(c)
        except OSError:
            pass

    threading.Thread(target=lambda: [threading.Thread(target=quietly, args=(srv.accept()[0],), daemon=True).start()
                                     for _ in iter(int, 1)], daemon=True).start()
    return srv.getsockname()[1]


def dns_name(n):
    return b"".join(bytes([len(x)]) + x.encode() for x in n.split(".") if x) + b"\0"


TYPES = {1: "A", 28: "AAAA", 5: "CNAME", 15: "MX", 2: "NS", 16: "TXT", 33: "SRV", 12: "PTR"}
ZONE = {
    ("x.test", "A"): [(1, socket.inet_aton("10.0.0.1")), (1, socket.inet_aton("10.0.0.2"))],
    ("x.test", "AAAA"): [(28, socket.inet_pton(socket.AF_INET6, "2001:db8::1"))],
    ("x.test", "MX"): [(15, struct.pack(">H", 20) + dns_name("b.x.test")), (15, struct.pack(">H", 10) + dns_name("a.x.test"))],
    ("x.test", "NS"): [(2, dns_name("ns1.x.test"))],
    ("x.test", "TXT"): [(16, b"\x0bv=spf1 -all")],
    ("_s._tcp.x.test", "SRV"): [(33, struct.pack(">HHH", 1, 2, 443) + dns_name("s.x.test"))],
    ("1.0.0.10.in-addr.arpa", "PTR"): [(12, dns_name("x.test"))],
    ("big.test", "TXT"): [(16, b"\xc8" + b"y" * 200)] * 10,
    ("medium.test", "TXT"): [(16, b"\xc8" + b"m" * 200)] * 4,  # over 512 bytes, under 1232
    ("lossy.test", "A"): [(1, socket.inet_aton("10.0.0.3"))],
    ("empty.test", "A"): [],
}


LOST = set()


def dns_answer(q, tcp):
    labels, at = [], 12
    while q[at]:
        labels.append(q[at + 1:at + 1 + q[at]].decode())
        at += 1 + q[at]
    name, typ = ".".join(labels).lower(), TYPES.get(struct.unpack(">H", q[at + 1:at + 3])[0], "?")
    question = q[12:at + 5]

    def reply(flags, records):
        out = q[:2] + struct.pack(">HHHHH", flags, 1, len(records), 0, 0) + question
        for rtype, data, *owner in records:
            out += (owner[0] if owner else b"\xc0\x0c") + struct.pack(">HHIH", rtype, 1, 60, len(data)) + data
        return out

    if name == "silent.test" or name == "medium.test" and tcp:
        return None
    if name == "lossy.test" and name not in LOST:  # the network drops the first question
        LOST.add(name)
        return None
    if name == "fail.test":
        return reply(0x8182, [])
    if name == "alias.test" and typ in ("A", "CNAME"):
        return reply(0x8180, [(5, dns_name("x.test")), (1, socket.inet_aton("10.0.0.1"), dns_name("x.test"))][:2 if typ == "A" else 1])
    if (name, typ) in ZONE:
        out = reply(0x8180, ZONE[name, typ])
        room = struct.unpack(">H", q[at + 8:at + 10])[0] if q[10:12] == b"\0\1" else 512  # EDNS0
        return out if tcp or len(out) <= room else reply(0x8380, [])
    return reply(0x8180 if any(n == name for n, _ in ZONE) else 0x8183, [])


def serve_dns(port=0, host="127.0.0.1"):
    while True:  # until one port is free for both
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind((host, port))
        try:
            tcp = socket.create_server((host, udp.getsockname()[1]))
            break
        except OSError:
            udp.close()
    port = udp.getsockname()[1]

    def udp_loop():
        while True:
            q, peer = udp.recvfrom(4096)
            a = dns_answer(q, False)
            if a:
                udp.sendto(b"\xff\xff" + a[2:], peer)  # a forged reply first: the wrong ID
                udp.sendto(a, peer)

    def tcp_loop():
        while True:
            c, _ = tcp.accept()
            q = c.recv(4096)
            a = dns_answer(q[2:], True)
            if a:
                c.sendall(struct.pack(">H", len(a)) + a)
            c.close()

    for f in (udp_loop, tcp_loop):
        threading.Thread(target=f, daemon=True).start()
    return port


class Kube(http.server.BaseHTTPRequestHandler):
    token = "secret-token"
    mode = "ok"
    requests = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        Kube.requests.append(self.path)
        if Kube.mode == "deny" or self.headers.get("Authorization") != f"Bearer {Kube.token}":
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        def node(name, *addrs):
            return {"metadata": {"name": name, "labels": {"a": "b"}},
                    "status": {"addresses": [{"type": t, "address": a} for t, a in addrs], "images": [{"names": ["é"]}]}}

        if "continue=" not in self.path:
            page = {"metadata": {"continue": "a/b+c="}, "items": [
                node("n1", ("Hostname", "n1"), ("InternalIP", "fd00::1"), ("InternalIP", "127.0.0.1")),
                node("self", ("InternalIP", "127.0.0.9"))]}
        else:
            page = {"metadata": {}, "items": [node("n2", ("InternalIP", "127.0.0.2")), node("n3", ("ExternalIP", "1.1.1.1"))]}
        body = json.dumps(page).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ---- helpers ------------------------------------------------------------------------------------


def run(*args, env=None, timeout=20):
    p = subprocess.run([BIN, *args], capture_output=True, text=True, env={**ENV, **(env or {})}, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def check(target, want_up=True, pattern="", timeout="5s", more=()):
    code, out, err = run("--retry-count", "0", "--timeout", timeout, "--url", target, *more)
    assert code == (0 if want_up else 1), f"{target}: exit {code}: {out}{err}"
    assert re.search(pattern, out), f"{target}: {pattern!r} not in {out!r}"
    return out


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


class Exporter:
    """A running exporter (or --metrics) process."""

    def __init__(self, *args, env=None, mode="--exporter"):
        self.port = free_port()
        self.p = subprocess.Popen([BIN, mode, "--metrics-port", str(self.port), *args], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, env={**ENV, **(env or {})})

    def get(self, path="/metrics", **headers):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers)
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.read().decode()

    def wait(self, pattern, gone=False, seconds=8):
        """Waits until /metrics matches (or, with gone, no longer does); returns it."""
        end, text = time.time() + seconds, ""
        while time.time() < end:
            try:
                text = self.get()
                if bool(re.search(pattern, text, re.M)) != gone:
                    return text
            except (urllib.error.URLError, ConnectionError):
                assert self.p.poll() is None, f"exited early: {self.p.communicate()}"
            time.sleep(0.05)
        raise AssertionError(f"{'still there' if gone else 'never appeared'}: {pattern}\n{text}")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.p.poll() is None:
            self.p.terminate()
        try:
            self.out, self.err = self.p.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            self.p.kill()
            raise AssertionError("did not stop within 8s of SIGTERM")
        if exc[0]:
            print(self.err, file=sys.stderr)
        else:
            assert self.p.returncode == 0, f"exit {self.p.returncode}: {self.err}"


def value(text, series):
    m = re.search("^" + re.escape(series) + r" (\S+)$", text, re.M)
    assert m, f"no series {series} in\n{text}"
    return float(m[1])


def write(name, text):
    with open(f"{TMP}/{name}", "w") as f:
        f.write(text)
    return f"{TMP}/{name}"


# ---- cases --------------------------------------------------------------------------------------


def test_cli():
    code, out, err = run()
    assert code == 2 and out == "" and "Usage:" in err
    code, _, err = run("--help")
    assert code == 0 and "-discover-exclude-self" in err
    for args, want in [
        (["--nope"], "flag provided but not defined: -nope"),
        (["--workers", "x"], 'invalid value "x" for flag -workers: parse error'),
        (["--url"], "flag needs an argument: -url"),
        (["--json=x"], 'invalid boolean value "x" for -json: parse error'),
        (["--url", "ftp://x"], "unsupported protocol"),
        (["--url", "a:1,a:1"], "listed twice"),
        (["--url", "a:1", "--timeout", "0s"], "must be positive"),
        (["--url", "a:1", "--timeout", "soon"], 'invalid timeout "soon"'),
        (["--url", "a:1", "--log-level", "loud"], 'invalid log level "loud"'),
        (["--url", "a:1", "--log-format", "xml"], 'invalid log format "xml"'),
        (["--config", "/nonexistent.yaml"], "/nonexistent.yaml"),
        (["--file", "/nonexistent.txt"], "/nonexistent.txt"),
        (["--exporter", "--discover-nodes", "tcp:0"], "invalid port"),
        (["--exporter", "--url", "a:1", "--reload-interval=-1s"], 'invalid reload interval "-1s"'),
        (["--url", "a:1", "--retry-delay=-1s"], 'invalid retry delay "-1s"'),
    ]:
        code, out, err = run(*args)
        assert code == 2 and want in err, f"{args}: exit {code}, {err}"
    code, out, _ = run("--version")
    assert code == 0 and out.startswith("Version: ")
    # Flags are read up to the first argument that is not one, in every spelling.
    for args in (["-url", f"127.0.0.1:{TCP}"], [f"--url=127.0.0.1:{TCP}"], ["-json=false", "--url", f"127.0.0.1:{TCP}", "x", "--nope"]):
        assert run(*args)[0] == 0, args
    code, _, err = run("--url", f"127.0.0.1:{TCP}", "--circuit-threshold", "3")
    assert code == 0 and "deprecated" in err


def test_discovery_flags():
    code, _, err = run("--url", "a:1", "--discover-nodes", "icmp")
    assert code == 2 and "--discover-nodes needs --exporter" in err, err
    code, _, err = run("--exporter", "--discover-nodes", "icmp", "--discover-exclude-self")
    assert code == 2 and "$NODE_NAME" in err, err


def test_hetzner_targets():
    def server(name, v4=None, v6=None, private=None):
        return {"name": name, "location": {"name": "fsn1"}, "private_net": [{"network": 1, "ip": private}] if private else [],
                "public_net": {"ipv4": v4 and {"ip": v4}, "ipv6": v6 and {"ip": v6}}}

    projects = {"one": [[server("web", "127.0.0.1", "2001:db8:1::/64", "10.0.0.2")], [server("v6", None, "2001:db8:2::/64")]],
                "two": [[server("db", None, None, "10.0.0.2")]], "empty": [[]]}

    class Api(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            pages = projects.get(self.headers["Authorization"].removeprefix("Bearer "))
            page = int(re.search(r"[?&]page=(\d+)", self.path)[1])
            reply = pages and {"servers": pages[page - 1], "meta": {"pagination": {"next_page": page + 1 if page < len(pages) else None}}}
            self.send_response(200 if pages else 401)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

    env = {**os.environ, "HCLOUD_ENDPOINT": f"http://127.0.0.1:{serve_http(handler=Api)}"}
    script, out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../contrib/vm/hetzner-targets.py"), f"{TMP}/hetzner.targets"

    def update(token, *args):
        p = subprocess.run([sys.executable, script, *args, out], capture_output=True, text=True, env={**env, "HCLOUD_TOKEN": token})
        with open(out) as f:
            return p.returncode, [line for line in f.read().splitlines() if line[0] != "#"], p.stderr

    web, v6 = '{vm="web", location="fsn1"}', '{vm="v6", location="fsn1"}'
    want = [f"icmp://127.0.0.1 {web}", f"icmp://2001:db8:2::1 {v6}", f"tcp://127.0.0.1:{TCP} {web}", f"tcp://[2001:db8:2::1]:{TCP} {v6}"]
    code, got, err = update("one two", "--tcp", str(TCP))
    assert code == 0 and got == want and "skipped db: no public address" in err, (code, got, err)
    # urlchecker takes the file as it is.
    with Exporter("--file", out) as e:
        e.wait(rf'^urlchecker_target_info{{location="fsn1",protocol="tcp",target="127.0.0.1:{TCP}",vm="web"}} 1$')
    # A bad token, also next to a good one, and an empty project keep the old file.
    for token in ("bad", "one bad", "empty"):
        code, got, err = update(token)
        assert code == 1 and got == want and "keeping the old file" in err, (token, code, got, err)
    code, got, err = update("one two", "--private")
    assert code == 0 and got == [f"icmp://10.0.0.2 {web}"] and "skipped db: 10.0.0.2 is already used by web" in err, (code, got, err)


def test_tcp_udp():
    check(f"127.0.0.1:{TCP}", pattern=rf"^🟢 \[\+\] \[tcp\]  127\.0\.0\.1:{TCP} \(0\.\d\d\ds\)\n$")
    check(f"tcp://localhost:{TCP}")
    check(f"udp://127.0.0.1:{TCP}", pattern=r"\[udp\]")
    check(f"127.0.0.1:{free_port()}", False, r"^😿 \[-\] \[tcp\] .*connection refused")
    check("no-such-host.invalid:80", False, "no such host|name resolution")
    check(f"127.0.0.1:{TCP} ip=6", False, "")


def test_output():
    f = write("out.txt", f"127.0.0.1:{TCP}\n[group:web]\nlocalhost:{TCP}\n127.0.0.1:1\n[group:db]\nudp://127.0.0.1:{TCP}\n")
    code, out, _ = run("--retry-count", "0", "--file", f)
    lines = out.splitlines()
    assert code == 1 and [x.split()[0] for x in lines[:4]] == ["🟢", "🟢", "😿", "🟢"], out
    assert out.endswith("\n=== Group Health Summary ===\n🔴 Group 'web': 1/2 URLs healthy\n🟢 Group 'db': 1/1 URLs healthy\n"), out
    code, out, _ = run("--retry-count", "0", "--json", "--file", f)
    first = json.loads(out.splitlines()[0])
    assert list(first) == ["address", "port", "state", "response_time_seconds"] and first["state"] == "Success", first
    nested = json.loads(out.split("=== Nested Group Structure ===\n")[1])
    assert list(nested) == ["groups", "ungrouped_urls", "summary"]
    assert nested["summary"] == {"total_groups": 2, "healthy_groups": 1, "unhealthy_groups": 1,
                                 "total_urls": 4, "healthy_urls": 3, "unhealthy_urls": 1}
    web = nested["groups"][0]
    assert (web["group_name"], web["is_healthy"], web["total_urls"], web["healthy_urls"]) == ("web", False, 2, 1)
    assert web["urls"][1]["state"] == "Failed" and web["urls"][1]["group"] == "web"


def test_many_targets():
    # Every result belongs to its own target, in order.
    last = 51 if sys.platform == "linux" else 2  # only Linux answers on all of 127/8
    anywhere = socket.create_server(("", 0), backlog=128)
    port = anywhere.getsockname()[1]
    urls = [f"127.0.0.{i}:{port}" for i in range(1, last)] + [f"127.0.0.1:{p}" for p in {free_port() for _ in range(29)} - {port}]
    code, out, _ = run("--retry-count", "0", "--json", "--url", ",".join(urls))
    got = [json.loads(line) for line in out.splitlines()[:len(urls)] if line.startswith("{")]
    assert code == 1 and [f"{r['address']}:{r['port']}" for r in got] == urls, out
    assert all((r["state"] == "Success") == (r["port"] == str(port)) for r in got), out
    anywhere.close()


def test_interrupt():
    p = subprocess.Popen([BIN, "--url", f"127.0.0.1:{TCP},http://127.0.0.1:{HTTP}/slow"], stdout=subprocess.PIPE, text=True)
    time.sleep(0.7)
    start = time.time()
    p.send_signal(signal.SIGINT)
    out, _ = p.communicate(timeout=10)
    assert p.returncode == 1 and "🟢" in out and "😿" in out and time.time() - start < 1.5, (p.returncode, out)


def test_retries():
    start = time.time()
    code, _, _ = run("--url", "127.0.0.1:1", "--retry-count", "2", "--retry-delay", "200ms")
    took = time.time() - start
    assert code == 1 and 0.5 < took < 2, took  # 200ms + 400ms, ±10%


def test_config():
    y = write("c.yaml", f"urls: ['127.0.0.1:{TCP}']\nport: 1\nretry_count: 0\njson_output: true\ngroups:\n  g:\n    urls: ['localhost:{TCP}']\n")
    code, out, _ = run("--config", y)
    assert code == 0 and '"group":"g"' in out, out
    code, out, _ = run("--config", y, "--json=false", "--url", "127.0.0.1")  # the flag wins; the port is the file's
    assert code == 1 and "127.0.0.1:1 " in out and "{" not in out, out
    j = write("c.json", json.dumps({"urls": [f"127.0.0.1:{TCP}"], "retry_count": 0, "circuit_breaker_threshold": 3}))
    code, _, err = run("--config", j)
    assert code == 0 and "circuit_breaker_threshold" in err
    for name, text in [("d.json", f'{{"URLs": ["127.0.0.1:{TCP}"], "Retry_Count": 0}}'), ("d.yaml", f"urls: ['127.0.0.1:{TCP}']\nmetrics_port: 9_091\n")]:
        assert run("--config", write(name, text))[0] == 0, name


def test_http():
    base = f"http://127.0.0.1:{HTTP}"
    check(f"{base}/ok status=200", pattern=rf"^🟢 \[\+\] \[http\]  {base}/ok \(0\.\d+s\) HTTP 200\n$")
    check(f'{base}/ok body="\\"database\\":\\s*\\"ok\\""')
    check(f"{base}/ok body=nope", False, "body does not match")
    check(f"{base}/500", False, "status 500, want 200-399")
    check(f"{base}/500 status=5xx")
    check(f"{base}/redirect status=200", pattern="HTTP 200")
    check(f"{base}/redirect status=302 follow=false", pattern="HTTP 302")
    check(f"{base}/loop", False, "stopped after 10 redirects")
    check(f"{base}/badredirect", False, "")
    check(f"{base}/noloc status=302", pattern="HTTP 302")
    check(f"{base}/big body=needle")
    check(f"{base}/big body=tail", False, "first 1048576 bytes")
    check(f'{base}/chunked body="^hello world$"')
    check(f"{base}/truncated", False, "read body: .*unexpected EOF")
    check(f'{base}/untilclose body="^old server$"')
    check(f"{base}/junk", False, "malformed HTTP")
    check(f"{base}/continue body=ok")
    check(f"{base}/slow", False, "(?i)timeout|deadline", timeout="500ms")
    start = time.time()
    check(f"{base}/drip", False, "(?i)timeout|deadline", timeout="700ms")
    assert time.time() - start < 2, "a dripping server held the check past its timeout"
    Site.seen.clear()
    check(f"{base}/ok method=head host=api.test")
    assert Site.seen == [("HEAD", "/ok", "api.test", "urlchecker")], Site.seen
    Site.seen.clear()
    check(f"{base}/redirect?a=1 method=post")
    assert Site.seen == [("POST", "/redirect?a=1", f"127.0.0.1:{HTTP}", "urlchecker"), ("GET", "/ok", f"127.0.0.1:{HTTP}", "urlchecker")], Site.seen


def test_http_forgiving():
    ok = b"Content-Length: 2\r\n\r\nok"
    for name, reply in {
        "no reason": b"HTTP/1.1 200\r\n" + ok,
        "bare LF": b"HTTP/1.1 200 OK\nContent-Length: 2\n\nok",
        "both lengths": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 9\r\n\r\n2\r\nok\r\n0\r\n\r\n",
        "same length twice": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n" + ok,
        "odd header name": b"HTTP/1.1 200 OK\r\nBad Name: x\r\n" + ok,
        "200 KB of headers": b"HTTP/1.1 200 OK\r\n" + b"X: " + b"y" * 200_000 + b"\r\n" + ok,
        "empty Location": b"HTTP/1.1 302 Found\r\nLocation:\r\n" + ok,
    }.items():
        out = check(f'http://127.0.0.1:{serve_raw(reply)}/ body="^ok$"')
        assert "HTTP" in out, name
    to = f"http://127.0.0.1:{HTTP}/a b".encode()
    check(f"http://127.0.0.1:{serve_raw(b'HTTP/1.1 302 F' + bytes([13, 10]) + b'Location: ' + to + bytes([13, 10, 13, 10]))}/ status=404", pattern="HTTP 404")
    for reply in (b"HTTP/1.1 2x0 OK\r\n" + ok, b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n" + ok, b"HTTP/1.1 200 OK\r\nContent-Length: +2\r\n\r\nok",
                  b"HTTP/1.1 200 OK\r\nContent-Length: 99999999999999999999\r\n\r\nok", b"\n\n\n", b"HTTP/1.1\r\n\r\n"):
        check(f"http://127.0.0.1:{serve_raw(reply)}/", False)


def test_http_as_written():
    base = f"http://127.0.0.1:{HTTP}"
    for method in ("post", "put", "patch"):
        check(f"{base}/needslength method={method}")
    for path in ("/a[1]", "/ok?a=100%", "/ok?q=a|b^c"):
        Site.seen.clear()
        check(f"{base}{path} status=200-404", pattern=re.escape(f"{base}{path} "))
        assert Site.seen[0][1] == path, Site.seen
    check(f'{base}/ok body="{{\\"database\\""')
    check(f'{base}/ok body="\\Q{{\\"database\\"\\E"')
    check(f'{base}/ok body="[{{}}]\\S{{3,}}"')


def test_https():
    check(f"https://localhost:{TLS['good']}/ok", pattern="HTTP 200")
    check(f"https://127.0.0.1:{TLS['good']}/ok")
    check(f"https://localhost:{TLS['tls12']}/ok")
    check(f"https://localhost:{TLS['tls13']}/ok")
    for name, why in [("expired", "expired"), ("wrong", "(?i)hostname|not localhost|valid for"), ("self", "(?i)self.signed|unknown authority"), ("client", "(?i)purpose|incompatible")]:
        check(f"https://localhost:{TLS[name]}/ok", False, why)
        check(f"https://localhost:{TLS[name]}/ok insecure=true", pattern="HTTP 200")
    check(f"https://localhost:{TLS['sha1']}/ok", False, "(?i)insecure algorithm")
    if sys.platform == "linux":
        os.makedirs(f"{TMP}/cadir", exist_ok=True)
        shutil.copy(f"{TMP}/ca.pem", f"{TMP}/cadir/")
        code, out, _ = run("--url", f"https://localhost:{TLS['good']}/ok", env={"SSL_CERT_FILE": "", "SSL_CERT_DIR": f"/nonexistent:{TMP}/cadir"})
        assert code == 0, out
    # The expiry is exported even when the check fails for it.
    urls = {n: f"https://localhost:{TLS[n]}/ok" for n in ("good", "expired")}
    with Exporter("--url", ",".join(urls.values())) as e:
        text = e.wait(rf'^urlchecker_current_status{{protocol="https",url="{urls["expired"]}"}} 0$')
        text = e.wait(rf'^urlchecker_current_status{{protocol="https",url="{urls["good"]}"}} 1$')
        for name, url in urls.items():
            end = subprocess.run(["openssl", "x509", "-enddate", "-noout", "-in", f"{TMP}/{name}.pem"], capture_output=True, text=True).stdout
            assert value(text, f'urlchecker_tls_cert_expiry_timestamp_seconds{{url="{url}"}}') == ssl.cert_time_to_seconds(end.strip().split("=")[1])
    check(f"https://127.0.0.1:{HTTP}/ok", False, "tls|TLS|HTTP response to HTTPS")
    # A certificate problem must not leak the request.
    Site.seen.clear()
    check(f"https://localhost:{TLS['wrong']}/ok", False)
    assert Site.seen == [], Site.seen


def test_http2():
    with Exporter("--url", f'https://localhost:{H2}/ body="^over h2$"', "--check-interval", "300ms") as e:
        text = e.wait(r"^urlchecker_http_status_code{.*} 200$")
        assert value(text, f'urlchecker_http_version{{url="https://localhost:{H2}/"}}') == 2
        assert value(text, f'urlchecker_current_status{{protocol="https",url="https://localhost:{H2}/"}}') == 1


def test_system_roots():
    if sys.platform == "linux" and not os.path.exists("/etc/ssl/certs/ca-certificates.crt"):
        return "skipped: this machine has no root certificates"
    # The machine's own roots load, and do not vouch for the test CA.
    code, out, _ = run("--retry-count", "0", "--url", f"https://localhost:{TLS['good']}/ok", env={"SSL_CERT_FILE": ""})
    assert code == 1 and re.search("(?i)unknown authority|not trusted|issuer", out), out


def test_dns():
    s = f"dns://127.0.0.1:{DNS}"
    for target, answers in [
        (f"{s}/x.test", r"\[10\.0\.0\.1 10\.0\.0\.2\]"),
        (f"{s}/x.test type=AAAA", r"\[2001:db8::1\]"),
        (f"{s}/x.test type=mx", r"\[10 a\.x\.test\. 20 b\.x\.test\.\]"),
        (f"{s}/x.test type=NS", r"\[ns1\.x\.test\.\]"),
        (f"{s}/x.test type=TXT expect=spf1", r"\[v=spf1 -all\]"),
        (f"{s}/_s._tcp.x.test type=SRV", r"\[1 2 443 s\.x\.test\.\]"),
        (f"{s}/10.0.0.1 type=PTR", r"\[x\.test\.\]"),
        (f"{s}/alias.test type=CNAME", r"\[x\.test\.\]"),
        (f"{s}/alias.test", r"\[10\.0\.0\.1\]"),
        (f"{s}/medium.test type=TXT", r"\[m{200}( m{200}){3}\]"),  # no TCP here
        (f"{s}/big.test type=TXT", r"\[y{200}( y{200}){9}\]"),  # truncated over UDP, so asked over TCP
    ]:
        check(target, pattern=answers)
    check(f"{s}/x.test expect=^192", False, "no A answer matches")
    check(f"{s}/nope.test", False, "no such host")
    check(f"{s}/fail.test", False, "server misbehaving")
    check(f"{s}/empty.test", False, "no such host|no A records")
    start = time.time()
    check(f"{s}/silent.test", False, "i/o timeout", timeout="700ms")
    assert time.time() - start < 2.5
    check("dns:///localhost", pattern=r"\[127\.0\.0\.1\]")


def test_exporter():
    up, down = f"127.0.0.1:{TCP}", f"127.0.0.1:{free_port()}"
    f = write("t.txt", f'[group:g]\n{up} {{team="a\\"b"}}\n{down}\n')
    with Exporter("--file", f, "--check-interval", "300ms", "--reload-interval", "200ms") as e:
        text = e.wait(rf'^urlchecker_failed_checks{{protocol="tcp",url="{down}"}} [2-9]')
        assert value(text, f'urlchecker_current_status{{protocol="tcp",url="{up}"}}') == 1
        assert value(text, f'urlchecker_current_status{{protocol="tcp",url="{down}"}}') == 0
        assert value(text, 'urlchecker_group_health{group="g"}') == 0
        assert value(text, 'urlchecker_group_total_urls{group="g"}') == 2
        assert value(text, 'urlchecker_group_healthy_urls{group="g"}') == 1
        assert value(text, f'urlchecker_target_info{{protocol="tcp",target="{up}",team="a\\"b"}}') == 1
        assert value(text, "urlchecker_config_last_reload_successful") == 1
        n = value(text, f'urlchecker_response_time_seconds_count{{protocol="tcp",url="{up}"}}')
        assert value(text, f'urlchecker_response_time_seconds_bucket{{protocol="tcp",url="{up}",le="+Inf"}}') == n
        try:
            e.get("/nope")
            raise AssertionError("/nope did not answer 404")
        except urllib.error.HTTPError as err:
            assert err.code == 404
        req = urllib.request.Request(f"http://127.0.0.1:{e.port}/metrics", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert r.headers["Content-Encoding"] == "gzip" and b"urlchecker_target_info" in gzip.decompress(r.read())
        assert e.get("/healthz") == "ok\n" and e.get("/readyz") == "ok\n" and "<h1>urlchecker</h1>" in e.get("/")
        om = e.get(Accept="application/openmetrics-text;version=1.0.0")
        assert om.endswith("# EOF\n") and 'le="1.0"' in om and "# TYPE urlchecker_discovery_errors counter" in om

        # A broken file keeps the targets; fixing it applies the change and drops the old series.
        write("t.txt", "ftp://broken\n")
        text = e.wait(r"^urlchecker_config_last_reload_successful 0$")
        assert f'url="{up}"' in text
        write("t.txt", f"[group:h]\n{up}\n")
        text = e.wait(rf'url="{down}"', gone=True)
        e.wait(r'group="g"', gone=True)
        text = e.wait(r'^urlchecker_group_health{group="h"} 1$')
        assert value(text, "urlchecker_config_last_reload_successful") == 1
        assert f'urlchecker_target_info{{protocol="tcp",target="{up}"}} 1' in text


def test_sighup():
    f = write("h.txt", f"127.0.0.1:{TCP}\n")
    with Exporter("--file", f, "--check-interval", "10m", "--reload-interval", "0") as e:
        e.wait(r"^urlchecker_total_checks{")
        write("h.txt", f"127.0.0.1:{TCP}\n127.0.0.1:1\n")
        e.p.send_signal(signal.SIGHUP)
        e.wait(r'^urlchecker_current_status{protocol="tcp",url="127.0.0.1:1"} 0$')  # at once, not in 10 minutes
    assert "SIGHUP" in e.err


def test_exporter_details():
    http_url, dns = f"http://127.0.0.1:{HTTP}/redirect", f"dns://127.0.0.1:{DNS}/x.test"
    with Exporter("--url", f"{http_url},{dns}", "--check-interval", "300ms", "--log-format", "json") as e:
        text = e.wait(rf'^urlchecker_dns_answers{{url="{dns}"}} 2$')
        text = e.wait(r"^urlchecker_http_status_code{.*} 200$")
        assert value(text, f'urlchecker_http_version{{url="{http_url}"}}') == 1.1
        assert value(text, f'urlchecker_http_redirects{{url="{http_url}"}}') == 1
        for phase in ("dns", "connect", "tls", "processing", "transfer"):
            took = value(text, f'urlchecker_http_phase_duration_seconds{{phase="{phase}",url="{http_url}"}}')
            assert (took == 0) == (phase in ("dns", "tls")), (phase, took)
    assert all(json.loads(line)["level"] for line in e.err.splitlines())


def test_slow_target_does_not_block():
    # More hanging targets than workers: /metrics and shutdown must stay quick.
    urls = ",".join(f"http://127.0.0.1:{HTTP}/slow?{i}" for i in range(8))
    with Exporter("--url", urls, "--workers", "2", "--check-interval", "200ms") as e:
        time.sleep(0.5)
        start = time.time()
        e.get()
        assert time.time() - start < 0.5
        start = time.time()
        e.p.terminate()
        e.p.wait(8)
        assert time.time() - start < 2, "shutdown waited for the checks"


def test_metrics_mode():
    with Exporter("--url", f"127.0.0.1:{TCP},127.0.0.1:1", "--check-interval", "300ms", "--retry-count", "1", "--retry-delay", "10ms", mode="--metrics") as e:
        text = e.wait(r'^urlchecker_retry_attempts_total{protocol="tcp",url="127.0.0.1:1"} [2-9]')
        assert value(text, f'urlchecker_current_status{{protocol="tcp",url="127.0.0.1:{TCP}"}}') == 1
        # The wait before the retry counts for the whole check, not for the response.
        took = [value(text, f'urlchecker_{name}_seconds_sum{{protocol="tcp",url="127.0.0.1:1"}}') for name in ("response_time", "check_duration")]
        assert took[0] < took[1], took
    assert e.out.count("😿") >= 2
    # A slow target does not hold back the others.
    start = time.time()
    with Exporter("--url", f"127.0.0.1:{TCP},http://127.0.0.1:{HTTP}/slow", mode="--metrics") as e:
        e.wait(rf'^urlchecker_current_status{{protocol="tcp",url="127.0.0.1:{TCP}"}} 1$')
        assert time.time() - start < 2


def test_stalled_client():
    with Exporter("--url", f"127.0.0.1:{TCP}") as e:
        e.wait("urlchecker_total_checks")
        with socket.create_connection(("127.0.0.1", e.port)) as c:
            c.sendall(b"GET /metrics HT")
            c.settimeout(14)
            start = time.time()
            c.recv(1000)
            assert 8 < time.time() - start < 13


def test_port_in_use():
    code, _, err = run("--exporter", "--url", f"127.0.0.1:{TCP}", "--metrics-port", str(BUSY))
    assert code == 2 and "metrics server failed" in err, (code, err)


def test_icmp():
    if not ROOT_LINUX:
        return "skipped: needs root on Linux"
    check("icmp://127.0.0.1", pattern=r"^🟢 \[\+\] \[icmp\]  127\.0\.0\.1 ")
    check("icmp://::1")
    check("icmp://localhost ip=4 size=1400 df=true")
    check("icmp://192.0.2.1", False, "", timeout="300ms")
    with Exporter("--url", 'icmp://127.0.0.1 {n="1"},icmp://localhost,icmp://127.0.0.7 size=56,icmp://192.0.2.1,icmp://nope.invalid', "--ping-interval", "100ms") as e:
        text = e.wait(r'^urlchecker_icmp_response_duration_seconds_count{host="127.0.0.7",ip="127.0.0.7"} [5-9]')
        for host in ("127.0.0.1", "localhost"):
            sent = value(text, f'urlchecker_icmp_requests_total{{host="{host}",ip="127.0.0.1"}}')
            got = value(text, f'urlchecker_icmp_response_duration_seconds_count{{host="{host}",ip="127.0.0.1"}}')
            assert sent - 1 <= got <= sent and got >= 3, (host, sent, got)
        assert value(text, 'urlchecker_icmp_response_duration_seconds_count{host="192.0.2.1",ip="192.0.2.1"}') == 0
        assert 'host="nope.invalid"' not in text
        assert 'urlchecker_icmp_response_duration_seconds_bucket{host="127.0.0.1",ip="127.0.0.1",le="5e-05"}' in text
        assert value(text, 'urlchecker_target_info{n="1",protocol="icmp",target="127.0.0.1"}') == 1
    assert "nope.invalid" in e.err


DISPOSABLE = ROOT_LINUX and (os.path.exists("/.dockerenv") or os.environ.get("CI"))


def test_resolver_files():
    if not DISPOSABLE:
        return "skipped: edits files in /etc, so only in a container or CI"
    files = {}
    for path in ("/etc/hosts", "/etc/resolv.conf"):
        with open(path) as f:
            files[path] = f.read()
    try:
        with open("/etc/resolv.conf", "w") as f:
            f.write("nameserver 127.0.0.1\noptions timeout:1 attempts:3\n")
        check(f"dns://127.0.0.1:{DNS}/lossy.test", pattern=r"\[10\.0\.0\.3\]")
        with open("/etc/hosts", "w") as f:
            f.write(files["/etc/hosts"] + "\n127.0.0.1 one.test h_u.a.test deep.one.test\n")
        check(f"https://one.test:{TLS['wild']}/ok")
        check(f"https://h_u.a.test:{TLS['wild']}/ok")
        check(f"https://deep.one.test:{TLS['wild']}/ok", False, "(?i)hostname|valid for")
    finally:
        for path, text in files.items():
            with open(path, "w") as f:
                f.write(text)


def test_own_address_change():
    """The host gets another address, as after a DHCP renewal: pings must go on."""
    def sh(cmd):
        return subprocess.run(cmd, shell=True, capture_output=True, text=True)

    if not DISPOSABLE or sh("ip netns add uc-e2e").returncode:
        return "skipped: needs root and network namespaces"
    ns = "ip netns exec uc-e2e"
    try:
        setup = sh(f"ip link add uc0 type veth peer name uc1 netns uc-e2e && ip addr add 10.77.0.2/24 dev uc0 && ip link set uc0 up"
                   f" && {ns} ip addr add 10.77.0.1/24 dev uc1 && {ns} ip link set uc1 up && {ns} ip link set lo up")
        assert setup.returncode == 0, setup.stderr
        out = sh(f"{ns} {BIN} --retry-count 0 --url 'icmp://10.77.0.2 size=1600 df=true'").stdout
        assert "too long" in out, out  # refused by the kernel, so the option is set
        out = sh(f"{ns} {BIN} --retry-count 0 --url 'icmp://10.77.0.2 size=1600'").stdout
        assert "🟢" in out, out
        p = subprocess.Popen(f"exec {ns} {BIN} --exporter --metrics-port 9099 --ping-interval 100ms --url icmp://10.77.0.2", shell=True)
        try:
            def replies(host):
                with urllib.request.urlopen(f"http://{host}:9099/metrics", timeout=3) as r:
                    return value(r.read().decode(), 'urlchecker_icmp_response_duration_seconds_count{host="10.77.0.2",ip="10.77.0.2"}')

            time.sleep(1)
            before = replies("10.77.0.1")
            assert before >= 5
            sh(f"{ns} ip addr del 10.77.0.1/24 dev uc1; {ns} ip addr add 10.77.0.3/24 dev uc1")
            time.sleep(2)
            assert replies("10.77.0.3") > before + 5, (before, replies("10.77.0.3"))
        finally:
            p.terminate()
            p.wait(8)
    finally:
        sh("ip netns del uc-e2e; ip link del uc0")


def test_icmp_address_change():
    if not DISPOSABLE:
        return "skipped: edits /etc/hosts, so only in a container or CI"
    with open("/etc/hosts") as f:
        before = f.read()

    def point_to(ip):
        with open("/etc/hosts", "w") as f:  # in place: a container's hosts file is a mount
            f.write(f"{before}\n{ip} moving.test\n")

    try:
        point_to("127.0.0.3")
        with Exporter("--url", "icmp://moving.test", "--ping-interval", "50ms", "--resolve-interval", "200ms") as e:
            e.wait(r'^urlchecker_icmp_requests_total{host="moving.test",ip="127.0.0.3"} [2-9]')
            point_to("127.0.0.4")
            e.wait(r'^urlchecker_icmp_response_duration_seconds_count{host="moving.test",ip="127.0.0.4"} [2-9]')
            assert "127.0.0.3" not in e.get()
    finally:
        with open("/etc/hosts", "w") as f:
            f.write(before)


def test_unprivileged_icmp():
    if not ROOT_LINUX:
        return "skipped: needs root on Linux"
    try:
        with open("/proc/sys/net/ipv4/ping_group_range") as f:
            lo, hi = map(int, f.read().split())
    except OSError:
        return "skipped: no ping_group_range"
    if not lo <= 65534 <= hi:
        return "skipped: ping_group_range excludes nogroup"
    # A copy: that user may not reach the build directory.
    os.chmod(TMP, 0o755)
    copy = shutil.copy(BIN, f"{TMP}/urlchecker")
    p = subprocess.run([copy, "--retry-count", "0", "--url", "icmp://127.0.0.1,icmp://::1"], capture_output=True, text=True,
                       user=65534, group=65534, extra_groups=[], timeout=20)
    assert p.returncode == 0, p.stdout + p.stderr


def test_discovery():
    if not ROOT_LINUX:
        return "skipped: needs root on Linux"
    sa = "/var/run/secrets/kubernetes.io/serviceaccount"
    if os.path.exists(sa):
        return "skipped: this is a real pod"
    os.makedirs(sa)
    try:
        discovery_cases(sa)
    finally:
        shutil.rmtree(sa)


def discovery_cases(sa):
    with open(f"{TMP}/ca.pem") as src, open(f"{sa}/ca.crt", "w") as dst:
        dst.write(src.read())
    with open(f"{sa}/token", "w") as f:
        f.write(Kube.token + "\n")
    # The file and discovery name one target: the file's labels win while it lists it.
    both = write("both.txt", '127.0.0.2:%d {from="file"}\n' % TCP)
    env = {"KUBERNETES_SERVICE_HOST": "127.0.0.1", "KUBERNETES_SERVICE_PORT": str(KUBE), "NODE_NAME": "self"}
    with Exporter("--discover-nodes", f"icmp,tcp:{TCP}", "--discover-exclude-self", "--discovery-interval", "300ms", "--file", both, "--reload-interval", "200ms",
                  "--ping-interval", "100ms", "--check-interval", "300ms", env=env) as e:
        text = e.wait(r"^urlchecker_discovery_targets 4$")
        e.wait(rf'^urlchecker_current_status{{protocol="tcp",url="127.0.0.1:{TCP}"}} 1$')
        assert value(text, 'urlchecker_target_info{protocol="icmp",target="127.0.0.2",target_node="n2"}') == 1
        assert "127.0.0.9" not in text and "fd00" not in text
        assert value(text, f'urlchecker_target_info{{from="file",protocol="tcp",target="127.0.0.2:{TCP}"}}') == 1
        write("both.txt", f"127.0.0.1:{TCP}\n")
        e.wait(rf'^urlchecker_target_info{{protocol="tcp",target="127.0.0.2:{TCP}",target_node="n2"}} 1$')
        assert any(re.search(r"limit=500", p) and re.search(r"continue=a%2Fb%2Bc%3D", p) for p in Kube.requests), Kube.requests
        # The token rotates: the next list must read the new one, and a denied list keeps the targets.
        Kube.token = "rotated"
        text = e.wait(r"^urlchecker_discovery_errors_total [1-9]")
        assert value(text, "urlchecker_discovery_targets") == 4
        with open(f"{sa}/token", "w") as f:
            f.write("rotated")
        before = len(Kube.requests)
        time.sleep(1)
        assert any("continue" in p for p in Kube.requests[before:])
    assert "403" in e.err and "secret-token" not in e.err


if __name__ == "__main__":
    make_certs()
    listener = socket.create_server(("127.0.0.1", 0), backlog=128)
    TCP = listener.getsockname()[1]
    threading.Thread(target=lambda: [listener.accept()[0].close() for _ in iter(int, 1)], daemon=True).start()
    busy = socket.create_server(("::", 0), family=socket.AF_INET6, dualstack_ipv6=True)
    BUSY = busy.getsockname()[1]
    HTTP, DNS = serve_http(), serve_dns()
    TLS = {n: serve_http(n) for n in ("good", "expired", "wrong", "self", "client", "sha1", "wild")}
    TLS["tls12"] = serve_http("good", ssl.TLSVersion.TLSv1_2)
    TLS["tls13"] = serve_http("good", ssl.TLSVersion.TLSv1_3)
    H2 = serve_h2()
    KUBE = serve_http("good", handler=Kube)

    failed = 0
    for name, case in list(globals().items()):
        if name.startswith("test_") and ONLY in name:
            start = time.time()
            try:
                note = case() or "ok"
            except Exception as err:
                note, failed = f"FAILED: {type(err).__name__}: {str(err)[:1500]}", failed + 1
            print(f"{name[5:]:28} {time.time() - start:5.1f}s  {note}", flush=True)
    sys.exit(1 if failed else 0)
