"""SaveToGallery: SaveImageWebsocket behaviour + upload to sorrel gallery.

Replaces SaveImageWebsocket in workflows that generate without saving to
disk: each image is still pushed to the frontend as a full-size PNG over
the websocket (ProgressBar preview channel, exactly like the built-in
node), and additionally encoded as a PNG with prompt/workflow metadata
(like SaveImage) and uploaded asynchronously to the gallery, so the
image is kept even though nothing is written to the ComfyUI output dir.
"""
import hashlib
import io
import json
import logging
import os
import re
import threading
import time
import urllib.request
import uuid

import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngInfo

try:
    import comfy.utils
except Exception:  # pragma: no cover - outside ComfyUI (tests stub this)
    comfy = None

log = logging.getLogger("SaveToGallery")
_HERE = os.path.dirname(os.path.abspath(__file__))
_CONFIG_PATH = os.path.join(_HERE, "config.json")
_DEFAULTS = {
    "gallery_url": "http://127.0.0.1:8090/api/upload",
    "upload_token": "",
    "tags": "SaveToGallery",
    "timeout_seconds": 120,
    "retries": 3,
}


def _load_config():
    cfg = dict(_DEFAULTS)
    try:
        with open(_CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg.update({k: v for k, v in data.items() if v not in (None, "")})
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("[SaveToGallery] cannot read config.json: %s", e)
    # Environment overrides win, so the token need not live in the file.
    cfg["gallery_url"] = os.environ.get("GALLERY_UPLOAD_URL", cfg["gallery_url"])
    cfg["upload_token"] = os.environ.get("GALLERY_UPLOAD_TOKEN", cfg["upload_token"])
    return cfg


def _metadata_disabled():
    try:
        from comfy.cli_args import args
        return bool(getattr(args, "disable_metadata", False))
    except Exception:
        return False


def _encode_png(img, prompt, extra_pnginfo):
    metadata = None
    if not _metadata_disabled():
        metadata = PngInfo()
        if prompt is not None:
            metadata.add_text("prompt", json.dumps(prompt))
        if extra_pnginfo is not None:
            for key in extra_pnginfo:
                metadata.add_text(key, json.dumps(extra_pnginfo[key]))
    buf = io.BytesIO()
    img.save(buf, format="PNG", pnginfo=metadata, compress_level=4)
    return buf.getvalue()


def _upload_once(cfg, filename, data):
    boundary = uuid.uuid4().hex
    parts = []
    tags = str(cfg.get("tags") or "").strip()
    if tags:
        parts.append(
            (f"--{boundary}\r\nContent-Disposition: form-data; "
             f"name=\"tags\"\r\n\r\n{tags}\r\n").encode())
    parts.append(
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
         f"filename=\"{filename}\"\r\nContent-Type: image/png\r\n\r\n").encode()
        + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        cfg["gallery_url"], data=b"".join(parts), method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Upload-Token": cfg["upload_token"],
            "User-Agent": "SaveToGallery/1.0",
        })
    timeout = float(cfg.get("timeout_seconds") or 120)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if not result.get("ok"):
        raise IOError(f"gallery rejected upload: {result}")
    return result


def _upload_async(cfg, filename, data):
    def run():
        retries = max(1, int(cfg.get("retries") or 3))
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                result = _upload_once(cfg, filename, data)
                if result.get("duplicate"):
                    log.info("[SaveToGallery] %s already in gallery (duplicate)",
                             filename)
                else:
                    item = result.get("item") or {}
                    log.info("[SaveToGallery] uploaded %s -> %s/%s",
                             filename, item.get("category"), item.get("date"))
                return
            except Exception as e:
                last_err = e
                log.warning("[SaveToGallery] upload %s attempt %d/%d failed: %s",
                            filename, attempt, retries, e)
                if attempt < retries:
                    time.sleep(min(30, 2 ** attempt))
        log.error("[SaveToGallery] upload %s FAILED after %d attempts: %s "
                  "(image was shown in frontend but NOT saved to gallery)",
                  filename, retries, last_err)

    threading.Thread(target=run, daemon=True,
                     name=f"SaveToGallery-{filename}").start()


def _safe_prefix(prefix):
    prefix = os.path.basename(str(prefix or "ComfyUI").strip()) or "ComfyUI"
    prefix = re.sub(r"[^\w\-]+", "_", prefix, flags=re.UNICODE).strip("_")
    return prefix or "ComfyUI"


class SaveToGallery:
    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "images": ("IMAGE",),
            },
            "optional": {
                "filename_prefix": ("STRING", {"default": "ComfyUI"}),
                "enabled": ("BOOLEAN", {"default": True}),
            },
            "hidden": {"prompt": "PROMPT", "extra_pnginfo": "EXTRA_PNGINFO"},
        }

    RETURN_TYPES = ()
    FUNCTION = "save_images"
    OUTPUT_NODE = True
    CATEGORY = "image/gallery"
    DESCRIPTION = ("Like SaveImageWebsocket (full-size PNG pushed to the "
                   "frontend, nothing saved to disk), plus uploads each "
                   "image with prompt/workflow metadata to the gallery.")

    def save_images(self, images, filename_prefix="ComfyUI", enabled=True,
                    prompt=None, extra_pnginfo=None):
        cfg = _load_config()
        if enabled and not cfg.get("upload_token"):
            log.error("[SaveToGallery] no upload_token in config.json and no "
                      "GALLERY_UPLOAD_TOKEN env; images will NOT be saved "
                      "to the gallery")
            enabled = False
        total = images.shape[0]
        pbar = comfy.utils.ProgressBar(total) if comfy is not None else None
        prefix = _safe_prefix(filename_prefix)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        for step, image in enumerate(images):
            arr = 255.0 * image.cpu().numpy()
            img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8))
            # Same frontend push as SaveImageWebsocket.
            if pbar is not None:
                pbar.update_absolute(step, total, ("PNG", img, None))
            if enabled:
                try:
                    data = _encode_png(img, prompt, extra_pnginfo)
                    digest = hashlib.sha256(data).hexdigest()[:8]
                    filename = f"{prefix}_{stamp}_{step:02d}_{digest}.png"
                    _upload_async(cfg, filename, data)
                except Exception as e:
                    log.error("[SaveToGallery] encode/upload queue failed: %s", e)
        return {}

    @classmethod
    def IS_CHANGED(s, images, filename_prefix="ComfyUI", enabled=True):
        return time.time()


NODE_CLASS_MAPPINGS = {"SaveToGallery": SaveToGallery}
NODE_DISPLAY_NAME_MAPPINGS = {"SaveToGallery": "Save to Gallery"}
__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS"]
