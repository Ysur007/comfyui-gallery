#!/usr/bin/env python3
"""AI 修图工具箱 (Group C): upscale / outpaint / bg-remove / inpaint.

Runs replaceable ComfyUI API-format workflow templates from
templates/edit/*.json against one of the configured ComfyUI sources
(Settings -> ComfyUI 地址), then ingests the result as a NEW gallery
image linked to its parent (parent_id / edit_of / edit_tool). The
original file is only ever read, never modified.

Shared job contract (Group A owns jobs.py + the job-center UI; this
module codes against the contract and the coordinator integrates):

    job = {id, type: 'edit', status: queued|running|done|failed|cancelled,
           source_image_id, result_image_ids: [], progress, label, error,
           created_at, updated_at, params: {tool, ...}}
    GET  /api/jobs
    POST /api/jobs/{id}/cancel | /retry

If a real jobs.py is importable its helpers are used when they expose a
compatible surface (create_job/update_job/get_job/list_jobs); otherwise
the clearly-marked local shim below (persisted to jobs.json) provides
exactly the same shape so this branch is testable standalone.
INTEGRATION: delete _ShimJobStore + the fallback branch once Group A's
jobs.py lands, and point _store() at it.
"""
import copy, json, os, re, secrets, threading, time
import urllib.error, urllib.parse, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
TEMPLATES_DIR = os.path.join(BASE, "templates", "edit")
JOBS_FILE = os.path.join(BASE, "jobs.json")  # shim only; see above

POLL_INTERVAL = float(os.environ.get("GALLERY_EDIT_POLL", "1.0"))
JOB_TIMEOUT = float(os.environ.get("GALLERY_EDIT_TIMEOUT", "900"))
HTTP_TIMEOUT = float(os.environ.get("GALLERY_EDIT_HTTP_TIMEOUT", "30"))

TOOLS = {
    "upscale": {"label": "高清修复", "template": "upscale.json",
                "desc": "放大并修复细节，生成一张新的高清图"},
    "outpaint": {"label": "扩图", "template": "outpaint.json",
                 "desc": "向选定方向扩展画面并补全内容"},
    "bgremove": {"label": "抠图换背景", "template": "bgremove.json",
                 "desc": "抠出主体，换成透明 / 纯色 / 另一张图背景"},
    "inpaint": {"label": "去水印", "template": "inpaint.json",
                "desc": "整图重绘修复水印、文字与瑕疵（免蒙版）"},
}
# bgremove picks a graph variant per background mode (a placeholder
# cannot switch graph topology).
BG_TEMPLATES = {"color": "bgremove.json",
                "transparent": "bgremove_transparent.json",
                "image": "bgremove_image.json"}

MODEL_INPUT_KEYS = ("ckpt_name", "model_name", "lora_name", "vae_name",
                    "clip_name", "unet_name", "control_net_name",
                    "upscale_model_name", "style_model_name")

# Context injected by app.py (avoids a circular import):
#   sources() -> list of {id,name,url,enabled}
#   find_item(image_id) -> item dict | None
#   item_bytes(item) -> bytes of the original (read-only)
#   ingest_result(orig_name, data, parent_item, tool, job_id) -> item
_CTX = {}
def init(ctx):
    _CTX.update(ctx)

class EditError(RuntimeError):
    """User-facing error; status is the HTTP status to answer with."""
    def __init__(self, message, status=400, missing=None):
        super().__init__(message)
        self.status = status
        self.missing = missing  # {nodes:[...], models:[...]} for preflight

# ------------------------------------------------------------------ jobs
# INTEGRATION SHIM (remove when Group A's jobs.py lands): same job shape
# and state machine as the shared contract, persisted to jobs.json.
class _ShimJobStore:
    def __init__(self):
        self.lock = threading.Lock()
        self.jobs = {}
        try:
            with open(JOBS_FILE, encoding="utf-8") as f:
                for j in json.load(f):
                    if isinstance(j, dict) and j.get("id"):
                        # a job left running by a previous process can
                        # never finish; surface it as failed/retryable
                        if j.get("status") in ("queued", "running"):
                            j["status"] = "failed"
                            j["error"] = "图库服务重启，任务中断，可重试"
                        self.jobs[j["id"]] = j
        except Exception:
            pass
        self._save_locked()

    def _save_locked(self):
        try:
            tmp = JOBS_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(sorted(self.jobs.values(),
                                 key=lambda j: j.get("created_at", 0)),
                          f, ensure_ascii=False)
            os.replace(tmp, JOBS_FILE)
        except OSError:
            pass

    def create(self, job):
        with self.lock:
            self.jobs[job["id"]] = job
            self._save_locked()
            return copy.deepcopy(job)

    def update(self, job_id, **fields):
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                return None
            job.update(fields)
            job["updated_at"] = int(time.time())
            self._save_locked()
            return copy.deepcopy(job)

    def get(self, job_id):
        with self.lock:
            job = self.jobs.get(job_id)
            return copy.deepcopy(job) if job else None

    def list(self):
        with self.lock:
            return copy.deepcopy(sorted(
                self.jobs.values(),
                key=lambda j: j.get("created_at", 0), reverse=True))

class _JobsPyAdapter:
    """Use Group A's jobs.py when present and compatible."""
    def __init__(self, mod):
        self.mod = mod
    def create(self, job):
        return self.mod.create_job(job)
    def update(self, job_id, **fields):
        return self.mod.update_job(job_id, **fields)
    def get(self, job_id):
        return self.mod.get_job(job_id)
    def list(self):
        return self.mod.list_jobs()

_store_singleton = None
_store_lock = threading.Lock()
def _store():
    global _store_singleton
    with _store_lock:
        if _store_singleton is None:
            try:
                import jobs as _jobs_mod  # Group A; may not exist yet
                if all(hasattr(_jobs_mod, n) for n in
                       ("create_job", "update_job", "get_job", "list_jobs")):
                    _store_singleton = _JobsPyAdapter(_jobs_mod)
            except Exception:
                pass
            if _store_singleton is None:
                _store_singleton = _ShimJobStore()
        return _store_singleton

def list_jobs():
    return _store().list()

def get_job(job_id):
    return _store().get(job_id)

# ------------------------------------------------------------- validation
def _num(v, lo, hi, name, integer=False):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise EditError("%s 必须是数字" % name)
    if integer:
        if int(v) != v:
            raise EditError("%s 必须是整数" % name)
        v = int(v)
    if not lo <= v <= hi:
        raise EditError("%s 必须在 %s–%s 之间" % (name, lo, hi))
    return v

def _text(v, name, limit=500):
    if v is None:
        return ""
    if not isinstance(v, str):
        raise EditError("%s 必须是文字" % name)
    v = v.strip()
    if len(v) > limit:
        raise EditError("%s 最多 %d 字" % (name, limit))
    return v

def validate_submit(body):
    """Returns (tool, source_image_id, source_id, clean_params)."""
    if not isinstance(body, dict):
        raise EditError("请求格式不对")
    unknown = set(body) - {"tool", "source_image_id", "source_id", "params"}
    if unknown:
        raise EditError("未知字段：%s" % ", ".join(sorted(unknown)))
    tool = body.get("tool")
    if tool not in TOOLS:
        raise EditError("tool 必须是 %s 之一" % "/".join(sorted(TOOLS)))
    sid = body.get("source_image_id")
    if not isinstance(sid, str) or not re.fullmatch(r"[0-9a-fA-F]{8,64}", sid or ""):
        raise EditError("source_image_id 不对")
    source_id = body.get("source_id") or ""
    if not isinstance(source_id, str) or len(source_id) > 64:
        raise EditError("source_id 不对")
    raw = body.get("params") or {}
    if not isinstance(raw, dict):
        raise EditError("params 必须是对象")
    allowed = {"seed", "prompt"}
    if tool == "upscale":
        allowed |= {"scale", "denoise"}
    elif tool == "outpaint":
        allowed |= {"direction", "amount", "denoise"}
    elif tool == "bgremove":
        allowed |= {"bg_mode", "bg_color", "bg_image_id"}
    elif tool == "inpaint":
        allowed |= {"denoise"}
    unknown = set(raw) - allowed
    if unknown:
        raise EditError("未知参数：%s" % ", ".join(sorted(unknown)))
    p = {"tool": tool}
    if raw.get("seed") is not None:
        p["seed"] = _num(raw["seed"], 0, 2**31 - 1, "seed", integer=True)
    else:
        p["seed"] = secrets.randbelow(2**31 - 1)
    p["prompt"] = _text(raw.get("prompt"), "prompt")
    if tool == "upscale":
        p["scale"] = _num(raw.get("scale", 2), 1.25, 4, "scale")
        p["denoise"] = _num(raw.get("denoise", 0.35), 0, 1, "denoise")
    elif tool == "outpaint":
        direction = raw.get("direction", "all")
        if direction not in ("left", "right", "top", "bottom", "all"):
            raise EditError("direction 必须是 left/right/top/bottom/all")
        p["direction"] = direction
        p["amount"] = _num(raw.get("amount", 256), 64, 1024, "amount",
                           integer=True)
        p["denoise"] = _num(raw.get("denoise", 0.85), 0.5, 1, "denoise")
    elif tool == "bgremove":
        mode = raw.get("bg_mode", "color")
        if mode not in BG_TEMPLATES:
            raise EditError("bg_mode 必须是 transparent/color/image")
        p["bg_mode"] = mode
        color = raw.get("bg_color") or "#ffffff"
        if not isinstance(color, str) or \
                not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise EditError("bg_color 必须是 #RRGGBB")
        p["bg_color"] = color.lower()
        bg_id = raw.get("bg_image_id") or ""
        if mode == "image":
            if not isinstance(bg_id, str) or \
                    not re.fullmatch(r"[0-9a-fA-F]{8,64}", bg_id):
                raise EditError("换背景图时必须选一张背景图（bg_image_id）")
            if bg_id == sid:
                raise EditError("背景图不能和原图是同一张")
        p["bg_image_id"] = bg_id
    elif tool == "inpaint":
        p["denoise"] = _num(raw.get("denoise", 0.8), 0.3, 1, "denoise")
    return tool, sid, source_id, p

# -------------------------------------------------------------- templates
def template_name(tool, params):
    if tool == "bgremove":
        return BG_TEMPLATES[params.get("bg_mode", "color")]
    return TOOLS[tool]["template"]

def load_template(tool, params):
    """Returns (workflow_dict, manifest). A template file is either
    {manifest:{...}, workflow:{...}} or a bare ComfyUI API workflow
    (what ComfyUI's 'Save (API Format)' produces) — the latter is how
    users drop in their own workflow; requirements are then derived
    from the graph itself."""
    name = template_name(tool, params)
    path = os.path.join(TEMPLATES_DIR, name)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise EditError("修图模板缺失：templates/edit/%s" % name, 500)
    except Exception as e:
        raise EditError("修图模板 templates/edit/%s 读不了：%s" % (name, e), 500)
    if isinstance(data, dict) and isinstance(data.get("workflow"), dict):
        workflow, manifest = data["workflow"], data.get("manifest") or {}
    else:
        workflow, manifest = data, {}
    if not isinstance(workflow, dict) or not workflow:
        raise EditError("修图模板 templates/edit/%s 不是有效的工作流" % name, 500)
    return workflow, manifest

def template_requirements(workflow, manifest):
    """(required node classes, required models [{node,input,name}])."""
    nodes = set(manifest.get("required_nodes") or [])
    models = []
    seen = set()
    for m in manifest.get("required_models") or []:
        if isinstance(m, dict) and m.get("node") and m.get("name"):
            key = (m["node"], m.get("input", ""), m["name"])
            if key not in seen:
                seen.add(key)
                models.append({"node": m["node"],
                               "input": m.get("input", ""),
                               "name": m["name"]})
    for node in workflow.values():
        if not isinstance(node, dict):
            continue
        cls = node.get("class_type")
        if cls:
            nodes.add(cls)
        for key, val in (node.get("inputs") or {}).items():
            if key in MODEL_INPUT_KEYS and isinstance(val, str) \
                    and val and "{" not in val and cls:
                k = (cls, key, val)
                if k not in seen:
                    seen.add(k)
                    models.append({"node": cls, "input": key, "name": val})
    return sorted(nodes), models

_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
def substitute(obj, values):
    """Replace {name} placeholders. A string that is exactly one
    placeholder keeps the value's JSON type (numbers stay numbers);
    embedded placeholders are string-substituted."""
    if isinstance(obj, dict):
        return {k: substitute(v, values) for k, v in obj.items()}
    if isinstance(obj, list):
        return [substitute(v, values) for v in obj]
    if isinstance(obj, str):
        m = _PLACEHOLDER.fullmatch(obj)
        if m and m.group(1) in values:
            return values[m.group(1)]
        return _PLACEHOLDER.sub(
            lambda mm: str(values.get(mm.group(1), mm.group(0))), obj)
    return obj

def placeholder_values(tool, params, item, image_name, bg_image_name=""):
    amount = params.get("amount", 0)
    direction = params.get("direction", "all")
    pad = {d: (amount if direction in ("all", d) else 0)
           for d in ("left", "right", "top", "bottom")}
    color = params.get("bg_color", "#ffffff")
    default_prompt = {
        "outpaint": "seamless continuation of the scene, same style",
        "inpaint": "clean image, remove watermark, text and logo, "
                   "natural texture, same style",
    }.get(tool, "")
    return {
        "image": image_name,
        "bg_image": bg_image_name,
        "seed": params.get("seed", 0),
        "scale": params.get("scale", 2),
        # shipped upscale graph runs a 4x model then scales back to the
        # requested factor
        "scale_by": round(params.get("scale", 2) / 4.0, 6),
        "denoise": params.get("denoise", 0.8),
        "amount": amount,
        "pad_left": pad["left"], "pad_right": pad["right"],
        "pad_top": pad["top"], "pad_bottom": pad["bottom"],
        "bg_color": color,
        "bg_color_int": int(color[1:], 16),
        "prompt": params.get("prompt") or default_prompt,
        "width": item.get("width") or 1024,
        "height": item.get("height") or 1024,
        "filename_prefix": "gallery-edit-%s" % tool,
    }

# ------------------------------------------------------------ ComfyUI API
def pick_source(source_id=""):
    sources = [s for s in (_CTX.get("sources") or (lambda: []))()
               if s.get("enabled", True) and s.get("url")]
    if not sources:
        raise EditError("还没有可用的 ComfyUI 地址：先到设置 → ComfyUI "
                        "地址添加并启用一个", 409)
    if source_id:
        for s in sources:
            if s.get("id") == source_id:
                return s
        raise EditError("选的 ComfyUI 地址不存在或已停用", 404)
    return sources[0]

def _base(source):
    url = source["url"]
    return url if url.endswith("/") else url + "/"

def _http(source, method, path, body=None, data=None, ctype=None,
          timeout=None):
    url = _base(source) + path
    headers = {}
    if ctype:
        headers["Content-Type"] = ctype
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout or HTTP_TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:500]
        except Exception:
            pass
        raise EditError("ComfyUI 返回 %d（%s）：%s" %
                        (e.code, path, _comfy_detail(detail)), 502)
    except Exception as e:
        raise EditError("ComfyUI 连不上（%s）：%s。检查 notebook 是否"
                        "开着、地址是否还有效" %
                        (source.get("name") or _base(source), e), 502)

def _comfy_detail(detail):
    """Pull the human part out of a ComfyUI error body."""
    try:
        d = json.loads(detail)
        err = d.get("error") or {}
        if isinstance(err, dict) and err.get("message"):
            extra = err.get("details") or ""
            return (err["message"] + ("：" + extra if extra else ""))[:300]
        node_errors = d.get("node_errors") or {}
        msgs = []
        for node_id, ne in node_errors.items():
            for e in (ne.get("errors") or []):
                msgs.append("节点 %s %s" % (node_id, e.get("message", "")))
        if msgs:
            return "；".join(msgs)[:300]
    except Exception:
        pass
    return detail.strip()[:300] or "无详情"

def _http_json(source, method, path, obj=None, timeout=None):
    data = json.dumps(obj).encode() if obj is not None else None
    _status, raw = _http(source, method, path, data=data,
                         ctype="application/json" if data else None,
                         timeout=timeout)
    try:
        return json.loads(raw or b"{}")
    except Exception:
        raise EditError("ComfyUI 返回了看不懂的数据（%s）" % path, 502)

def preflight(source, tool, params):
    """Check the template's node classes + model names against
    GET /object_info. Returns {ok, missing:{nodes,models}, source}.
    Raises EditError(502) when ComfyUI is unreachable — never a bare
    ComfyUI error, and no job is created on missing requirements."""
    workflow, manifest = load_template(tool, params)
    req_nodes, req_models = template_requirements(workflow, manifest)
    info = _http_json(source, "GET", "object_info")
    if not isinstance(info, dict):
        raise EditError("ComfyUI /object_info 返回异常", 502)
    missing_nodes = [n for n in req_nodes if n not in info]
    missing_models = []
    for m in req_models:
        node_info = info.get(m["node"])
        if not node_info:
            continue  # already reported as a missing node
        options = None
        try:
            spec = ((node_info.get("input") or {}).get("required") or {}) \
                .get(m["input"])
            if isinstance(spec, list) and spec and isinstance(spec[0], list):
                options = spec[0]
        except Exception:
            options = None
        if options is not None and m["name"] not in options and \
                os.path.basename(m["name"]) not in \
                [os.path.basename(str(o)) for o in options]:
            missing_models.append(m)
    missing = {"nodes": missing_nodes, "models": missing_models}
    return {"ok": not missing_nodes and not missing_models,
            "missing": missing,
            "required_nodes": req_nodes,
            "required_models": req_models,
            "source": {"id": source.get("id"), "name": source.get("name")}}

def missing_message(tool, missing):
    parts = []
    if missing["nodes"]:
        parts.append("缺节点：" + "、".join(missing["nodes"]))
    if missing["models"]:
        parts.append("缺模型：" + "、".join(
            "%s（%s 的 %s）" % (m["name"], m["node"], m["input"])
            for m in missing["models"]))
    return ("ComfyUI 里还不能跑「%s」——%s。装好后重试，或换成你自己的"
            "工作流模板（templates/edit/README.md）" %
            (TOOLS[tool]["label"], "；".join(parts)))

def tools_payload():
    sources = [{"id": s.get("id"), "name": s.get("name"),
                "enabled": bool(s.get("enabled", True)),
                "status": s.get("status", "unknown")}
               for s in (_CTX.get("sources") or (lambda: []))()]
    return {"tools": [{"id": k, "label": v["label"], "desc": v["desc"]}
                      for k, v in TOOLS.items()],
            "sources": sources}

# ---------------------------------------------------------------- worker
_cancel_flags = {}
_cancel_lock = threading.Lock()

def _upload_image(source, filename, data):
    boundary = "----galleryedit" + secrets.token_hex(8)
    body = b"".join([
        ("--%s\r\nContent-Disposition: form-data; name=\"image\"; "
         "filename=\"%s\"\r\nContent-Type: application/octet-stream\r\n\r\n"
         % (boundary, filename)).encode(), data,
        ("\r\n--%s\r\nContent-Disposition: form-data; name=\"overwrite\""
         "\r\n\r\ntrue\r\n--%s\r\nContent-Disposition: form-data; "
         "name=\"type\"\r\n\r\ninput\r\n--%s--\r\n"
         % (boundary, boundary, boundary)).encode()])
    _status, raw = _http(source, "POST", "upload/image", data=body,
                         ctype="multipart/form-data; boundary=%s" % boundary,
                         timeout=max(HTTP_TIMEOUT, 120))
    try:
        d = json.loads(raw or b"{}")
    except Exception:
        d = {}
    name = d.get("name") or filename
    sub = d.get("subfolder") or ""
    return (sub + "/" + name) if sub else name

def _history_outputs(entry):
    outs = []
    for node_out in (entry.get("outputs") or {}).values():
        for img in (node_out.get("images") or []):
            if img.get("filename"):
                outs.append(img)
    return outs

def _run_job(job_id):
    store = _store()
    job = store.get(job_id)
    if not job:
        return
    tool = job["params"]["tool"]
    label = TOOLS[tool]["label"]
    def cancelled():
        with _cancel_lock:
            return bool(_cancel_flags.get(job_id))
    try:
        if cancelled():
            store.update(job_id, status="cancelled", label="已取消",
                         progress=0)
            return
        source = pick_source(job["params"].get("source_id", ""))
        item = _CTX["find_item"](job["source_image_id"])
        if not item or item.get("deleted_at"):
            raise EditError("原图已不在图库里", 404)
        store.update(job_id, status="running", progress=10,
                     label="%s：上传原图到 ComfyUI" % label, error="")
        ext = os.path.splitext(item.get("relpath") or ".png")[1] or ".png"
        image_name = _upload_image(
            source, "gallery-%s%s" % (item["id"], ext),
            _CTX["item_bytes"](item))
        bg_name = ""
        if tool == "bgremove" and job["params"].get("bg_mode") == "image":
            bg_item = _CTX["find_item"](job["params"]["bg_image_id"])
            if not bg_item or bg_item.get("deleted_at"):
                raise EditError("背景图已不在图库里", 404)
            bg_ext = os.path.splitext(bg_item.get("relpath") or ".png")[1] \
                or ".png"
            bg_name = _upload_image(
                source, "gallery-bg-%s%s" % (bg_item["id"], bg_ext),
                _CTX["item_bytes"](bg_item))
        if cancelled():
            store.update(job_id, status="cancelled", label="已取消")
            return
        workflow, _manifest = load_template(tool, job["params"])
        graph = substitute(workflow, placeholder_values(
            tool, job["params"], item, image_name, bg_name))
        store.update(job_id, progress=25,
                     label="%s：已提交，ComfyUI 生成中" % label)
        resp = _http_json(source, "POST", "prompt",
                          {"prompt": graph,
                           "client_id": "gallery-edit-%s" % job_id})
        prompt_id = resp.get("prompt_id")
        if not prompt_id:
            node_errors = resp.get("node_errors") or {}
            raise EditError("ComfyUI 没接受这个工作流：%s" %
                            _comfy_detail(json.dumps(resp)), 502)
        store.update(job_id, progress=40,
                     params={**job["params"], "prompt_id": prompt_id})
        deadline = time.time() + JOB_TIMEOUT
        entry = None
        while time.time() < deadline:
            if cancelled():
                # best effort: drop from queue / interrupt current run
                try:
                    _http_json(source, "POST", "queue",
                               {"delete": [prompt_id]}, timeout=5)
                except Exception:
                    pass
                try:
                    _http(source, "POST", "interrupt", data=b"{}",
                          ctype="application/json", timeout=5)
                except Exception:
                    pass
                store.update(job_id, status="cancelled", label="已取消",
                             progress=0)
                return
            hist = _http_json(source, "GET", "history/" + prompt_id)
            entry = hist.get(prompt_id) if isinstance(hist, dict) else None
            if entry:
                status = entry.get("status") or {}
                if status.get("status_str") == "error":
                    msg = ""
                    for kind, payload in status.get("messages") or []:
                        if kind == "execution_error" and \
                                isinstance(payload, dict):
                            msg = payload.get("exception_message") or msg
                    raise EditError("ComfyUI 生成失败：%s" %
                                    (msg or "未知错误")[:300], 502)
                if _history_outputs(entry) or status.get("completed"):
                    break
                entry = None
            elapsed = JOB_TIMEOUT - (deadline - time.time())
            store.update(job_id, progress=min(
                90, 40 + int(elapsed / max(JOB_TIMEOUT, 1) * 50)))
            time.sleep(POLL_INTERVAL)
        if not entry:
            raise EditError("ComfyUI 生成超时（%d 秒），任务可重试；"
                            "notebook 可能还在跑，稍后刷新图库看看" %
                            int(JOB_TIMEOUT), 504)
        outputs = _history_outputs(entry)
        if not outputs:
            raise EditError("ComfyUI 跑完了但没有输出图片，检查模板的"
                            " SaveImage 节点", 502)
        if cancelled():
            store.update(job_id, status="cancelled", label="已取消",
                         progress=0)
            return
        store.update(job_id, progress=92, label="%s：取回结果入库" % label)
        result_ids = []
        for out in outputs:
            q = urllib.parse.urlencode({
                "filename": out["filename"],
                "subfolder": out.get("subfolder", ""),
                "type": out.get("type", "output")})
            _status, data = _http(source, "GET", "view?" + q,
                                  timeout=max(HTTP_TIMEOUT, 120))
            if not data:
                continue
            new_item = _CTX["ingest_result"](
                out["filename"], data, item, tool, job_id)
            if new_item and new_item.get("id") not in result_ids:
                result_ids.append(new_item["id"])
        if not result_ids:
            raise EditError("结果图取回失败（空文件）", 502)
        store.update(job_id, status="done", progress=100,
                     label="%s完成" % label, error="",
                     result_image_ids=result_ids)
    except EditError as e:
        store.update(job_id, status="failed", progress=0,
                     label="%s失败" % label, error=str(e))
    except Exception as e:  # never leave a job stuck in running
        store.update(job_id, status="failed", progress=0,
                     label="%s失败" % label, error="修图任务出错：%s" % e)
    finally:
        with _cancel_lock:
            _cancel_flags.pop(job_id, None)

def submit(body):
    """Validate + preflight synchronously (missing nodes/models or an
    offline ComfyUI answer immediately and NO job is created), then
    queue the job. Returns the job dict."""
    tool, sid, source_id, params = validate_submit(body)
    item = _CTX["find_item"](sid)
    if not item or item.get("deleted_at"):
        raise EditError("原图不存在", 404)
    if tool == "bgremove" and params.get("bg_mode") == "image":
        bg = _CTX["find_item"](params["bg_image_id"])
        if not bg or bg.get("deleted_at"):
            raise EditError("背景图不存在", 404)
    source = pick_source(source_id)
    params["source_id"] = source.get("id") or ""
    check = preflight(source, tool, params)
    if not check["ok"]:
        raise EditError(missing_message(tool, check["missing"]), 422,
                        missing=check["missing"])
    now = int(time.time())
    job = {"id": secrets.token_hex(8), "type": "edit", "status": "queued",
           "source_image_id": sid, "result_image_ids": [], "progress": 0,
           "label": "%s：排队中" % TOOLS[tool]["label"], "error": "",
           "created_at": now, "updated_at": now, "params": params}
    job = _store().create(job)
    threading.Thread(target=_run_job, args=(job["id"],),
                     daemon=True).start()
    return job

def cancel(job_id):
    job = _store().get(job_id)
    if not job:
        raise EditError("任务不存在", 404)
    if job["status"] not in ("queued", "running"):
        raise EditError("任务已经%s，不能取消" %
                        {"done": "完成", "failed": "失败",
                         "cancelled": "取消"}.get(job["status"],
                                                  job["status"]), 409)
    with _cancel_lock:
        _cancel_flags[job_id] = True
    if job["status"] == "queued":
        return _store().update(job_id, status="cancelled",
                               label="已取消", progress=0)
    return _store().update(job_id, label="正在取消…")

def retry(job_id):
    job = _store().get(job_id)
    if not job:
        raise EditError("任务不存在", 404)
    if job.get("type") != "edit":
        raise EditError("这个任务不是修图任务", 409)
    if job["status"] not in ("failed", "cancelled"):
        raise EditError("只有失败/取消的任务能重试", 409)
    tool = job["params"]["tool"]
    source = pick_source(job["params"].get("source_id", ""))
    check = preflight(source, tool, job["params"])
    if not check["ok"]:
        msg = missing_message(tool, check["missing"])
        _store().update(job_id, status="failed", error=msg,
                        label="%s失败" % TOOLS[tool]["label"])
        raise EditError(msg, 422, missing=check["missing"])
    with _cancel_lock:
        _cancel_flags.pop(job_id, None)
    job = _store().update(job_id, status="queued", progress=0, error="",
                          result_image_ids=[],
                          label="%s：排队中（重试）" % TOOLS[tool]["label"])
    threading.Thread(target=_run_job, args=(job_id,), daemon=True).start()
    return job
