"""SaveToGallery: SaveImageWebsocket behaviour + upload to sorrel gallery.

Replaces SaveImageWebsocket in workflows that generate without saving to
disk: each image is still pushed to the frontend as a full-size PNG over
the websocket (ProgressBar preview channel, exactly like the built-in
node), and additionally encoded as a PNG with prompt/workflow metadata
(like SaveImage) and uploaded asynchronously to the gallery, so the
image is kept even though nothing is written to the ComfyUI output dir.

Multiple gallery targets are supported (config "gallery_urls"): the same
PNG is uploaded to every target in parallel, each with its own retries,
so one gallery being unreachable never blocks saving to the others.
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
    # Single target (legacy) and/or multiple targets. Each gallery_urls
    # entry is either a URL string or {"name": ..., "url": ...,
    # "upload_token": ...} (token defaults to the top-level one).
    "gallery_url": "http://127.0.0.1:8090/api/upload",
    "gallery_urls": [],
    "upload_token": "",
    "tags": "SaveToGallery",
    # Origin platform recorded in the gallery (openi/baidu/tencent/
    # pixai/modelscope/amd/other). Set "baidu" on Baidu AI Studio,
    # "amd" on AMD Radeon Cloud, etc. Env GALLERY_PLATFORM overrides.
    "platform": "openi",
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
    cfg["platform"] = os.environ.get("GALLERY_PLATFORM", cfg["platform"])
    env_urls = os.environ.get("GALLERY_UPLOAD_URLS", "").strip()
    if env_urls:
        cfg["gallery_urls"] = [u.strip() for u in env_urls.split(",") if u.strip()]
    return cfg


def _targets(cfg):
    """Normalized upload targets: [{name, url, upload_token}, ...].

    gallery_urls (when non-empty) wins over the legacy gallery_url.
    Duplicate URLs are dropped, order is kept.
    """
    raw = cfg.get("gallery_urls") or []
    if isinstance(raw, str):
        raw = [raw]
    targets, seen = [], set()
    for entry in raw:
        if isinstance(entry, dict):
            url = str(entry.get("url") or "").strip()
            name = str(entry.get("name") or "").strip()
            token = str(entry.get("upload_token") or cfg.get("upload_token") or "")
        else:
            url, name = str(entry or "").strip(), ""
            token = str(cfg.get("upload_token") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        targets.append({"name": name or url, "url": url, "upload_token": token})
    if not targets:
        url = str(cfg.get("gallery_url") or "").strip()
        if url:
            targets.append({"name": url, "url": url,
                            "upload_token": str(cfg.get("upload_token") or "")})
    return targets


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


def _upload_once(cfg, target, filename, data):
    boundary = uuid.uuid4().hex
    parts = []
    tags = str(cfg.get("tags") or "").strip()
    if tags:
        parts.append(
            (f"--{boundary}\r\nContent-Disposition: form-data; "
             f"name=\"tags\"\r\n\r\n{tags}\r\n").encode())
    platform = str(cfg.get("platform") or "").strip()
    if platform:
        parts.append(
            (f"--{boundary}\r\nContent-Disposition: form-data; "
             f"name=\"platform\"\r\n\r\n{platform}\r\n").encode())
    parts.append(
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
         f"filename=\"{filename}\"\r\nContent-Type: image/png\r\n\r\n").encode()
        + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        target["url"], data=b"".join(parts), method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Upload-Token": target["upload_token"],
            "User-Agent": "SaveToGallery/2.0",
        })
    timeout = float(cfg.get("timeout_seconds") or 120)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if not result.get("ok"):
        raise IOError(f"gallery rejected upload: {result}")
    return result


def _upload_async(cfg, filename, data):
    """Upload to every configured gallery target in parallel.

    Each target retries independently; one gallery being down never
    blocks or duplicates saving to the others (galleries dedupe by
    content hash, so re-uploading the same PNG is safe).
    """
    targets = _targets(cfg)
    if not targets:
        log.error("[SaveToGallery] no gallery target configured; %s NOT saved",
                  filename)
        return

    def run(target):
        retries = max(1, int(cfg.get("retries") or 3))
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                result = _upload_once(cfg, target, filename, data)
                if result.get("duplicate"):
                    log.info("[SaveToGallery] %s already in %s (duplicate)",
                             filename, target["name"])
                else:
                    item = result.get("item") or {}
                    log.info("[SaveToGallery] uploaded %s -> %s %s/%s",
                             filename, target["name"],
                             item.get("category"), item.get("date"))
                return
            except Exception as e:
                last_err = e
                log.warning("[SaveToGallery] upload %s to %s attempt %d/%d "
                            "failed: %s", filename, target["name"],
                            attempt, retries, e)
                if attempt < retries:
                    time.sleep(min(30, 2 ** attempt))
        log.error("[SaveToGallery] upload %s to %s FAILED after %d attempts: "
                  "%s (image was shown in frontend but NOT saved there)",
                  filename, target["name"], retries, last_err)

    for target in targets:
        threading.Thread(target=run, args=(target,), daemon=True,
                         name=f"SaveToGallery-{target['name']}-{filename}").start()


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
                "tags": ("STRING", {"default": ""}),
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

    def save_images(self, images, filename_prefix="ComfyUI", tags="", enabled=True,
                    prompt=None, extra_pnginfo=None):
        cfg = _load_config()
        if tags:
            base = str(cfg.get("tags") or "").strip()
            cfg["tags"] = (base + "," + tags) if base else tags
        if enabled and not any(t["upload_token"] for t in _targets(cfg)):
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
                # Encode + hash + upload all in a background thread so PNG
                # compression of a 4K image never blocks the sampler queue.
                def encode_and_upload(img=img, step=step):
                    try:
                        data = _encode_png(img, prompt, extra_pnginfo)
                        digest = hashlib.sha256(data).hexdigest()[:8]
                        filename = f"{prefix}_{stamp}_{step:02d}_{digest}.png"
                        _upload_async(cfg, filename, data)
                    except Exception as e:
                        log.error("[SaveToGallery] encode/upload queue "
                                  "failed: %s", e)
                threading.Thread(target=encode_and_upload, daemon=True,
                                 name=f"SaveToGallery-encode-{prefix}"
                                 ).start()
        return {}

    @classmethod
    def IS_CHANGED(s, images, filename_prefix="ComfyUI", tags="", enabled=True):
        return time.time()


NODE_CLASS_MAPPINGS = {"SaveToGallery": SaveToGallery}
NODE_DISPLAY_NAME_MAPPINGS = {"SaveToGallery": "Save to Gallery"}
__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS"]


def _upload_video_once(cfg, target, filename, data, tags, category):
    boundary = uuid.uuid4().hex
    parts = []
    for field, value in (("tags", tags), ("category", category),
                         ("platform", str(cfg.get("platform") or ""))):
        if value:
            parts.append(
                (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f"name=\"{field}\"\r\n\r\n{value}\r\n").encode())
    parts.append(
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
         f"filename=\"{filename}\"\r\nContent-Type: video/mp4\r\n\r\n").encode()
        + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        target["url"], data=b"".join(parts), method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "X-Upload-Token": target["upload_token"],
            "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) "
                           "AppleWebKit/537.36 Chrome/120 Safari/537.36"),
        })
    timeout = max(300.0, float(cfg.get("timeout_seconds") or 120))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if not result.get("ok"):
        raise IOError(f"gallery rejected video upload: {result}")
    return result


def _upload_video_async(cfg, filename, data, tags, category):
    targets = _targets(cfg)
    if not targets:
        log.error("[SaveVideoToGallery] no gallery target configured; "
                  "%s NOT saved", filename)
        return
    def run(target):
        retries = max(1, int(cfg.get("retries") or 3))
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                result = _upload_video_once(cfg, target, filename, data,
                                            tags, category)
                item = result.get("item") or {}
                log.info("[SaveVideoToGallery] uploaded %s -> %s id=%s "
                         "category=%s duplicate=%s", filename,
                         target["name"], item.get("id"),
                         item.get("category"), result.get("duplicate"))
                return
            except Exception as e:
                last_err = e
                log.warning("[SaveVideoToGallery] upload %s attempt %d/%d "
                            "failed: %s", filename, attempt, retries, e)
                if attempt < retries:
                    time.sleep(min(30, 2 ** attempt))
        log.error("[SaveVideoToGallery] upload %s FAILED after %d attempts: "
                  "%s (mp4 saved locally in output dir)", filename,
                  retries, last_err)
    for target in targets:
        threading.Thread(target=run, args=(target,), daemon=True,
                         name=f"SaveVideoToGallery-{filename}").start()


class SaveVideoToGallery:
    """SaveVideo behaviour + async upload of the MP4 to the gallery."""

    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "video": ("VIDEO",),
            },
            "optional": {
                "filename_prefix": ("STRING", {"default": "video/ComfyUI"}),
                "tags": ("STRING", {"default": "动态照片"}),
                "category": ("STRING", {"default": "动态照片"}),
                "enabled": ("BOOLEAN", {"default": True}),
            },
            "hidden": {"prompt": "PROMPT", "extra_pnginfo": "EXTRA_PNGINFO"},
        }

    RETURN_TYPES = ("VIDEO",)
    RETURN_NAMES = ("video",)
    FUNCTION = "save_video"
    OUTPUT_NODE = True
    CATEGORY = "video/gallery"
    DESCRIPTION = ("Saves the input video as MP4 to the output directory "
                   "and asynchronously uploads it to the gallery "
                   "(category 动态照片 by default).")

    def save_video(self, video, filename_prefix="video/ComfyUI",
                   tags="动态照片", category="动态照片", enabled=True,
                   prompt=None, extra_pnginfo=None):
        import folder_paths
        cfg = _load_config()
        width, height = video.get_dimensions()
        full_output_folder, filename, counter, subfolder, _ = \
            folder_paths.get_save_image_path(
                filename_prefix, folder_paths.get_output_directory(),
                width, height)
        file = f"{filename}_{counter:05}_.mp4"
        path = os.path.join(full_output_folder, file)
        metadata = None
        if not _metadata_disabled():
            metadata = {}
            if extra_pnginfo is not None:
                metadata.update(extra_pnginfo)
            if prompt is not None:
                metadata["prompt"] = prompt
            metadata = metadata or None
        try:
            from comfy_api.latest import Types
            video.save_to(path, format=Types.VideoContainer("mp4"),
                          codec=Types.VideoCodec("auto"),
                          metadata=metadata)
        except Exception:
            video.save_to(path)
        if enabled:
            if not any(t["upload_token"] for t in _targets(cfg)):
                log.error("[SaveVideoToGallery] no upload_token in "
                          "config.json; %s NOT uploaded", file)
            else:
                try:
                    with open(path, "rb") as f:
                        data = f.read()
                    _upload_video_async(cfg, file, data, tags, category)
                except Exception as e:
                    log.error("[SaveVideoToGallery] read/upload queue "
                              "failed for %s: %s", file, e)
        return {"ui": {"images": [{"filename": file, "subfolder": subfolder,
                                    "type": "output"}]},
                "result": (video,)}

    @classmethod
    def IS_CHANGED(s, video, filename_prefix="video/ComfyUI",
                   tags="动态照片", category="动态照片", enabled=True):
        return time.time()


NODE_CLASS_MAPPINGS["SaveVideoToGallery"] = SaveVideoToGallery
NODE_DISPLAY_NAME_MAPPINGS["SaveVideoToGallery"] = "Save Video to Gallery"
