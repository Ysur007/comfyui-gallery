#!/usr/bin/env python3
"""Watch ComfyUI output folder and auto-upload new images to the gallery.
Usage (on the ComfyUI host):
    python3 upload_watcher.py                 # watches ./ComfyUI/output
    python3 upload_watcher.py /path/to/output # custom folder
Stdlib only. Set the token via environment, never hardcode it:
    GALLERY_UPLOAD_TOKEN=xxx python3 upload_watcher.example.py
"""
import json, os, sys, time, urllib.request, uuid

GALLERY = "http://127.0.0.1:8090/api/upload"
TOKEN = os.environ.get("GALLERY_UPLOAD_TOKEN", "")# do not share
EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".uploaded.json")

def load_state():
    try:
        with open(STATE, encoding="utf-8") as f: return set(json.load(f))
    except Exception:
        return set()

def save_state(done):
    with open(STATE, "w", encoding="utf-8") as f: json.dump(sorted(done), f)

def upload(path):
    boundary = uuid.uuid4().hex
    with open(path, "rb") as f: data = f.read()
    name = os.path.basename(path)
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(GALLERY, data=body, method="POST", headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "X-Upload-Token": TOKEN,
    })
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode())

def main():
    if not TOKEN:
        print("请先设置环境变量 GALLERY_UPLOAD_TOKEN"); return
    folder = sys.argv[1] if len(sys.argv) > 1 else "./ComfyUI/output"
    print(f"Watching {os.path.abspath(folder)} -> {GALLERY} (Ctrl+C to stop)", flush=True)
    done = load_state()
    while True:
        try:
            for root, _dirs, files in os.walk(folder):
                for fn in sorted(files):
                    if not fn.lower().endswith(EXTS): continue
                    path = os.path.join(root, fn)
                    key = f"{path}|{os.path.getsize(path)}"
                    if key in done: continue
                    # wait until file stops growing (generation finished writing)
                    s1 = os.path.getsize(path); time.sleep(2)
                    if os.path.getsize(path) != s1: continue
                    for attempt in range(3):
                        try:
                            res = upload(path)
                            print(f"uploaded {fn} -> {res['item']['category']}/{res['item']['date']}", flush=True)
                            done.add(key); save_state(done); break
                        except Exception as e:
                            print(f"retry {attempt+1} {fn}: {e}", flush=True); time.sleep(5)
        except KeyboardInterrupt:
            print("stopped"); return
        except Exception as e:
            print("watch error:", e, flush=True)
        time.sleep(5)

if __name__ == "__main__":
    main()
