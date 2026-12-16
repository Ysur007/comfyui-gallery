#!/usr/bin/env python3
"""ComfyUI replicate / variant support: workflow extraction,
UI-workflow -> API-prompt conversion, tweak application, preflight
checks against /object_info, and a small ComfyUI HTTP client.

Pure stdlib. app.py owns auth, the job store and gallery ingest;
this module only knows about ComfyUI payloads. All user-facing
error messages are Chinese and safe to show in the job center.
"""
import copy
import json
import re
import urllib.error
import urllib.parse
import urllib.request


class WorkflowError(RuntimeError):
    """Workflow cannot be replayed; str(e) is user-facing Chinese."""


class ComfyError(RuntimeError):
    """ComfyUI request failed; str(e) is user-facing Chinese."""


# ------------------------------------------------------------------
# Workflow extraction from PNG text chunks
# ------------------------------------------------------------------

def is_api_format(data):
    """API prompt format: {node_id: {class_type, inputs}}."""
    return isinstance(data, dict) and bool(data) and all(
        isinstance(v, dict) and isinstance(v.get("class_type"), str)
        and isinstance(v.get("inputs", {}), dict)
        for v in data.values())


def is_ui_format(data):
    """UI workflow format: {nodes: [...], links: [...]}."""
    return isinstance(data, dict) and isinstance(data.get("nodes"), list)


def extract_workflow(chunks):
    """Return (kind, data): kind is "api" (PNG `prompt` chunk, ready
    to submit) or "ui" (PNG `workflow` chunk, needs conversion).
    Raises WorkflowError with a clear reason when neither exists."""
    raw = (chunks or {}).get("prompt")
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            data = None
        if is_api_format(data):
            return "api", data
    raw = (chunks or {}).get("workflow")
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            data = None
        if is_ui_format(data):
            return "ui", data
        if is_api_format(data):
            return "api", data
    raise WorkflowError(
        "这张图没有保存 ComfyUI 工作流（PNG 里没有 prompt/workflow "
        "元数据），没法复刻。可以换一张 ComfyUI 直出的原图试试。")


# ------------------------------------------------------------------
# UI workflow -> API prompt conversion
# ------------------------------------------------------------------

# Widget order for common nodes when /object_info is unavailable.
# (object_info, when present, is authoritative and covers any node.)
_KNOWN_WIDGETS = {
    "CheckpointLoaderSimple": ["ckpt_name"],
    "CheckpointLoader": ["ckpt_name"],
    "UNETLoader": ["unet_name", "weight_dtype"],
    "CLIPLoader": ["clip_name", "type"],
    "DualCLIPLoader": ["clip_name1", "clip_name2", "type"],
    "VAELoader": ["vae_name"],
    "LoraLoader": ["lora_name", "strength_model", "strength_clip"],
    "LoraLoaderModelOnly": ["lora_name", "strength_model"],
    "CLIPTextEncode": ["text"],
    "CLIPSetLastLayer": ["stop_at_clip_layer"],
    "EmptyLatentImage": ["width", "height", "batch_size"],
    "EmptySD3LatentImage": ["width", "height", "batch_size"],
    "KSampler": ["seed", "steps", "cfg", "sampler_name", "scheduler",
                 "denoise"],
    "KSamplerAdvanced": ["add_noise", "noise_seed", "steps", "cfg",
                         "sampler_name", "scheduler", "start_at_step",
                         "end_at_step", "return_with_leftover_noise"],
    "SaveImage": ["filename_prefix"],
    "PreviewImage": [],
    "VAEDecode": [],
    "VAEEncode": [],
    "LoadImage": ["image"],
    "LatentUpscale": ["upscale_method", "width", "height", "crop"],
    "LatentUpscaleBy": ["upscale_method", "scale_by"],
    "UpscaleModelLoader": ["model_name"],
    "ImageUpscaleWithModel": [],
    "ControlNetLoader": ["control_net_name"],
    "ControlNetApply": ["strength"],
    "ControlNetApplyAdvanced": ["strength", "start_percent",
                                "end_percent"],
    "ConditioningCombine": [],
    "ConditioningConcat": [],
    "ConditioningSetArea": ["width", "height", "x", "y", "strength"],
    "ConditioningZeroOut": [],
    "ImageScale": ["upscale_method", "width", "height", "crop"],
    "ImageScaleBy": ["upscale_method", "scale_by"],
    "PrimitiveNode": ["value"],
    "Note": ["text"],
    "MarkdownNote": ["text"],
}
# UI-only nodes that never appear in an API prompt.
_UI_ONLY = {"Note", "MarkdownNote", "Reroute"}
# Extra UI widget consumed after these inputs (seed control widget).
_CONTROL_AFTER = {"seed", "noise_seed"}


def _widget_inputs_from_object_info(spec):
    """Ordered [(name, is_widget, has_control_after)] from an
    /object_info node spec. Link inputs have an uppercase type name;
    widget inputs are INT/FLOAT/STRING/BOOLEAN or a combo list."""
    out = []
    inputs = (spec or {}).get("input") or {}
    for section in ("required", "optional"):
        for name, decl in (inputs.get(section) or {}).items():
            decl = decl if isinstance(decl, (list, tuple)) else [decl]
            typ = decl[0] if decl else ""
            opts = decl[1] if len(decl) > 1 and \
                isinstance(decl[1], dict) else {}
            is_widget = isinstance(typ, list) or typ in (
                "INT", "FLOAT", "STRING", "BOOLEAN")
            out.append((name, is_widget,
                        bool(opts.get("control_after_generate"))))
    return out


def convert_ui_to_api(workflow, object_info=None):
    """Convert a UI workflow dict to API prompt format.

    With object_info (the target ComfyUI's /object_info) widget
    order comes from the server, so custom nodes convert too.
    Without it, common nodes use a built-in table and anything else
    with widget values is reported instead of guessed.
    Raises WorkflowError listing every unconvertible node."""
    nodes = workflow.get("nodes") or []
    links = workflow.get("links") or []
    link_by_id = {}
    for link in links:
        # [link_id, from_node, from_slot, to_node, to_slot, type]
        if isinstance(link, (list, tuple)) and len(link) >= 5:
            link_by_id[link[0]] = (str(link[1]), link[2])
    by_id = {}
    for node in nodes:
        if isinstance(node, dict) and node.get("id") is not None:
            by_id[str(node["id"])] = node

    def resolve_source(node_id, slot, depth=0):
        """Follow Reroute pass-throughs to the real source."""
        node = by_id.get(str(node_id))
        if node and node.get("type") == "Reroute" and depth < 20:
            for inp in node.get("inputs") or []:
                if isinstance(inp, dict) and inp.get("link") is not None:
                    src = link_by_id.get(inp["link"])
                    if src:
                        return resolve_source(src[0], src[1], depth + 1)
        return [str(node_id), slot]

    problems = []
    prompt = {}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nid = str(node.get("id"))
        ctype = str(node.get("type") or "")
        mode = node.get("mode") or 0
        if ctype in _UI_ONLY:
            continue
        if mode == 2:
            continue  # muted: not part of the executed graph
        if mode == 4:
            problems.append("节点 %s（%s）处于 bypass 状态" % (nid, ctype))
            continue
        # linked inputs by name
        linked = {}
        for inp in node.get("inputs") or []:
            if isinstance(inp, dict) and inp.get("link") is not None \
                    and inp.get("name"):
                src = link_by_id.get(inp["link"])
                if src:
                    linked[inp["name"]] = resolve_source(src[0], src[1])
        widgets = node.get("widgets_values")
        widgets = list(widgets) if isinstance(widgets, list) else []
        inputs = dict(linked)
        spec = (object_info or {}).get(ctype)
        if spec is not None:
            wi = 0
            for name, is_widget, control_after in \
                    _widget_inputs_from_object_info(spec):
                if name in linked:
                    continue
                if not is_widget:
                    continue
                if wi >= len(widgets):
                    problems.append(
                        "节点 %s（%s）缺少参数 %s 的值" % (nid, ctype, name))
                    continue
                inputs[name] = widgets[wi]
                wi += 1
                if control_after and wi < len(widgets):
                    wi += 1  # seed control widget (fixed/randomize…)
        elif ctype in _KNOWN_WIDGETS:
            names = _KNOWN_WIDGETS[ctype]
            wi = 0
            for name in names:
                if name in linked:
                    continue
                if wi >= len(widgets):
                    problems.append(
                        "节点 %s（%s）缺少参数 %s 的值" % (nid, ctype, name))
                    continue
                inputs[name] = widgets[wi]
                wi += 1
                if name in _CONTROL_AFTER and wi < len(widgets) and \
                        isinstance(widgets[wi], str):
                    wi += 1
        elif widgets:
            problems.append(
                "节点 %s（%s）是自定义节点且带参数，离线时无法确认"
                "参数顺序" % (nid, ctype))
            continue
        title = ((node.get("properties") or {}).get("Node name for S&R")
                 or node.get("title") or "")
        entry = {"class_type": ctype, "inputs": inputs}
        if title:
            entry["_meta"] = {"title": str(title)}
        prompt[nid] = entry
    if problems:
        raise WorkflowError(
            "工作流没法自动转换：" + "；".join(problems[:6])
            + ("；等共 %d 处" % len(problems) if len(problems) > 6 else "")
            + "。请在 ComfyUI 里打开原图确认后重试。")
    if not prompt:
        raise WorkflowError("工作流里没有可执行的节点，没法复刻。")
    return prompt


def to_api_prompt(kind, data, object_info=None):
    if kind == "api":
        return copy.deepcopy(data)
    return convert_ui_to_api(data, object_info)


# ------------------------------------------------------------------
# Tweaks
# ------------------------------------------------------------------

def _sampler_nodes(prompt):
    out = []
    for nid, node in prompt.items():
        inp = node.get("inputs") or {}
        if "sampler" in str(node.get("class_type", "")).lower() and \
                ("seed" in inp or "noise_seed" in inp or "steps" in inp):
            out.append((nid, node))
    return out


def _main_sampler(prompt):
    samplers = _sampler_nodes(prompt)
    if not samplers:
        return None
    def steps_of(item):
        v = (item[1].get("inputs") or {}).get("steps")
        return v if isinstance(v, (int, float)) else 0
    return max(samplers, key=steps_of)[1]


def positive_text_node(prompt):
    """The CLIPTextEncode that feeds the positive conditioning:
    title match first, else longest non-negative text."""
    cands = []
    for node in prompt.values():
        inp = node.get("inputs") or {}
        if isinstance(inp.get("text"), str):
            title = str((node.get("_meta") or {}).get("title", ""))
            cands.append((title, node))
    for title, node in cands:
        if "positive" in title.lower() or "正向" in title:
            return node
    rest = [(t, n) for t, n in cands
            if "negative" not in t.lower() and "负向" not in t]
    if rest:
        return max(rest, key=lambda tn: len(tn[1]["inputs"]["text"]))[1]
    return None


def apply_tweaks(prompt, tweaks):
    """Apply validated tweaks in place (prompt is a private copy).
    Conservative: only well-known node/input names are touched, and
    only when the current value is a literal (not a link)."""
    tweaks = tweaks or {}
    if tweaks.get("prompt") is not None:
        node = positive_text_node(prompt)
        if node is None:
            raise WorkflowError(
                "工作流里找不到正向提示词节点（CLIPTextEncode），"
                "没法改提示词。")
        node["inputs"]["text"] = tweaks["prompt"]
    for lora in tweaks.get("loras") or []:
        name = lora.get("name")
        for node in prompt.values():
            inp = node.get("inputs") or {}
            if inp.get("lora_name") == name:
                if lora.get("strength_model") is not None and \
                        not isinstance(inp.get("strength_model"), list):
                    inp["strength_model"] = lora["strength_model"]
                if lora.get("strength_clip") is not None and \
                        "strength_clip" in inp and \
                        not isinstance(inp.get("strength_clip"), list):
                    inp["strength_clip"] = lora["strength_clip"]
    main = _main_sampler(prompt)
    if main is not None:
        inp = main["inputs"]
        if tweaks.get("steps") is not None and \
                not isinstance(inp.get("steps"), list):
            inp["steps"] = tweaks["steps"]
        if tweaks.get("cfg") is not None and \
                not isinstance(inp.get("cfg"), list):
            inp["cfg"] = tweaks["cfg"]
    if tweaks.get("seed") is not None:
        for _nid, node in _sampler_nodes(prompt):
            inp = node["inputs"]
            for key in ("seed", "noise_seed"):
                if key in inp and not isinstance(inp[key], list):
                    inp[key] = tweaks["seed"]
    if tweaks.get("width") is not None or tweaks.get("height") is not None:
        touched = False
        for node in prompt.values():
            if "EmptyLatent" in str(node.get("class_type", "")) or \
                    str(node.get("class_type", "")) == "LatentUpscale":
                inp = node["inputs"]
                if tweaks.get("width") is not None and \
                        not isinstance(inp.get("width"), list):
                    inp["width"] = tweaks["width"]; touched = True
                if tweaks.get("height") is not None and \
                        not isinstance(inp.get("height"), list):
                    inp["height"] = tweaks["height"]; touched = True
        if not touched:
            raise WorkflowError(
                "工作流里找不到 EmptyLatentImage 节点，没法改尺寸。")
    # one image per submission; count is handled by resubmitting so
    # progress/cancel stay per-image
    for node in prompt.values():
        inp = node.get("inputs") or {}
        if "EmptyLatent" in str(node.get("class_type", "")) and \
                isinstance(inp.get("batch_size"), int):
            inp["batch_size"] = 1
    return prompt


# ------------------------------------------------------------------
# Preflight against /object_info
# ------------------------------------------------------------------

_MODEL_INPUTS = ("ckpt_name", "unet_name", "lora_name", "vae_name",
                 "clip_name", "clip_name1", "clip_name2",
                 "control_net_name", "model_name", "upscale_model")


def preflight(prompt, object_info):
    """Return a list of Chinese problems (missing node types /
    model files) or [] when the target looks able to run it.
    object_info=None means the check could not run: no problems
    are invented, submission errors will surface instead."""
    if not object_info:
        return []
    problems = []
    for nid, node in prompt.items():
        ctype = str(node.get("class_type", ""))
        spec = object_info.get(ctype)
        if spec is None:
            problems.append("缺少节点 %s（节点 %s）" % (ctype, nid))
            continue
        inputs = (spec.get("input") or {})
        decls = {}
        for section in ("required", "optional"):
            decls.update(inputs.get(section) or {})
        for name in _MODEL_INPUTS:
            value = (node.get("inputs") or {}).get(name)
            decl = decls.get(name)
            if isinstance(value, str) and value and \
                    isinstance(decl, (list, tuple)) and decl and \
                    isinstance(decl[0], list) and decl[0] and \
                    value not in decl[0]:
                problems.append("缺少模型文件 %s（节点 %s 的 %s）"
                                % (value, nid, name))
    return problems


# ------------------------------------------------------------------
# ComfyUI HTTP client
# ------------------------------------------------------------------

class ComfyClient:
    def __init__(self, base_url, timeout=15):
        self.base = (base_url or "").rstrip("/") + "/"
        self.timeout = timeout

    def _request(self, method, path, body=None, timeout=None):
        url = self.base + path.lstrip("/")
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(
                    req, timeout=timeout or self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ComfyError(
                "ComfyUI 连不上（%s）：%s。请确认它已启动、地址没变，"
                "然后点重试。" % (self.base, getattr(e, "reason", e)))

    def _json(self, method, path, body=None, timeout=None):
        status, raw = self._request(method, path, body, timeout)
        try:
            data = json.loads(raw or b"{}")
        except Exception:
            data = {}
        return status, data

    def online(self, timeout=3):
        try:
            status, _ = self._request("GET", "system_stats",
                                      timeout=timeout)
            return status == 200
        except ComfyError:
            return False

    def object_info(self):
        status, data = self._json("GET", "object_info", timeout=30)
        if status != 200 or not isinstance(data, dict):
            raise ComfyError("读取 ComfyUI 节点列表失败（HTTP %d），"
                             "请确认地址指向 ComfyUI 本体。" % status)
        return data

    def submit(self, prompt, client_id):
        status, data = self._json(
            "POST", "prompt",
            {"prompt": prompt, "client_id": client_id}, timeout=60)
        if status == 200 and data.get("prompt_id"):
            return data["prompt_id"]
        detail = ""
        node_errors = data.get("node_errors") or {}
        parts = []
        for nid, err in list(node_errors.items())[:4]:
            msgs = [str(e.get("message") or e.get("details") or "")
                    for e in (err.get("errors") or [])]
            parts.append("节点 %s：%s" % (nid, "；".join(m for m in msgs if m)
                                          or err.get("class_type", "")))
        if parts:
            detail = "（" + "；".join(parts) + "）"
        elif data.get("error"):
            err = data["error"]
            detail = "（%s）" % (err.get("message") if isinstance(err, dict)
                                 else err)
        raise ComfyError("ComfyUI 拒绝了这个工作流%s。"
                         "多半是缺节点或缺模型，补齐后点重试。" % detail)

    def queue(self):
        status, data = self._json("GET", "queue", timeout=15)
        if status != 200:
            raise ComfyError("查询 ComfyUI 队列失败（HTTP %d）。" % status)
        return data

    def history(self, prompt_id):
        status, data = self._json(
            "GET", "history/" + urllib.parse.quote(prompt_id), timeout=15)
        if status != 200:
            raise ComfyError("查询 ComfyUI 结果失败（HTTP %d）。" % status)
        entry = data.get(prompt_id) if isinstance(data, dict) else None
        return entry if isinstance(entry, dict) else None

    def view(self, filename, subfolder="", type_="output"):
        qs = urllib.parse.urlencode(
            {"filename": filename, "subfolder": subfolder,
             "type": type_})
        status, raw = self._request("GET", "view?" + qs, timeout=120)
        if status != 200 or not raw:
            raise ComfyError("从 ComfyUI 下载生成图失败（HTTP %d）。" % status)
        return raw

    def interrupt(self):
        try:
            self._request("POST", "interrupt", {}, timeout=10)
        except ComfyError:
            pass

    def delete_queued(self, prompt_ids):
        try:
            self._request("POST", "queue",
                          {"delete": list(prompt_ids)}, timeout=10)
        except ComfyError:
            pass


def history_error(entry):
    """Chinese error text from a finished-but-failed history entry,
    or '' when it completed (or has no usable status)."""
    status = (entry or {}).get("status") or {}
    if status.get("status_str") == "success" or \
            status.get("completed"):
        return ""
    msgs = []
    for item in status.get("messages") or []:
        if isinstance(item, (list, tuple)) and len(item) == 2 and \
                item[0] == "execution_error" and isinstance(item[1], dict):
            d = item[1]
            msgs.append("%s：%s" % (d.get("node_type") or d.get("node_id")
                                    or "节点",
                                    d.get("exception_message") or "执行出错"))
    if msgs:
        return "ComfyUI 执行失败（%s）。修好后点重试。" % "；".join(msgs[:3])
    if status.get("status_str") == "error":
        return "ComfyUI 执行失败（没有给出细节）。修好后点重试。"
    return ""


def history_outputs(entry):
    """[(filename, subfolder, type)] image outputs of a history entry."""
    out = []
    for node_out in ((entry or {}).get("outputs") or {}).values():
        if not isinstance(node_out, dict):
            continue
        for img in node_out.get("images") or []:
            if isinstance(img, dict) and img.get("filename"):
                out.append((img["filename"], img.get("subfolder") or "",
                            img.get("type") or "output"))
    return out


def queue_state(queue_data, prompt_id):
    """'running' | 'queued' | '' for a prompt id in /queue data."""
    for key, label in (("queue_running", "running"),
                       ("queue_pending", "queued")):
        for item in (queue_data or {}).get(key) or []:
            # queue items: [number, prompt_id, prompt, extra, outputs]
            if isinstance(item, (list, tuple)) and len(item) > 1 and \
                    item[1] == prompt_id:
                return label
    return ""
