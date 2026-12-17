#!/usr/bin/env python3
"""Pull new ComfyUI output images into the gallery.

Source addresses are managed in the gallery UI (设置 → ComfyUI 地址) and
fetched each cycle from GET /api/sources with the upload token; per-source
connectivity is reported back to POST /api/sources/status. If the gallery
is unreachable, falls back to comfyui_url.txt (one URL per line, # =
comment), which is also kept in sync as a backup. Downloads unseen output
images via /view and uploads them to the gallery with the upload token, so
the gallery's auto-classification and content dedupe apply. Stdlib only.
Also listens on each source's /ws for SaveImageWebsocket final images
(PNG binary frames; JPEG sampling previews are discarded), spooling
them to ws_spool/ before upload so they survive restarts.

State:  puller_state.json   (done keys: prompt_id|subfolder|filename)
Status: puller_status.json  (last check/ok, consecutive failures)
Alert:  PULLER_ALERT.txt    (created when no ComfyUI reachable for >=30 min,
                             removed on next success)
Token:  upload_token.txt    (chmod 600)
Log:    stdout (redirected to puller.log by keepalive)
"""
import base64, concurrent.futures, fcntl, hashlib, json, os, shutil, socket, ssl, struct, subprocess, sys, tempfile, threading, time, urllib.parse, urllib.request, uuid

BASE_DIR = os.environ.get(
    "PULLER_HOME", os.path.dirname(os.path.abspath(__file__)))
URL_FILE = os.environ.get("PULLER_URL_FILE", os.path.join(BASE_DIR, "comfyui_url.txt"))
TOKEN_FILE = os.environ.get("PULLER_TOKEN_FILE", os.path.join(BASE_DIR, "upload_token.txt"))
STATE_FILE = os.path.join(BASE_DIR, "puller_state.json")
STATUS_FILE = os.path.join(BASE_DIR, "puller_status.json")
ALERT_FILE = os.path.join(BASE_DIR, "PULLER_ALERT.txt")
# Gallery address: env GALLERY_UPLOAD_URL, else puller_config.json
# ({"gallery_upload_url": "..."}, gitignored), else localhost.
def _gallery_upload_url():
    if os.environ.get("GALLERY_UPLOAD_URL"):
        return os.environ["GALLERY_UPLOAD_URL"]
    try:
        with open(os.path.join(BASE_DIR, "puller_config.json"),
                  encoding="utf-8") as f:
            url = json.load(f).get("gallery_upload_url", "")
        if url: return url
    except Exception:
        pass
    return "http://127.0.0.1:8090/api/upload"
GALLERY_UPLOAD = _gallery_upload_url()
def _gallery_upload_url_2():
    """Optional second gallery (replica) for dual upload: env
    GALLERY_UPLOAD_URL_2, else puller_config.json gallery_upload_url_2."""
    if os.environ.get("GALLERY_UPLOAD_URL_2"):
        return os.environ["GALLERY_UPLOAD_URL_2"]
    try:
        with open(os.path.join(BASE_DIR, "puller_config.json"),
                  encoding="utf-8") as f:
            return json.load(f).get("gallery_upload_url_2", "") or ""
    except Exception:
        return ""
GALLERY_UPLOAD_2 = _gallery_upload_url_2()
def _tailscale_proxy():
    if os.environ.get("TAILSCALE_PROXY"):
        return os.environ["TAILSCALE_PROXY"]
    u = urllib.parse.urlsplit(os.environ.get(
        "HTTPS_PROXY", "http://hatch-egress-proxy:3128"))
    return "http://%s:3130" % (u.hostname or "hatch-egress-proxy")
def _proxy_for(url):
    """Tailnet addresses (short name, *.ts.net, 100.64.0.0/10) must go
    through the Tailscale proxy port; public URLs go direct/env."""
    host = urllib.parse.urlsplit(url).hostname or ""
    if "." not in host or host.endswith(".ts.net"):
        return _tailscale_proxy()
    parts = host.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        n = int(parts[0]) * 256 + int(parts[1])
        if 100 * 256 + 64 <= n <= 100 * 256 + 127:
            return _tailscale_proxy()
    return ""
GALLERY_BASE = os.environ.get(
    "GALLERY_BASE_URL",
    GALLERY_UPLOAD[:-len("/api/upload")] if GALLERY_UPLOAD.endswith("/api/upload")
    else GALLERY_UPLOAD.rstrip("/"))
POLL_SECONDS = 300          # automatic full pull cadence
REFRESH_POLL_SECONDS = 10   # manual-refresh request check cadence
ALERT_AFTER_SECONDS = 30 * 60
EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
WS_SPOOL = os.path.join(BASE_DIR, "ws_spool")  # final WS images awaiting upload
WS_SYNC_SECONDS = 30        # re-read source list / retry spool uploads
WS_MAX_FRAME = 64 * 1024 * 1024
NOT_FOUND_MAX_ROUNDS = 3   # /view 404 this many cycles -> give up on image


class ImageNotFound(Exception):
    """History lists the image but /view 404s (file gone / never written)."""


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def read_urls():
    urls = []
    try:
        with open(URL_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    urls.append(line if line.endswith("/") else line + "/")
    except OSError as e:
        log(f"cannot read {URL_FILE}: {e}")
    return urls


def read_token():
    with open(TOKEN_FILE, encoding="utf-8") as f:
        return f.read().strip()


def gallery_json(token, method, path, payload=None, timeout=30):
    """JSON call to the gallery with the upload token (curl preferred:
    urllib through Cloudflare is flaky; token via stdin config, not argv)."""
    url = GALLERY_BASE + path
    if shutil.which("curl"):
        cmd = ["curl", "-fsS", "--max-time", str(timeout), "-K", "-",
               "-X", method, "-H", "Content-Type: application/json"]
        tmp = None
        if payload is not None:
            with tempfile.NamedTemporaryFile(
                    delete=False, mode="w", encoding="utf-8") as tf:
                json.dump(payload, tf)
                tmp = tf.name
            cmd += ["--data-binary", "@" + tmp]
        cmd.append(url)
        try:
            out = subprocess.run(
                cmd, check=True, capture_output=True, timeout=timeout + 30,
                input=f'header = "X-Upload-Token: {token}"\n'.encode())
        finally:
            if tmp:
                try: os.remove(tmp)
                except OSError: pass
        return json.loads(out.stdout.decode())
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json",
                 "User-Agent": "gallery-puller/1.0",
                 "X-Upload-Token": token})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def fetch_sources(token):
    """Enabled sources from the gallery UI list; None if gallery unreachable
    (caller falls back to comfyui_url.txt). Also syncs the local file as a
    backup so the fallback never goes stale."""
    try:
        data = gallery_json(token, "GET", "/api/sources")
        sources = data.get("sources") or []
    except Exception as e:
        log(f"cannot fetch sources from gallery ({e}); using {URL_FILE}")
        return None
    try:
        with open(URL_FILE, "w", encoding="utf-8") as f:
            f.write("# ComfyUI base URLs (backup; managed in gallery 设置 → ComfyUI 地址)\n")
            for s in sources:
                f.write(("" if s.get("enabled", True) else "# disabled: ")
                        + s["url"] + "\n")
    except OSError:
        pass
    return [{"id": s.get("id"), "name": s.get("name", ""), "url": s["url"]}
            for s in sources if s.get("enabled", True) and s.get("url")]


def report_status(token, results):
    if not results:
        return
    try:
        gallery_json(token, "POST", "/api/sources/status", {"results": results})
    except Exception as e:
        log(f"status report failed: {e}")


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "gallery-puller/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        expected = r.headers.get("Content-Length")
        if expected is not None and int(expected) != len(data):
            raise IOError(f"truncated download: {len(data)}/{expected} bytes")
        return data


def fetch_history(base):
    return json.loads(http_get(base + "history", timeout=30).decode("utf-8"))


def iter_images(history):
    """Yield (key, subfolder, filename) for output images, oldest first."""
    def ts(item):
        try:
            return item[1].get("prompt", [0, "", {}, {}, []])[3].get("create_time", 0)
        except Exception:
            return 0
    for prompt_id, rec in sorted(history.items(), key=ts):
        for node_out in (rec.get("outputs") or {}).values():
            for im in node_out.get("images") or []:
                if im.get("type", "output") != "output":
                    continue
                fn = im.get("filename", "")
                if not fn.lower().endswith(EXTS):
                    continue
                sub = im.get("subfolder", "")
                yield f"{prompt_id}|{sub}|{fn}", sub, fn


def download_image(base, subfolder, filename):
    q = urllib.parse.urlencode(
        {"filename": filename, "subfolder": subfolder, "type": "output"})
    url = f"{base}view?{q}"
    if shutil.which("curl"):
        # curl is far more robust than urllib for multi-MB images through
        # proxies (urllib hits SSL EOF); curl exit code catches truncation.
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tmp = tf.name
        try:
            proc = subprocess.run(
                ["curl", "-sSL", "--max-time", "600",
                 "--speed-limit", "10240", "--speed-time", "60",
                 "-o", tmp, "-w", "%{http_code}", url],
                capture_output=True, timeout=660)
            http_code = proc.stdout.decode(errors="replace").strip()
            if http_code == "404":
                raise ImageNotFound(f"/view 404 for {filename}")
            if proc.returncode != 0 or not http_code.startswith("2"):
                raise IOError(
                    f"download failed http={http_code or '?'} "
                    f"curl_exit={proc.returncode}")
            with open(tmp, "rb") as f:
                data = f.read()
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    else:
        try:
            data = http_get(url, timeout=600)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise ImageNotFound(f"/view 404 for {filename}") from e
            raise
    if len(data) < 1024:
        raise IOError(f"suspiciously small image: {len(data)} bytes")
    if filename.lower().endswith(".png") and not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise IOError("not a PNG (bad magic), maybe an error page")
    return data


def _upload_one(token, filename, subfolder, data, url, proxy, comfyui_url=""):
    if shutil.which("curl"):
        with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(filename)[1]) as tf:
            tf.write(data)
            tmp = tf.name
        try:
            cmd = ["curl", "-fsS", "--max-time", "600",
                   "--speed-limit", "10240", "--speed-time", "60", "-K", "-"]
            if proxy:
                cmd += ["--proxy", proxy]
            cmd += ["-F", f"file=@{tmp};filename={filename}"]
            if subfolder:
                cmd += ["-F", f"tags={subfolder}"]
            cmd.append(url)
            # token via stdin config, not argv (ps-visible)
            out = subprocess.run(
                cmd, check=True, capture_output=True, timeout=660,
                input=f'header = "X-Upload-Token: {token}"\n'.encode())
            res = json.loads(out.stdout.decode())
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        if not res.get("ok"):
            raise IOError(f"gallery rejected upload: {res}")
        return res["item"], bool(res.get("duplicate"))
    boundary = uuid.uuid4().hex
    parts = []
    if subfolder:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"tags\"\r\n\r\n"
            f"{subfolder}\r\n".encode())
    parts.append(
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
         f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
        + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        url, data=b"".join(parts), method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                 "X-Upload-Token": token,
                 "User-Agent": "GalleryPuller/1.0"})
    opener = (urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        if proxy else urllib.request.build_opener())
    with opener.open(req, timeout=180) as r:
        res = json.loads(r.read().decode())
    if not res.get("ok"):
        raise IOError(f"gallery rejected upload: {res}")
    return res["item"], bool(res.get("duplicate"))

def upload_to_gallery(token, filename, subfolder, data, comfyui_url=""):
    """Upload to the primary gallery and, if configured, the replica
    (dual save). Each target is independent: a replica failure is
    logged and left for a primary->replica sync to backfill; a primary
    failure raises so the caller retries (replica dedupes by content).
    Returns (item, duplicate) from the primary."""
    primary_err = None
    result = None
    try:
        result = _upload_one(token, filename, subfolder, data,
                             GALLERY_UPLOAD, _proxy_for(GALLERY_UPLOAD), comfyui_url)
    except Exception as e:
        primary_err = e
    if GALLERY_UPLOAD_2:
        try:
            _item2, dup2 = _upload_one(
                token, filename, subfolder, data,
                GALLERY_UPLOAD_2, _proxy_for(GALLERY_UPLOAD_2), comfyui_url)
            log(f"dual upload replica {'duplicate' if dup2 else 'ok'} "
                f"{filename}")
        except Exception as e:
            log(f"dual upload replica FAILED {filename}: {e} "
                f"(sync will backfill)")
    if primary_err is not None:
        raise primary_err
    return result

def pull_once(state, token):
    """One polling cycle. Returns (any_url_ok, pulled_count, detail).
    One dead address never blocks the others; per-source status is
    reported back to the gallery for the address management UI."""
    sources = fetch_sources(token)
    if sources is None:
        sources = [{"id": None, "name": "", "url": u} for u in read_urls()]
    if not sources:
        log("no enabled ComfyUI sources; nothing to pull")
        return True, 0, []  # all disabled by user: not an outage, no alert
    done = set(state.get("done", []))
    results = {}  # url -> status dict for report_status
    todo = []  # (source, key, sub, fn)
    seen = set()
    for src in sources:
        base = src["url"] if src["url"].endswith("/") else src["url"] + "/"
        src["url"] = base
        res = {"id": src.get("id"), "url": base, "name": src.get("name", ""),
               "checked_at": int(time.time()),
               "status": "error", "error": "", "pulled_delta": 0,
               "added_delta": 0}
        results[base] = res
        try:
            history = fetch_history(base)
        except Exception as e:
            res["error"] = f"{type(e).__name__}: {e}"[:200]
            log(f"history failed {base}: {e}")
            continue
        res["status"] = "ok"
        res["last_ok_at"] = int(time.time())
        for key, sub, fn in iter_images(history):
            if key not in done and key not in seen:
                seen.add(key)
                todo.append((src, key, sub, fn))
    if todo:
        log(f"{len(todo)} new image(s) to pull")

    state_lock = threading.Lock()

    def work(job):
        src, key, sub, fn = job
        base = src["url"]
        last_err = None
        for attempt in range(3):
            try:
                data = download_image(base, sub, fn)
                item, duplicate = upload_to_gallery(token, fn, sub, data, base)
                with state_lock:
                    done.add(key)
                    state["done"] = sorted(done)
                    save_json(STATE_FILE, state)
                    results[base]["pulled_delta"] += 1
                    if not duplicate:
                        results[base]["added_delta"] += 1
                if duplicate:
                    log(f"duplicate skipped {sub}/{fn} (already in gallery "
                        f"as {item['category']}/{item['date']})")
                else:
                    log(f"pulled {sub}/{fn} ({len(data)//1024} KiB) -> "
                        f"{item['category']}/{item['date']}")
                return True
            except ImageNotFound as e:
                # One count per cycle, not per attempt: file may reappear
                # if the notebook is mid-restart, so only give up after
                # several separate cycles.
                with state_lock:
                    counts = state.setdefault("not_found", {})
                    counts[key] = int(counts.get(key, 0)) + 1
                    n = counts[key]
                    if n >= NOT_FOUND_MAX_ROUNDS:
                        done.add(key)
                        state["done"] = sorted(done)
                        state.setdefault("abandoned", {})[key] = {
                            "filename": fn, "subfolder": sub,
                            "reason": "view_404", "rounds": n,
                            "at": int(time.time())}
                    save_json(STATE_FILE, state)
                if n >= NOT_FOUND_MAX_ROUNDS:
                    log(f"ABANDONED {sub}/{fn}: /view 404 for {n} cycles, "
                        f"will not retry (file missing on notebook)")
                else:
                    log(f"not found {sub}/{fn}: /view 404 "
                        f"({n}/{NOT_FOUND_MAX_ROUNDS} cycles, retry next cycle)")
                return False
            except Exception as e:
                last_err = e
                log(f"retry {attempt+1}/3 {sub}/{fn}: {e}")
                time.sleep(5)
        log(f"FAILED {sub}/{fn} from {base}: {last_err} (retry next cycle)")
        return False

    # Parallel: links are stall-prone; gallery index is lock-protected.
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        pulled = sum(1 for ok in ex.map(work, todo) if ok)
    report_status(token, list(results.values()))
    any_ok = any(r["status"] == "ok" for r in results.values())
    detail = [{"name": r.get("name", ""), "status": r["status"],
               "added": r.get("added_delta", 0)}
              for r in results.values()]
    return any_ok, pulled, detail


# ---- WebSocket listener (SaveImageWebsocket final images) ----
# ComfyUI binary protocol (protocol.py / server.py send_image):
#   frame = struct.pack(">I", event) + payload
#   event 1 PREVIEW_IMAGE: payload = struct.pack(">I", fmt) + image bytes,
#     fmt 1 = JPEG, 2 = PNG. Sampling previews go through the same path
#     as SaveImageWebsocket, but previews are JPEG (latent preview,
#     size-capped) while SaveImageWebsocket sends full-size PNG with
#     max_size=None. So: PNG frame = final image, JPEG frame = preview,
#     discard. We deliberately do NOT advertise supports_preview_metadata,
#     which would switch the server to event 4 (metadata) frames.
# Caveat (server.py/execution.py): binary frames are addressed to the
# client_id that queued the prompt, so a passive listener only receives
# frames for prompts queued without a client_id (broadcast) or queued
# with this listener's clientId via API. Browser-queued prompts deliver
# SaveImageWebsocket frames to that browser tab only.
# Stdlib-only WS client: handshake + frame codec, no pip dependency.

def ws_url(base, client_id):
    u = urllib.parse.urlsplit(base)
    scheme = "wss" if u.scheme == "https" else "ws"
    path = u.path.rstrip("/") + "/ws"
    return urllib.parse.urlunsplit(
        (scheme, u.netloc, path, f"clientId={client_id}", ""))


def source_label(src):
    if src.get("name"):
        return src["name"]
    path = urllib.parse.urlsplit(src["url"]).path.rstrip("/")
    return path.rsplit("/", 1)[-1] or src["url"]


class WsClient:
    """Minimal RFC 6455 client: text/binary messages, fragmentation,
    ping/pong, masked client frames. Raises OSError on any failure."""

    def __init__(self, url, timeout=20):
        u = urllib.parse.urlsplit(url)
        self.host = u.hostname
        self.port = u.port or (443 if u.scheme == "wss" else 80)
        path = u.path + ("?" + u.query if u.query else "")
        raw = socket.create_connection((self.host, self.port), timeout=timeout)
        if u.scheme == "wss":
            ctx = ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
        else:
            self.sock = raw
        self.sock.settimeout(timeout)
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {u.netloc}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
            "User-Agent: gallery-puller/1.0\r\n\r\n")
        self.sock.sendall(req.encode())
        while b"\r\n\r\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("ws handshake: connection closed")
            self.buf += chunk
            if len(self.buf) > 65536:
                raise OSError("ws handshake: oversized response")
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n", 1)[0].decode("latin1")
        if " 101" not in status:
            raise OSError(f"ws handshake rejected: {status[:120]}")
        accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
        ).digest()).decode()
        if accept.encode() not in head:
            raise OSError("ws handshake: bad Sec-WebSocket-Accept")

    def _read_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(max(65536, n - len(self.buf)))
            if not chunk:
                raise OSError("ws connection closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send_frame(self, opcode, payload=b""):
        mask = os.urandom(4)
        head = bytes([0x80 | opcode])
        ln = len(payload)
        if ln < 126:
            head += bytes([0x80 | ln])
        elif ln < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", ln)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", ln)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(head + mask + masked)

    def recv_message(self):
        """Returns (opcode, payload) for one complete message.
        opcode 1 = text, 2 = binary. Ping is answered internally."""
        frag_op, frag = None, bytearray()
        while True:
            b0, b1 = self._read_exact(2)
            fin, opcode = b0 & 0x80, b0 & 0x0F
            masked, ln = b1 & 0x80, b1 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read_exact(8))[0]
            if ln > WS_MAX_FRAME:
                raise OSError(f"ws frame too large: {ln}")
            mask = self._read_exact(4) if masked else None
            payload = self._read_exact(ln) if ln else b""
            if mask:
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
            if opcode == 0x9:      # ping -> pong
                self.send_frame(0xA, payload)
                continue
            if opcode == 0xA:      # pong
                continue
            if opcode == 0x8:      # close
                raise OSError("ws closed by server")
            if opcode == 0x0:      # continuation
                if frag_op is None:
                    raise OSError("ws stray continuation frame")
                frag += payload
                if fin:
                    return frag_op, bytes(frag)
                continue
            if fin:
                return opcode, payload
            frag_op, frag = opcode, bytearray(payload)

    def close(self):
        try:
            self.send_frame(0x8)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def parse_comfy_binary(payload):
    """Classify a ComfyUI binary WS frame.
    Returns ("final"|"preview"|"ignore", image_bytes_or_None)."""
    if len(payload) < 8:
        return "ignore", None
    event = struct.unpack(">I", payload[:4])[0]
    if event == 1:  # PREVIEW_IMAGE: [event][fmt][image]
        fmt = struct.unpack(">I", payload[4:8])[0]
        img = payload[8:]
        if fmt == 2 and img.startswith(b"\x89PNG\r\n\x1a\n"):
            return "final", img
        return "preview", None
    if event == 4:  # PREVIEW_IMAGE_WITH_METADATA: [event][meta_len][json][image]
        meta_len = struct.unpack(">I", payload[4:8])[0]
        img = payload[8 + meta_len:]
        if img.startswith(b"\x89PNG\r\n\x1a\n"):
            return "final", img
        return "preview", None
    return "ignore", None


_spool_lock = threading.Lock()


def spool_ws_image(data, label, source_url=""):
    """Persist a final WS image before upload so a crash/restart or a
    gallery outage never loses it (it exists nowhere else)."""
    os.makedirs(WS_SPOOL, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()[:12]
    stamp = time.strftime("%Y%m%d_%H%M%S")
    filename = f"ws_{stamp}_{digest}.png"
    path = os.path.join(WS_SPOOL, filename)
    with _spool_lock:
        for existing in os.listdir(WS_SPOOL):
            if existing.endswith(f"_{digest}.png"):
                return os.path.join(WS_SPOOL, existing), existing, False
        if os.path.exists(path):
            return path, filename, False
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        save_json(path + ".json", {"filename": filename, "tags": "websocket",
                                    "source": label, "source_url": source_url,
                                    "at": int(time.time())})
    return path, filename, True


def upload_spool(token):
    """Upload spooled WS images; delete on success/duplicate, keep and
    retry next round on failure. Returns uploaded count."""
    if not os.path.isdir(WS_SPOOL):
        return 0
    done = 0
    for name in sorted(os.listdir(WS_SPOOL)):
        if not name.endswith(".png"):
            continue
        path = os.path.join(WS_SPOOL, name)
        meta = load_json(path + ".json", {})
        try:
            with open(path, "rb") as f:
                data = f.read()
            item, duplicate = upload_to_gallery(
                token, meta.get("filename", name), meta.get("tags", "websocket"),
                data, meta.get("source_url", ""))
        except Exception as e:
            log(f"ws spool upload failed {name}: {e} (kept for retry)")
            continue
        for p in (path, path + ".json"):
            try:
                os.remove(p)
            except OSError:
                pass
        done += 1
        log(f"ws image {'duplicate skipped' if duplicate else 'pulled'} "
            f"{name} ({len(data)//1024} KiB) -> {item['category']}/{item['date']}")
    return done


class WsListener(threading.Thread):
    """One reconnecting WS connection per enabled source."""

    def __init__(self, src, token, wake_upload):
        super().__init__(daemon=True, name=f"ws-{source_label(src)}")
        self.src = src
        self.label = source_label(src)
        self.token = token
        self.wake_upload = wake_upload
        self.stop_event = threading.Event()

    def stop(self):
        self.stop_event.set()

    def run(self):
        backoff = 5
        announced_down = False
        while not self.stop_event.is_set():
            client_id = uuid.uuid4().hex
            try:
                ws = WsClient(ws_url(self.src["url"], client_id), timeout=20)
            except Exception as e:
                if not announced_down:
                    log(f"ws {self.label}: connect failed ({e}); "
                        f"retrying with backoff")
                    announced_down = True
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 300)
                continue
            backoff = 5
            announced_down = False
            log(f"ws {self.label}: connected")
            previews = 0
            try:
                ws.sock.settimeout(45)
                last_ping = time.time()
                while not self.stop_event.is_set():
                    try:
                        opcode, payload = ws.recv_message()
                    except socket.timeout:
                        if time.time() - last_ping >= 45:
                            ws.send_frame(0x9)
                            last_ping = time.time()
                        continue
                    if opcode == 2:
                        kind, img = parse_comfy_binary(payload)
                        if kind == "final" and img and len(img) > 1024:
                            _, filename, fresh = spool_ws_image(img, self.label, self.src.get("url", ""))
                            log(f"ws {self.label}: final image {filename} "
                                f"({len(img)//1024} KiB)"
                                f"{'' if fresh else ' (already spooled)'}")
                            self.wake_upload.set()
                        elif kind == "preview":
                            previews += 1
                    # text frames (status/executing/executed/...) need no
                    # action: final-image detection is by frame format.
            except Exception as e:
                if not self.stop_event.is_set():
                    log(f"ws {self.label}: disconnected ({e}); reconnecting")
            finally:
                ws.close()
            if previews:
                log(f"ws {self.label}: discarded {previews} preview frame(s)")
            self.stop_event.wait(backoff)
            backoff = min(backoff * 2, 300)
        log(f"ws {self.label}: listener stopped")


class WsManager(threading.Thread):
    """Keeps WS listeners in sync with the gallery source list and
    drains the spool. Independent of the /history polling cycle."""

    def __init__(self, token):
        super().__init__(daemon=True, name="ws-manager")
        self.token = token
        self.listeners = {}  # url -> WsListener
        self.wake_upload = threading.Event()

    def run(self):
        upload_spool(self.token)  # recover anything spooled before restart
        while True:
            try:
                sources = fetch_sources(self.token)
                if sources is None:
                    sources = [{"id": None, "name": "", "url": u}
                               for u in read_urls()]
                wanted = {}
                for s in sources:
                    url = s["url"] if s["url"].endswith("/") else s["url"] + "/"
                    wanted[url] = {**s, "url": url}
                for url in list(self.listeners):
                    if url not in wanted:
                        self.listeners.pop(url).stop()
                for url, src in wanted.items():
                    if url not in self.listeners:
                        listener = WsListener(src, self.token, self.wake_upload)
                        self.listeners[url] = listener
                        listener.start()
                upload_spool(self.token)
            except Exception as e:
                log(f"ws manager error: {e}")
            self.wake_upload.wait(WS_SYNC_SECONDS)
            self.wake_upload.clear()


def refresh_pending(token):
    try:
        st = gallery_json(token, "GET", "/api/refresh", timeout=15)
        return bool(st.get("pending"))
    except Exception:
        return False


def refresh_report(token, status, added=0, detail=None):
    try:
        gallery_json(token, "POST", "/api/refresh/report",
                     {"status": status, "added": added,
                      "sources": detail or []}, timeout=15)
    except Exception as e:
        log(f"refresh report failed: {e}")


def run_cycle(state, status, token, first_fail_at, manual=False):
    """One pull cycle incl. status/alert bookkeeping.
    Returns (any_ok, pulled, first_fail_at)."""
    if manual:
        refresh_report(token, "running")
    try:
        any_ok, pulled, detail = pull_once(state, token)
    except Exception as e:
        any_ok, pulled, detail = False, 0, []
        log(f"cycle error: {e}")
    if manual:
        added = sum(d.get("added", 0) for d in detail)
        refresh_report(token, "done" if any_ok else "error", added, detail)
        log(f"manual refresh done: ok={any_ok} added={added}")
    now = int(time.time())
    status["last_check"] = now
    status["urls"] = read_urls()
    status["total_done"] = len(state.get("done", []))
    if any_ok:
        status["last_ok"] = now
        status["consecutive_failures"] = 0
        first_fail_at = None
        status.pop("first_fail_at", None)
        for p in (ALERT_FILE, ALERT_FILE + ".notified"):
            if os.path.exists(p):
                os.remove(p)
                log("ComfyUI reachable again, alert cleared")
    else:
        status["consecutive_failures"] = status.get("consecutive_failures", 0) + 1
        if first_fail_at is None:
            first_fail_at = now
        status["first_fail_at"] = first_fail_at
        if (now - first_fail_at >= ALERT_AFTER_SECONDS
                and not os.path.exists(ALERT_FILE)
                and not os.path.exists(ALERT_FILE + ".notified")):
            with open(ALERT_FILE, "w", encoding="utf-8") as f:
                f.write(
                    f"ComfyUI unreachable since "
                    f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(first_fail_at))}\n"
                    f"urls: {status['urls']}\n"
                    f"notebook path may have changed; update the address in gallery 设置 → ComfyUI 地址\n")
            log("ALERT: ComfyUI unreachable for >=30 min, wrote PULLER_ALERT.txt")
    save_json(STATUS_FILE, status)
    log(f"cycle done: ok={any_ok} pulled={pulled} "
        f"total_done={status['total_done']}")
    return any_ok, pulled, first_fail_at


def main():
    once = "--once" in sys.argv
    # single instance: daemon and a stray --once must never pull together
    lock_f = open(os.path.join(BASE_DIR, "puller.lock"), "w")
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another puller instance is running; exiting")
        return 0
    token = read_token()
    state = load_json(STATE_FILE, {"done": []})
    status = load_json(STATUS_FILE, {})
    first_fail_at = status.get("first_fail_at")
    log(f"puller started ({'once' if once else 'daemon'}), "
        f"already done={len(state.get('done', []))}")
    if once:
        manual = refresh_pending(token)
        any_ok, pulled, _ = run_cycle(state, status, token, first_fail_at,
                                      manual=manual)
        log(f"--once done: ok={any_ok} pulled={pulled} "
            f"total_done={status['total_done']}")
        return 0 if any_ok else 1
    # daemon: full pull every POLL_SECONDS, manual-refresh request
    # check every REFRESH_POLL_SECONDS (click -> pull starts in ~10s);
    # WS listeners run alongside for SaveImageWebsocket final images
    WsManager(token).start()
    log("ws listener manager started")
    next_full = 0
    while True:
        now = time.time()
        if now >= next_full:
            manual = refresh_pending(token)
            _, _, first_fail_at = run_cycle(
                state, status, token, first_fail_at, manual=manual)
            next_full = time.time() + POLL_SECONDS
        elif refresh_pending(token):
            log("manual refresh requested")
            _, _, first_fail_at = run_cycle(
                state, status, token, first_fail_at, manual=True)
            next_full = time.time() + POLL_SECONDS
        time.sleep(REFRESH_POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
