#!/usr/bin/env python3
"""Peppermint Hippo Las Vegas lineup: STAGING ingest endpoint + staging preview.

Branch: staging (never deployed by the static hippo-lineup-preview site, which serves main).
Stdlib only.

  POST /api/lineup/snapshot   HMAC-signed snapshot push from the dancer app
  GET  /api/lineup/status     current snapshot summary (no photos)
  GET  /                      Las Vegas lineup preview; shows latest snapshot, or the 15 demo dancers if none
  GET  /healthz               health check
"""
import hashlib, hmac, html, json, mimetypes, os, posixpath, re, sys, threading, time
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import unquote, urlsplit

ROOT = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(ROOT, "index.html")
SECRET = os.environ.get("LINEUP_STAGING_SECRET", "")
STORE = os.environ.get("LINEUP_SNAPSHOT_FILE", "/tmp/hippo-lineup-staging-snapshot.json")
MAX_BODY = 1_000_000
MAX_SKEW = 300
MAX_DANCERS = 100
CLUB = "las-vegas"

_lock = threading.Lock()
_state = {"snapshot": None, "received_at": None}


def log(*a):
    sys.stderr.write("[staging] " + " ".join(str(x) for x in a) + "\n")
    sys.stderr.flush()


def load_store():
    try:
        with open(STORE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("snapshot"), dict):
            _state["snapshot"] = d["snapshot"]
            _state["received_at"] = d.get("received_at")
    except Exception:
        pass


def save_store():
    try:
        tmp = STORE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_state, f)
        os.replace(tmp, STORE)
    except Exception as e:
        log("persist skipped:", e)


# ---------------- validation ----------------
def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _iso_ok(s):
    if not isinstance(s, str) or not s.strip():
        return False
    try:
        datetime.fromisoformat(s.strip().replace("Z", "+00:00").replace("z", "+00:00"))
        return True
    except ValueError:
        return False


def validate(body):
    """Return (snapshot, None) or (None, message)."""
    if not isinstance(body, dict):
        return None, "Body must be a JSON object."
    if body.get("club") != CLUB:
        return None, 'Field "club" must be "las-vegas".'
    if not _iso_ok(body.get("updated_at")):
        return None, 'Field "updated_at" must be an ISO-8601 UTC timestamp string.'
    tci = body.get("total_checked_in")
    if not _is_int(tci) or tci < 0:
        return None, 'Field "total_checked_in" must be a non-negative integer.'
    dancers = body.get("dancers")
    if not isinstance(dancers, list):
        return None, 'Field "dancers" must be an array.'
    if len(dancers) > MAX_DANCERS:
        return None, 'Field "dancers" has too many entries.'
    clean = []
    for i, d in enumerate(dancers):
        if not isinstance(d, dict):
            return None, f"dancers[{i}] must be an object."
        did, name, url, order = d.get("dancer_id"), d.get("stage_name"), d.get("photo_url"), d.get("display_order")
        if not isinstance(did, (str, int)) or isinstance(did, bool) or not str(did).strip() or len(str(did)) > 200:
            return None, f'dancers[{i}].dancer_id is required.'
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            return None, f'dancers[{i}].stage_name is required.'
        if not isinstance(url, str) or not url.startswith("https://") or len(url) > 2000 or re.search(r"\s", url):
            return None, f'dancers[{i}].photo_url must be a public https:// URL.'
        if not _is_int(order):
            return None, f'dancers[{i}].display_order must be an integer.'
        clean.append({"dancer_id": str(did), "stage_name": name.strip(), "photo_url": url, "display_order": order})
    clean.sort(key=lambda d: d["display_order"])
    return {"club": CLUB, "updated_at": body["updated_at"].strip(), "total_checked_in": tci, "dancers": clean}, None


def check_signature(ts_hdr, sig_hdr, raw):
    if not SECRET:
        return False, "not_configured"
    if not ts_hdr or not sig_hdr:
        return False, "missing"
    if not re.fullmatch(r"[0-9]{1,12}", ts_hdr.strip()):
        return False, "bad_timestamp"
    if abs(time.time() - int(ts_hdr.strip())) > MAX_SKEW:
        return False, "expired"
    sig = sig_hdr.strip()
    if sig.lower().startswith("sha256="):
        sig = sig[7:]
    sig = sig.lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sig):
        return False, "bad_signature"
    msg = ts_hdr.strip().encode() + b"." + raw
    expected = hmac.new(SECRET.encode(), msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return False, "bad_signature"
    return True, None


# ---------------- rendering ----------------
def desktop_pages(n):
    """Pages of up to 10 indices, stepping by 5 (matches the demo's step)."""
    if n <= 0:
        return []
    if n <= 10:
        return [list(range(n))]
    pages = []
    st = 0
    while st + 10 < n:
        pages.append(list(range(st, st + 10)))
        st += 5
    last = list(range(n - 10, n))
    if not pages or pages[-1] != last:
        pages.append(last)
    return pages


def card(src, name):
    return ('<li class="lr-card"><img src="' + html.escape(src, quote=True) + '" alt="' + html.escape(name)
            + ', checked in and currently on the floor at Peppermint Hippo Las Vegas" width="800" height="1000"'
            ' decoding="async" draggable="false"/><p class="lr-name">' + html.escape(name) + '</p></li>')


LIVE_PATCH = r"""<script id="staging-live-patch">
(function(){
  /* staging: refresh the lineup when a newer snapshot arrives (checks every 60s) */
  var cur = %s;
  setInterval(function(){
    fetch('/api/lineup/status', {cache: 'no-store'}).then(function(r){ return r.json(); }).then(function(s){
      var key = s.has_snapshot ? (s.received_at || s.updated_at) : null;
      if (key !== cur) location.reload();
    }).catch(function(){});
  }, 60000);
})();
<\/script>"""


def render_index():
    with open(INDEX, "r", encoding="utf-8") as f:
        h = f.read()
    with _lock:
        snap = _state["snapshot"]
        received = _state["received_at"]
    if not snap:
        return h.replace("</body>", (LIVE_PATCH % "null") + "</body>", 1)
    dancers = snap["dancers"]
    n = len(dancers)
    pool = [{"src": d["photo_url"], "name": d["stage_name"]} for d in dancers]
    pages = desktop_pages(n)
    total = snap["total_checked_in"]

    # headline count
    h = re.sub(r'(<span class="lr-count">)\d+(</span>)', lambda m: m.group(1) + str(total) + m.group(2), h, count=1)
    if total == 1:
        h = h.replace("</span> entertainers currently on the floor.", "</span> entertainer currently on the floor.", 1)

    # desktop grid: first page
    first = "".join(card(pool[i]["src"], pool[i]["name"]) for i in (pages[0] if pages else []))
    h = re.sub(r'(<ul class="lr-grid" aria-live="off">).*?(</ul>)', lambda m: m.group(1) + first + m.group(2), h, count=1, flags=re.S)
    # mobile strip: pool + duplicate copy (server-side fallback markup; JS rebuilds it anyway)
    strip = "".join(card(p["src"], p["name"]) for p in pool)
    strip += "".join(c.replace('<li class="lr-card">', '<li class="lr-card" aria-hidden="true">', 1) for c in [card(p["src"], p["name"]) for p in pool])
    h = re.sub(r'(<ul class="lr-strip" aria-label="Swipe to see more entertainers">).*?(</ul>)', lambda m: m.group(1) + strip + m.group(2), h, count=1, flags=re.S)
    # pool data used by the slideshow script
    data = json.dumps({"pool": pool, "pages": pages}).replace("</", "<\\/")
    h = re.sub(r'(<script type="application/json" id="lr-pool">).*?(<\/script>)', lambda m: m.group(1) + data + m.group(2), h, count=1, flags=re.S)

    # make the slideshow script safe for pools that are not exactly 15 (fewer than 10 on desktop, or empty)
    h = h.replace("for (var i = 0; i < VISIBLE; i++) out += card(POOL[PAGES[dPage][i]]);",
                  "if (PAGES.length && PAGES[dPage]) { for (var i = 0; i < PAGES[dPage].length; i++) out += card(POOL[PAGES[dPage][i]]); }", 1)
    h = h.replace("dPage = (p + dPages) % dPages;", "if (!dPages) return; dPage = (p + dPages) % dPages;", 1)
    h = h.replace("function pitch(){ var a = strip.children[0], b = strip.children[1];",
                  "function pitch(){ var a = strip.children[0], b = strip.children[1]; if (!a || !b) return 1;", 1)
    h = h.replace("function measure(){ half = strip.children[N].offsetLeft - strip.children[0].offsetLeft; }",
                  "function measure(){ if (!N || !strip.children[N]) { half = 0; return; } half = strip.children[N].offsetLeft - strip.children[0].offsetLeft; }", 1)
    h = h.replace("var card = Math.round(norm(strip.scrollLeft) / pitch()) % N;",
                  "if (!N) return; var card = Math.round(norm(strip.scrollLeft) / pitch()) % N;", 1)
    if n <= 10:
        # a single desktop page: no rotation needed
        pass
    if n == 0:
        note = ('<p class="lr-sub" id="staging-empty">No opted-in entertainers are being shown right now.</p>')
        h = h.replace('<section id="tonight"', note.replace("<p", "<p hidden", 1) + '<section id="tonight"', 1)

    # banner: make clear this page is driven by the staging feed
    stamp = html.escape(snap["updated_at"])
    h = re.sub(r'(<div id="mockup-preview-banner"[^>]*>).*?(</div>)',
               lambda m: m.group(1) + "STAGING: showing the latest snapshot pushed by the dancer app (updated_at " + stamp
               + ", " + str(n) + " shown). Not live on thepepperminthippo.com." + m.group(2), h, count=1, flags=re.S)
    key = json.dumps(received or snap["updated_at"])
    return h.replace("</body>", (LIVE_PATCH % key) + "</body>", 1)


# ---------------- HTTP ----------------
class H(BaseHTTPRequestHandler):
    server_version = "hippo-lineup-staging"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        log(self.command, self.path.split("?", 1)[0], fmt % a)

    def send(self, code, body, ctype, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def js(self, code, obj):
        self.send(code, json.dumps(obj), "application/json")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = unquote(urlsplit(self.path).path)
        if path in ("/", "/las-vegas", "/las-vegas/", "/index.html", "/las-vegas.html"):
            try:
                return self.send(200, render_index(), "text/html; charset=utf-8")
            except Exception as e:
                log("render failed:", repr(e))
                return self.send(500, "render failed", "text/plain")
        if path == "/healthz":
            return self.js(200, {"ok": True})
        if path == "/api/lineup/status":
            with _lock:
                snap = _state["snapshot"]
                received = _state["received_at"]
            if not snap:
                return self.js(200, {"ok": True, "has_snapshot": False, "updated_at": None, "total_checked_in": None, "dancer_count": 0})
            return self.js(200, {"ok": True, "has_snapshot": True, "updated_at": snap["updated_at"],
                                 "total_checked_in": snap["total_checked_in"], "dancer_count": len(snap["dancers"]),
                                 "received_at": received})
        if path == "/api/lineup/snapshot":
            return self.js(405, {"ok": False, "code": "method_not_allowed", "message": "Use POST."})
        if path == "/robots.txt":
            return self.send(200, "User-agent: *\nDisallow: /\n", "text/plain")
        # static assets from the repo
        rel = posixpath.normpath(path.lstrip("/"))
        if rel.startswith("..") or rel.startswith(".") or "/." in rel:
            return self.send(404, "not found", "text/plain")
        fp = os.path.join(ROOT, rel)
        allowed = rel.startswith("_next/static/") or re.fullmatch(r"mockup-photos/[0-9]{2}-[a-z]+\.jpg", rel)
        if allowed and os.path.isfile(fp):
            ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
            if fp.endswith(".woff2"):
                ctype = "font/woff2"
            with open(fp, "rb") as f:
                data = f.read()
            return self.send(200, data, ctype, {"Cache-Control": "public, max-age=3600"})
        return self.send(404, "not found", "text/plain")

    def do_POST(self):
        path = urlsplit(self.path).path
        if path != "/api/lineup/snapshot":
            return self.js(404, {"ok": False, "code": "not_found", "message": "Not found."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            return self.js(400, {"ok": False, "code": "invalid_json", "message": "Invalid Content-Length."})
        if length > MAX_BODY:
            self.close_connection = True
            return self.js(413, {"ok": False, "code": "payload_too_large", "message": "Body too large."})
        raw = self.rfile.read(length) if length else b""
        ok, why = check_signature(self.headers.get("X-Hippo-Timestamp"), self.headers.get("X-Hippo-Signature"), raw)
        if not ok:
            if why == "not_configured":
                return self.js(503, {"ok": False, "code": "not_configured", "message": "Staging secret is not configured."})
            return self.js(401, {"ok": False, "code": "unauthorized",
                                 "message": "Missing, invalid, or expired X-Hippo-Timestamp / X-Hippo-Signature."})
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            return self.js(400, {"ok": False, "code": "invalid_json", "message": "Body is not valid JSON."})
        snap, err = validate(body)
        if err:
            return self.js(400, {"ok": False, "code": "invalid_payload", "message": err})
        with _lock:
            _state["snapshot"] = snap
            _state["received_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            save_store()
        log("snapshot accepted:", len(snap["dancers"]), "dancers, total", snap["total_checked_in"])
        return self.js(200, {"ok": True, "club": CLUB, "total_checked_in": snap["total_checked_in"],
                             "dancer_count": len(snap["dancers"]), "updated_at": snap["updated_at"]})


if __name__ == "__main__":
    load_store()
    port = int(os.environ.get("PORT", "10000"))
    log("listening on", port, "secret configured:" , bool(SECRET))
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
