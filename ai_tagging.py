#!/usr/bin/env python3
"""AI image tagging via the gallery's configured OpenAI-compatible
provider (same base_url / model / api_key as AI copywriting).

The vision call sends ONE downscaled thumbnail (base64 data URL) to
{base_url}/chat/completions and expects a JSON reply:
    {"tags": ["..."], "note": "...", "category": "..."}
Tags are merged into the image's existing tags (deduplicated, user
tags are never removed). The note (AI 备注） fills an empty note field, otherwise
it is stored separately as ai_note_suggestion for adopt/ignore in the
detail panel. This module never sees or returns the API key to any
caller-facing payload; provider errors are scrubbed of the key.
"""
import base64
import json
import re
import time
import urllib.error
import urllib.request

MAX_TAGS = 12
MAX_TAG_LEN = 40
MAX_NOTE_LEN = 500
# Batch cost guard: one batch call tags at most this many images.
BATCH_CAP = 50
# Parallel provider calls during a batch (cost / rate-limit guard).
BATCH_CONCURRENCY = 2

SYSTEM_PROMPT = (
    "你是图片打标助手。看图后只输出 JSON，不要任何其他文字："
    "{\"tags\":[\"标签1\",\"标签2\"],\"note\":\"一句话描述\","
    "\"category\":\"分类\"}。"
    "tags 给 5-10 个中文短标签（主体、场景、风格、色调、氛围），"
    "每个不超过 8 个字，不要带 # 号，不要重复。"
    "note 用一句中文描述画面内容（40 字以内）。"
    "category 从 人物/动漫/风景/建筑/动物/科幻/其他 里选一个最贴切的。"
)


class AiTagError(RuntimeError):
    """User-facing tagging failure (message is safe to display)."""


def configured(cfg):
    return bool(cfg and cfg.get("api_key") and cfg.get("base_url")
                and cfg.get("model"))


def _base(cfg):
    base = (cfg.get("base_url") or "").rstrip("/")
    if base and not base.endswith("/v1"):
        base += "/v1"
    return base


def _scrub(cfg, text):
    key = (cfg or {}).get("api_key") or ""
    text = str(text or "")
    return text.replace(key, "***") if key else text


def clean_tags(raw):
    """Normalize provider tags: strip #/space, dedupe (case-insensitive),
    cap count/length. Non-list input yields []."""
    if not isinstance(raw, list):
        return []
    out, seen = [], set()
    for t in raw:
        if not isinstance(t, str):
            continue
        t = t.strip().lstrip("#").strip()
        t = "".join(c for c in t if ord(c) >= 32)
        if not t or len(t) > MAX_TAG_LEN:
            continue
        k = t.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(t)
        if len(out) >= MAX_TAGS:
            break
    return out


def parse_tag_response(text):
    """Parse the provider reply into {tags, note, category}.
    Tolerates code fences / surrounding prose. Raises AiTagError."""
    cleaned = re.sub(r"```(?:json)?", "", text or "").strip()
    data = None
    i, j = cleaned.find("{"), cleaned.rfind("}")
    if 0 <= i < j:
        try:
            data = json.loads(cleaned[i:j + 1])
        except Exception:
            data = None
    if not isinstance(data, dict):
        raise AiTagError("AI 返回内容解析失败，请重试")
    tags = clean_tags(data.get("tags"))
    note = data.get("note")
    note = note.strip()[:MAX_NOTE_LEN] if isinstance(note, str) else ""
    note = "".join(c for c in note if c in "\n\t" or ord(c) >= 32)
    category = data.get("category")
    category = category.strip()[:40] if isinstance(category, str) else ""
    if not tags and not note:
        raise AiTagError("AI 没有返回可用的标签，请重试")
    return {"tags": tags, "note": note, "category": category}


def tag_image(cfg, image_bytes, mime="image/jpeg", timeout=45):
    """One vision call (with a single retry on transient failure).
    Returns {tags, note, category}; raises AiTagError."""
    if not configured(cfg):
        raise AiTagError("尚未配置 AI 服务商，请先到设置 → AI 文案里"
                         "填写 Base URL、模型名和 API Key")
    if not image_bytes:
        raise AiTagError("图片文件不存在，无法打标")
    data_url = "data:%s;base64,%s" % (
        mime, base64.b64encode(image_bytes).decode())
    payload = {
        "model": cfg["model"], "temperature": 0.2,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": [
                {"type": "text", "text": "给这张图打标。"},
                {"type": "image_url",
                 "image_url": {"url": data_url}},
            ]},
        ],
    }
    last_err = None
    for attempt in range(2):  # initial + 1 retry
        req = urllib.request.Request(
            _base(cfg) + "/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "OpenAI/Python 1.0 (sorrel-gallery)",
                     "Authorization": "Bearer " + cfg["api_key"]},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                resp = json.loads(r.read().decode("utf-8", "ignore"))
            content = resp["choices"][0]["message"]["content"]
            return parse_tag_response(content)
        except AiTagError:
            raise  # parse failure: retrying the same image won't help
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "ignore")[:200]
            except Exception:
                pass
            last_err = AiTagError("AI 接口返回 HTTP %s：%s"
                                  % (e.code, _scrub(cfg, detail)))
            if e.code < 500 and e.code != 429:
                raise last_err  # auth / bad request: no retry
        except Exception as e:  # timeout / connection / bad JSON shape
            last_err = AiTagError("AI 接口连接失败：%s"
                                  % _scrub(cfg, e))
        if attempt == 0:
            time.sleep(0.6)
    raise last_err or AiTagError("AI 打标失败，请重试")


def merge_tags(existing, new):
    """Union preserving order: existing (user) tags first, then new AI
    tags not already present (case-insensitive). Never removes."""
    out, seen = [], set()
    for t in list(existing or []) + list(new or []):
        if not isinstance(t, str):
            continue
        t = t.strip()
        if not t or t.lower() in seen:
            continue
        seen.add(t.lower())
        out.append(t)
    return out[:50]


def apply_tag_result(item, result, now=None):
    """Apply a tag result to an index item in place. Returns a summary
    {added_tags, note_filled, note_suggestion}. The user note is only
    filled when empty; otherwise the AI note becomes a suggestion the
    user can adopt/ignore. Category is reported, never auto-applied
    (changing category moves the original file)."""
    now = int(now if now is not None else time.time())
    before = list(item.get("tags") or [])
    merged = merge_tags(before, result.get("tags"))
    item["tags"] = merged
    added = [t for t in merged if t not in before]
    note = (result.get("note") or "").strip()
    note_filled = False
    if note:
        if not str(item.get("note") or "").strip():
            item["note"] = note
            item["ai_note_suggestion"] = None
            note_filled = True
        elif note != str(item.get("note") or "").strip():
            item["ai_note_suggestion"] = note
    item["ai_tagged_at"] = now
    return {"added_tags": added, "note_filled": note_filled,
            "note_suggestion": item.get("ai_note_suggestion"),
            "category_suggestion": result.get("category") or ""}
