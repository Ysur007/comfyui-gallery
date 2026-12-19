# sorrel 图库 API 文档

ComfyUI 图片图库的对外 REST API，版本 `v1`。

- **Base URL**：`https://gallery.example.com/api/v1`
  （旧入口 `https://gallery.example.com/gallery/api/v1` 等价可用）
- **OpenAPI**：`GET /api/v1/openapi.json`
- **本文档**：`GET /api/v1/docs`

## 鉴权

在图库 **设置 → API 接口** 里生成 API Key（只在生成时完整显示一次，服务器只存哈希）。
每个请求带上 Key，二选一：

```http
Authorization: Bearer gk_live_xxxxxxxxxxxxxxxx
```

```http
X-API-Key: gk_live_xxxxxxxxxxxxxxxx
```

权限两档，生成时选定：

| 档位 | 说明 |
|---|---|
| 只读 `read` | 所有 GET 查询与下载，外加只读浏览夸克文件夹的 `POST /quark/list`（路径放请求体，但绝不写远程，见下） |
| 读写 `write` | 只读全部 + 上传、改标签/分类/收藏/评分、删图、批量操作、回收站恢复/彻底删除、触发拉图、生成/管理发布包、收藏提示词、创建/撤销分享链接、夸克建文件夹/同步 |

只读 Key 调用写接口返回 `403`（`POST /quark/list` 是唯一的只读 POST 例外）。
Key 泄露或不用了，在设置页吊销即刻失效。

免鉴权端点：`GET /health`、`GET /openapi.json`、`GET /docs`。

## 限流

每 Key **120 请求/分钟**（滑动窗口）。响应头带
`X-RateLimit-Limit` / `X-RateLimit-Remaining`；超限返回 `429` 并带
`Retry-After`（秒）。

## CORS

`/api/v1/*` 允许任意来源跨域（`Access-Control-Allow-Origin: *`，含
`OPTIONS` 预检），方便浏览器端调用。注意：不要把读写 Key 写进公开网页代码，
浏览器端请用只读 Key。

## 错误格式

所有错误统一为：

```json
{"error": {"code": "not_found", "message": "image not found"}}
```

| 状态码 | code | 含义 |
|---|---|---|
| 400 | `bad_request` | 参数错误（缺字段、格式不对） |
| 401 | `unauthorized` | 缺 Key 或 Key 无效 |
| 403 | `forbidden` | 只读 Key 调用写接口 |
| 404 | `not_found` / `gone` | 资源不存在 / 文件已不可用 |
| 409 | `not_configured` / `conflict` | 夸克备份未配置 / 远程文件夹已存在 |
| 422 | `upstream_error` / `ai_failed` / `build_failed` | 原图拉取、AI 文案或打包失败 |
| 429 | `rate_limited` | 超过限流，看 `Retry-After` |
| 500 | `internal_error` | 服务器内部错误 |

## 端点一览

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/health` | 免鉴权 | 健康检查 |
| GET | `/images` | 只读 | 图片列表（分页/搜索/筛选/排序） |
| GET | `/images/{id}` | 只读 | 图片详情 |
| GET | `/images/{id}/file?variant=thumb\|preview\|original[&metadata=strip]` | 只读 | 下载图片（`metadata=strip` 为去元数据原图） |
| POST | `/images` | 读写 | 上传图片（multipart） |
| PATCH | `/images/{id}` | 读写 | 改标签/分类/收藏/评分/收藏分组 |
| DELETE | `/images/{id}` | 读写 | 移入回收站（30 天可恢复） |
| POST | `/images/batch-delete` | 读写 | 批量移入回收站 |
| POST | `/images/batch-patch` | 读写 | 批量改标签/分类/收藏/评分/收藏分组 |
| POST | `/images/batch-zip` | 读写 | 批量下载 ZIP（可去元数据） |
| GET | `/trash` | 只读 | 回收站列表（含删除时间/剩余天数） |
| POST | `/trash/{id}/restore` | 读写 | 从回收站恢复 |
| DELETE | `/trash/{id}` | 读写 | 彻底删除回收站中一张图 |
| POST | `/trash/empty` | 读写 | 清空回收站（彻底删除全部） |
| GET | `/categories` | 只读 | 分类及数量 |
| GET | `/stats` | 只读 | 总数/收藏/分类分布/存储占用 |
| POST | `/refresh` | 读写 | 触发从 notebook 拉新图 |
| GET | `/refresh/status` | 只读 | 拉图状态 |
| GET | `/packages` | 只读 | 抖音发布包列表 |
| POST | `/packages` | 读写 | 生成发布包 |
| GET | `/packages/{id}` | 只读 | 发布包详情 |
| PATCH | `/packages/{id}` | 读写 | 改发布状态（`pending`/`published`） |
| DELETE | `/packages/{id}` | 读写 | 删除发布包（不影响原图） |
| POST | `/packages/{id}/regenerate` | 读写 | 重新生成文案（模板或 AI） |
| GET | `/packages/{id}/download` | 只读 | 下载发布包 ZIP（`?kind=all\|original\|watermark\|split` 分开下） |
| GET | `/packages/{id}/files/{image_id}/download` | 只读 | 单张下载（`?kind=original\|watermark\|split&side=left\|right`） |
| GET | `/packages/{id}/files/{image_id}/direct` | 只读 | 302 跳转 GitHub LFS 签名直连（加密原图 .enc） |
| GET | `/prompts` | 只读 | 提示词库（去重、计数、最近使用、是否收藏） |
| GET | `/prompt-favs` | 只读 | 收藏的提示词列表 |
| POST | `/prompt-favs` | 读写 | 收藏一条提示词（幂等添加） |
| DELETE | `/prompt-favs` | 读写 | 取消收藏（JSON 体或 `?prompt=`） |
| GET | `/shares` | 只读 | 分享链接列表（管理用，见下） |
| POST | `/shares` | 读写 | 创建分享链接（图片或发布包） |
| DELETE | `/shares/{id}` | 读写 | 撤销分享链接 |
| GET | `/images/changes?since=<ts>[&total=<n>]` | 只读 | 增量拉取新图（轮询用） |
| GET | `/favorite-groups` | 只读 | 收藏分组列表（含每组数量/未分组数） |
| POST | `/favorite-groups` | 读写 | 新建收藏分组 |
| PATCH | `/favorite-groups/{id}` | 读写 | 重命名收藏分组 / 调整顺序 |
| DELETE | `/favorite-groups/{id}` | 读写 | 删除分组（图片保留且仍收藏） |
| POST | `/favorite-groups/{id}/images` | 读写 | 批量把图片加入分组（自动收藏） |
| DELETE | `/favorite-groups/{id}/images` | 读写 | 批量把图片移出分组（仍收藏） |
| GET | `/groups` | 只读 | 相似图分组（与网页端同一规则）+ 单图 id |
| GET | `/storage` | 只读 | 存储明细（各部分字节/配额/占比/最近备份） |
| GET | `/sources/status` | 只读 | ComfyUI 来源实例与拉图状态（无 token） |
| GET | `/backup/status` | 只读 | 最近一次备份任务报告 |
| GET | `/quark/status` | 只读 | 夸克备份状态（默认/上次目录、同步结果；无任何凭据） |
| POST | `/quark/list` | 只读 | 浏览夸克远程文件夹（只读，绝不创建） |
| POST | `/quark/mkdir` | 读写 | 在夸克远程新建一个文件夹 |
| POST | `/quark/sync` | 读写 | 把选定图片同步到夸克（明文、已去元数据） |
| GET | `/quark/sync/status` | 只读 | 夸克同步进度/最近结果（含当前同步任务） |
| GET | `/sync/jobs` | 只读 | 同步进度列表（夸克 + GitHub，最新在前） |
| GET | `/sync/jobs/{id}` | 只读 | 单个同步任务进度（百分比/当前文件/速度/ETA/逐文件结果） |
| POST | `/packages/{id}/sync-quark` | 读写 | 把发布包原图同步到夸克（手动，去元数据） |
| POST | `/images/{id}/ai-tag` | 读写 | AI 打标一张图（合并标签、备注建议） |
| POST | `/ai-tag/batch` | 读写 | 批量 AI 打标 `{ids}`（≤50 张，异步 job） |
| GET | `/ai-tag/batch/{job_id}` | 只读 | 批量打标进度/结果 |
| POST | `/semantic/search` | 只读 | 语义搜索 `{query, limit?}` 或相似图 `{image_id, limit?}` |
| GET | `/semantic/status` | 只读 | 语义搜索状态（开关/已索引数/重建进度，无密钥） |
| POST | `/semantic/rebuild` | 读写 | 重建语义索引（异步 job，进度看 `/semantic/status`） |

## 图片对象

```json
{
  "id": "a358f784a1772d10",
  "filename": "T4_00003_.png",
  "category": "动漫",
  "tags": ["surreal6b"],
  "width": 3840, "height": 2176, "size": 11070052,
  "prompt": "a girl in a surreal landscape...",
  "model": "krea2_turbo_int8", "loras": ["style-lora"],
  "lora_details": [{"name": "style-lora.safetensors",
                    "strength_model": 0.8, "strength_clip": 0.6}],
  "seed": 123456, "steps": 8, "cfg": 1.0, "sampler": "euler",
  "favorite": false,
  "group_ids": [],
  "rating": 0,
  "evaluation": "",
  "note": "",
  "ai_tagged_at": null,
  "ai_note_suggestion": null,
  "date": "2026-12-14",
  "created_at": 1765720000,
  "urls": {
    "thumb": "https://gallery.example.com/api/v1/images/a358f784a1772d10/file?variant=thumb",
    "preview": "https://gallery.example.com/api/v1/images/a358f784a1772d10/file?variant=preview",
    "original": "https://gallery.example.com/api/v1/images/a358f784a1772d10/file?variant=original",
    "original_clean": "https://gallery.example.com/api/v1/images/a358f784a1772d10/file?variant=original&metadata=strip"
  }
}
```

`group_ids` 是图片所属的收藏分组 id 列表（一张图可属于多个分组，见下「收藏分组」）。

`loras` 是去重后的 LoRA 名字列表（筛选/统计用）；`lora_details` 是每次出现的
明细 `[{name, strength_model, strength_clip}]`，权重未知（连线引用/旧图无本地
原图）时为 `null`。rgthree Power Lora Loader 中 `on=false` 的条目不计入。
`ai_tagged_at` 是上次 AI 打标的 Unix 秒（没打过为 `null`）；
`evaluation` 是用户自己写的评价（2026-12-18.3 前的旧备注已自动迁移到这里），
`note` 是新备注，AI 打标生成的内容只写 `note`、不写 `evaluation`；两者都是
私有字段，不出现在公开分享页。`ai_note_suggestion` 是 AI 生成但尚未被采用的
备注建议（无则 `null`），采用时把建议写入/追加到 `note` 并传
`{"note": "<合并后的备注>", "ai_note_suggestion": null}`（网页端采用会自动
追加、不覆盖已有备注）、传 `{"ai_note_suggestion": null}` 忽略。
`urls` 里的链接同样需要带 Key 才能访问（不是公开直链）。
`original` 为原图（服务端自动从加密的 GitHub LFS 拉取解密）；
`original_clean` 为去掉元数据的原图（见下）；
`preview` 为 1600px 预览图；`thumb` 为缩略图。

## 端点详情

### GET /health

```bash
curl https://gallery.example.com/api/v1/health
# {"ok": true, "service": "sorrel-gallery", "version": "v1", "time": 1765720000}
```

### GET /images

查询参数：

| 参数 | 说明 |
|---|---|
| `page` | 页码，从 1 开始，默认 1 |
| `page_size` | 每页条数，默认 50，最大 200 |
| `q` | 关键词，匹配提示词/文件名/标签/评价/备注/模型名 |
| `has_evaluation` | `1` 只看有评价，`0` 只看无评价 |
| `has_note` | `1` 只看有备注，`0` 只看无备注 |
| `category` | 分类名，如 `动漫` |
| `favorite` | `1` 只看收藏 |
| `rejected` | `1` 只看废图，`0` 隐藏废图 |
| `group_id` | 收藏分组 id，只看该组图片；`none` = 已收藏但未分组；未知 id 返回 404 |
| `min_rating` | 只看评分 ≥ 该值（0-5）；`sort=rating_desc` 按评分排序 |
| `rating` | 只看评分恰好等于该值（0-5） |
| `unrated` | `1` 只看未评分（评分 0）；与 `rating`/`min_rating` > 0 同时传返回 400 |
| `model` | 模型名精确匹配，如 `flux1-dev.safetensors` |
| `lora` | LoRA 名精确匹配（图含该 LoRA 即命中） |
| `tag` | 标签精确匹配 |
| `platform` | 出图平台精确匹配（`openi`/`baidu`/`tencent`/`pixai`/`modelscope`/`other`）；无平台字段的存量图按 `openi` 计 |
| `orientation` | `landscape` 横图 / `portrait` 竖图 / `square` 方图（宽高比在 1 的 ±5% 内算方图，与网页端一致；无尺寸信息的图不命中） |
| `min_long_edge` | 长边（max(宽,高)）≥ 该像素值，正整数 |
| `date_from` / `date_to` | 日期范围 `YYYY-MM-DD`（含两端） |
| `sort` | `newest`（默认）/ `oldest` / `size_desc` / `size_asc` / `rating_desc` |

```bash
curl -H "Authorization: Bearer $KEY" \
  "https://gallery.example.com/api/v1/images?page=1&page_size=20&category=动漫&q=surreal"
```

以上筛选可任意组合（AND）。非法参数值（`orientation` 不在枚举内、`min_long_edge` 非正整数、`rating`/`min_rating` 超出 0-5、`sort` 不在枚举内、日期不是 `YYYY-MM-DD` 等）返回 `400`。

响应：`{"items": [图片对象...], "page": 1, "page_size": 20, "total": 76, "total_pages": 4}`

### GET /images/{id}

返回 `{"item": 图片对象}`。

### GET /images/{id}/file

`variant=thumb|preview|original`，默认 `original`（带附件文件名下载）。

`metadata=keep|strip`（默认 `keep`，仅 `variant=original` 时可用，
其它 variant 带 `metadata=strip` 或非法值返回 `400`）：

- `keep`：原图逐字节下载，含 ComfyUI 提示词/工作流与 EXIF。
- `strip`：去掉元数据的原图。无损容器级清理（PNG 去
  tEXt/iTXt/zTXt/eXIf/tIME，JPEG 去 APP1/APP13/COM，WebP 去
  EXIF/XMP chunk），不重编码、像素与尺寸不变，附件文件名为
  原名加 `_clean` 后缀（如 `T4_00003__clean.png`）。图库里保存的
  原图不受影响。只读 Key 即可下载。

```bash
# 原图（含元数据）
curl -H "Authorization: Bearer $KEY" -o out.png \
  "https://gallery.example.com/api/v1/images/a358f784a1772d10/file?variant=original"
# 去元数据原图
curl -H "Authorization: Bearer $KEY" -OJ \
  "https://gallery.example.com/api/v1/images/a358f784a1772d10/file?variant=original&metadata=strip"
```

注：夸克网盘同步（网页端手动同步，非 API v1 端点）上传的也是
去元数据后的明文原图，规则与 `metadata=strip` 相同。

### POST /images（读写）

`multipart/form-data`，字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `file` | 是 | 图片或 MP4 视频文件（png/jpg/webp/gif/mp4） |
| `tags` | 否 | 逗号分隔标签 |
| `category` | 否 | 分类，缺省按提示词自动分类 |
| `platform` | 否 | 出图平台：`openi`/`baidu`/`tencent`/`pixai`/`modelscope`/`other`，缺省 `openi`；重复图重传时以新值为准 |
| `prompt` | 否 | 提示词，缺省从 PNG 元数据解析 |

视频条目带 `kind: "video"` 与 `duration`（秒），宽高自动解析；`variant=thumb/preview` 返回首帧图（无 ffmpeg 时为占位图），`variant=original` 默认内联播放（支持 Range，加 `download=1` 则附件下载）。

按内容哈希去重：重复上传返回 `200` 且 `"duplicate": true`（若原图在回收站会
自动恢复，`restored_from_trash: true`）；新图返回 `201`。

```bash
curl -H "Authorization: Bearer $KEY" \
  -F file=@image.png -F tags=测试,api \
  https://gallery.example.com/api/v1/images
```

### PATCH /images/{id}（读写）

JSON 体，字段都可选：`tags`（数组或逗号分隔字符串，至多 50 个、每个至多 100 字）、`category`（非空字符串，不能含路径分隔符）、`favorite`（布尔）、`rating`（整数 0-5，0 = 未评分）、`group_ids`（收藏分组 id 数组，重复自动去重，未知 id 返回 400）、`platform`（出图平台，取值同上传）、`rejected`（废图标识，布尔，默认 false，不自动删除）、`evaluation`（用户评价）与 `note`（备注，AI 打标写这里），均为字符串、至多 2000 字、可含换行、私有字段不出现在公开分享页；旧客户端传 `note` 即写新备注，评价请改传 `evaluation`。类型或取值不对返回 400。

**收藏分组规则（服务端强制）**：`group_ids` 非空时图片自动收藏（同一请求里即使带 `favorite: false` 也以分组为准）；`favorite: false` 会把图片移出**全部**分组（`group_ids` 清空）。

```bash
curl -X PATCH -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"favorite": true, "tags": ["精选"]}' \
  https://gallery.example.com/api/v1/images/a358f784a1772d10
```

### DELETE /images/{id}（读写）

移入回收站，30 天内可在图库回收站恢复。返回 `{"ok": true, "trashed": true, "id": "..."}`。

### POST /images/batch-delete（读写）

JSON 体 `{"ids": ["id1", "id2"]}`，批量移入回收站。单次至多 1000 个 id
（重复 id 自动去重）；`ids` 缺失/为空/含非字符串、或带未知字段返回 400。

不存在或已在回收站的 id **不报错**，列在响应的 `missing` 里，其余照常
处理（部分成功）：

```json
{"ok": true, "trashed": true, "removed": 2, "ids": ["id1", "id2"], "missing": ["gone1"]}
```

### POST /images/batch-patch（读写）

JSON 体 `{"ids": [...], "tags": [...], "category": "...", "favorite": true, "rating": 4, "group_ids": [...], "evaluation": "评价", "note": "备注"}`，
把同一组字段批量应用到多张图。字段校验与 `PATCH /images/{id}` 完全一致；
至少要带一个可改字段，否则 400。`category` 变更会像单图 PATCH 一样移动
原图文件。不存在/已在回收站的 id 列入 `missing`，其余照常处理：

```json
{"ok": true, "updated": 2, "items": [图片对象...], "missing": ["gone1"]}
```

### POST /images/batch-zip（读写）

JSON 体 `{"ids": [...], "metadata": "keep"}`，返回 ZIP 下载
（`gallery.zip`）。`metadata=strip` 时每张图去元数据且文件名加 `_clean`
后缀，ZIP 名为 `gallery-clean.zip`，规则与单图 `metadata=strip` 一致。
ZIP 内顺序与请求 `ids` 顺序一致，重名文件自动加 `_2`、`_3` 后缀。

不存在/已在回收站/原图不可用的 id 跳过，跳过数量在响应头
`X-Missing-Count`；一个都不存在返回 400，存在的图原图全不可用返回 422。
`metadata` 非法值返回 400。单次至多 1000 个 id。

```bash
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"ids": ["a358f784a1772d10"], "metadata": "strip"}' -OJ \
  https://gallery.example.com/api/v1/images/batch-zip
```

### GET /trash

回收站列表，分页参数同 `GET /images`（`page`/`page_size`），按删除时间
倒序。每项是图片对象外加 `deleted_at`（删除时间戳）与 `days_left`
（距自动彻底删除还剩几天，与网页回收站一致）：

```json
{"items": [{"id": "...", "deleted_at": 1765720000, "days_left": 29, "...": "..."}],
 "page": 1, "page_size": 50, "total": 3, "total_pages": 1, "keep_days": 30}
```

### POST /trash/{id}/restore（读写）

从回收站恢复，返回 `{"ok": true, "item": 图片对象}`。id 不存在或不在
回收站返回 404；原图文件已丢失且无 LFS 备份时返回 422。

### DELETE /trash/{id}（读写）

彻底删除回收站中的一张图（原图/缩略图/预览一并删除，不可恢复），返回
`{"ok": true, "purged": true, "id": "..."}`。id 不存在或不在回收站
返回 404（不会误删正常图片）。

### POST /trash/empty（读写）

清空回收站，彻底删除其中全部图片，返回 `{"ok": true, "purged": N}`。

### GET /categories

`{"categories": [{"name": "动漫", "count": 60}, ...]}`

### GET /stats

```json
{"total_images": 76, "favorites": 3,
 "categories": {"动漫": 60, "人物": 16},
 "storage": {"total_bytes": 12345678, "quota_bytes": 16106127360,
             "percent": 0.08, "parts": {"images": 0, "thumbs": 0,
             "previews": 0, "packages": 0, "trash": 0}}}
```

### POST /refresh（读写）/ GET /refresh/status

触发拉取器立即从所有启用的 ComfyUI notebook 地址拉新图（约 10 秒内开始）。
进行中重复触发会去重（`"deduped": true`），完成后 15 秒冷却
（`"cooldown": true`）。新触发返回 `202`。

状态字段：`status`（idle/requested/running/done/error）、`added`（新增张数）、
`sources`（各地址结果）、`pending`、`cooldown_left`。

```bash
curl -X POST -H "Authorization: Bearer $KEY" \
  https://gallery.example.com/api/v1/refresh
curl -H "Authorization: Bearer $KEY" \
  https://gallery.example.com/api/v1/refresh/status
```

### GET /packages

发布包列表，每项含 `id/created_at/status/image_ids/split_count/title/body/hashtags/source/download_url`。
`split_count` 为包内约 16:9 图片数（宽高比误差 ±2%），下载 ZIP 时这些图
额外在 `分割/` 里有水印版左右两半（无黑边、像素无损）。

### POST /packages（读写）

```bash
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"image_ids": ["a358f784a1772d10", "b59f5e28d287a4dd"]}' \
  https://gallery.example.com/api/v1/packages
```

默认用模板文案；加 `"ai": true` 用图库配置的 AI 生成文案（失败返回 422）。
生成只存引用与文案，下载时才打包。

### GET /packages/{id}

发布包详情，字段同列表项，另含 `published_at`（已发布时的时间戳，未发布为 `null`）、
`image_count` 与 `missing`（包内已不在图库的图片数）。不存在返回 404。

### PATCH /packages/{id}（读写）

JSON 体只接受 `{"status": "pending" | "published"}`，与网页端一致：
改为 `published` 时记录 `published_at` 为当前时间，改回 `pending` 时清除。
带其它字段或非法状态返回 400，包不存在返回 404。文案（标题/正文/话题/排期）
的编辑仍是网页端操作，API 不提供。

### DELETE /packages/{id}（读写）

删除发布包记录（图库原图不受影响），返回 `{"ok": true, "deleted": true, "id": "..."}`。
不存在返回 404。指向该包的分享链接随之失效（打开显示已过期/撤销）。

### POST /packages/{id}/regenerate（读写）

重新生成文案，规则与 `POST /packages` 相同：默认模板文案，
`{"ai": true}` 用图库已配置的 AI 生成（AI Key 只在服务器端使用、永不经 API 返回；
生成失败返回 422 且不改动原有文案）。包不存在返回 404，
包内图片已全部不在图库返回 422。AI 候选文案（一次生成 3 篇挑选）仍是网页端操作。

### GET /packages/{id}/download

下载 ZIP：`原图/`（已清除 ComfyUI 元数据）+ `水印/`（右下角签名版）+ 约 16:9 图的 `分割/` 左右两半 + `文案.txt`。
`?kind=original|watermark|split` 只打该类型（每份都带 `文案.txt`），默认 `kind=all` 全打；
包里没有 16:9 图时 `kind=split` 返回 422。详情另含 `downloads{all,original,watermark,split}` 四个链接。
单张：`GET /packages/{id}/files/{image_id}/download?kind=original|watermark|split&side=left|right`。
打包在后台进行（同包并发只打一次、结果缓存），响应为流式传输：大包首字节立即返回、边打边传，不会因打包慢超时。

发布包详情另含 `files[]`：每张原图的 `name/size/sha256/source/direct_url`。
`source=github` 表示加密原图已在私有 GitHub LFS 仓库，`direct_url` 可用；
`source=server` 表示尚未同步，`direct_url=null`，只能走服务器 ZIP。

### GET /packages/{id}/files/{image_id}/direct

302 跳转到短时有效的 GitHub LFS CDN 签名地址，字节直达浏览器、不经图库服务器。
下载的是 AES-256-GCM 加密原图（`.enc`，格式 `SGR1`），需本地解密；GitHub 上
永远只有密文。PAT 只在服务器端使用、永不出现在响应里。未同步到 GitHub 返回
404，包或图片不存在返回 404。网页端「GitHub 直连原图」在此基础上做浏览器本地
解密、清除元数据与本地打包；解密密钥只发给网页登录会话，API Key 与分享链接
拿不到。

### GET /prompts

提示词库：图库中所有不重复的提示词（已删除图片不计；收藏了但暂无对应图片的
提示词也会出现，`count` 为 0）。按使用次数倒序、再按最近使用倒序。

| 参数 | 说明 |
|---|---|
| `q` | 子串搜索（不区分大小写） |
| `favorite` | `1` 只看已收藏 |
| `page` / `page_size` | 分页，同 `GET /images`（默认 1 / 50，最大 200） |

```json
{"items": [{"text": "a girl in a surreal landscape...", "count": 3,
            "last_used": 1765720000, "favorite": true}],
 "page": 1, "page_size": 50, "total": 42, "total_pages": 1}
```

`last_used` 为使用该提示词的最新图片的入库时间戳（无对应图片时为 `null`）。

### GET /prompt-favs

`{"favorites": ["提示词...", ...], "total": 2}`，最近收藏的在前，与网页端同一份数据。

### POST /prompt-favs（读写）

JSON 体 `{"prompt": "..."}` 收藏一条提示词。**幂等添加**（不是网页端的开关式切换）：
新收藏返回 `201` 且 `"created": true`，已收藏过返回 `200` 且 `"created": false`，
都带最新 `favorites` 列表。空提示词、非字符串或带未知字段返回 400。

### DELETE /prompt-favs（读写）

取消收藏，提示词二选一传法：JSON 体 `{"prompt": "..."}`，或查询参数
`DELETE /prompt-favs?prompt=<URL编码的提示词>`（两者都传且不一致返回 400；
都不传返回 400）。该提示词未被收藏返回 404。成功返回
`{"ok": true, "favorite": false, "favorites": [...]}`。

### GET /shares

分享链接列表（按创建时间倒序），供管理/撤销使用。每项含
`id/type（image|package|collection）/image_id/package_id/image_ids/created_at/expires_at/allow_download/expired`
（发布包/多图分享另含 `image_count/thumb_id`，发布包另含 `package_title`），以及 `url` 字段。

注意：分享 token 与网页端一样**只存哈希、明文只在创建响应里出现一次**，
所以列表里的 `url` 恒为 `null`，无法从列表找回链接；丢了链接就撤销后重新创建。
列表本身也只对持有 API Key 的调用方可见，不要把 Key 发到公开地方。
已过期的链接仍会列出（`expired: true`），可随时撤销清理。

### POST /shares（读写）

为一张图片、一个发布包或多张图片（`image_ids` 集合，最多 100 张）创建临时公开链接，规则与网页端分享完全一致：

```bash
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"image_id": "a358f784a1772d10", "days": 7, "allow_download": true}' \
  https://gallery.example.com/api/v1/shares
# 201 {"ok": true, "url": "https://gallery.example.com/s/<token>",
#      "token": "<token>", "path": "s/<token>",
#      "share": {"id": "...", "type": "image", "image_id": "...",
#                "package_id": null, "url": "https://.../s/<token>",
#                "created_at": ..., "expires_at": ...,
#                "allow_download": true, "expired": false}}
```

| 字段 | 说明 |
|---|---|
| `image_id` / `package_id` / `image_ids` | 三选一必填（多传或都不传返回 400；目标不存在/已删返回 404；`image_ids` 为非空数组、自动去重、最多 100 张） |
| `days` | 有效期天数，只接受 `1` / `7` / `30`，默认 `7` |
| `allow_download` | 布尔，默认 `false`；为 `true` 时公开页可下载原图/发布包 ZIP |

公开链接免登录打开：图片分享只显示预览图（不含提示词、备注等元数据），
发布包分享显示预览与文案，多图分享显示瀑布流预览、点图查看，
`allow_download` 时可下载原图或去元数据版（`?clean=1`）。到期或撤销后链接立即失效。

### DELETE /shares/{id}（读写）

撤销分享链接，公开链接立即失效。返回 `{"ok": true, "revoked": true, "id": "..."}`；
id 不存在返回 404。

### GET /images/changes

增量轮询新图，与网页端实时刷新同一语义。`since` 为 Unix 秒水位（默认 `0`）：
`since > 0` 返回 `uploaded_at >= since` 的图（同秒上传不漏，调用方按 `id` 去重）；
`since = 0` 时配合 `total`（你已知的总数）只返回多出来的最新几张。
单次最多 100 张，按入库时间倒序。`since`/`total` 非非负整数返回 400。

```json
{"total": 1234, "since": 1765720000, "latest": 1765723600,
 "items": [/* 图片对象，同 GET /images */]}
```

轮询姿势：记住上次的 `latest` 作为下次 `since`，间隔别太密（限流 120/分钟/Key）。

### 收藏分组 /favorite-groups

收藏可以再分组成「收藏夹」：一张图可同时属于多个分组。**规则**：
加入分组会自动收藏；取消收藏（`favorite: false`）会移出全部分组。
分组定义存在服务器私有文件 `favorite_groups.json`，成员关系是图片
对象上的 `group_ids`。

- `GET /favorite-groups`（只读）：`{"groups": [{"id", "name",
  "created_at", "order", "count"}], "total_favorites": n,
  "ungrouped": n}`（`ungrouped` = 已收藏但不在任何分组的数量）。
- `POST /favorite-groups`（读写）：`{"name": "精选"}`，名称去空格后
  1–40 字；空/超长返回 400，重名（不区分大小写）返回 409。成功 201
  返回 `{"group": {...}}`。
- `PATCH /favorite-groups/{id}`（读写）：`{"name": "新名"}` 重命名
  （校验同上），也可带 `{"order": 整数}` 调整排序。未知 id 返回 404。
- `DELETE /favorite-groups/{id}`（读写）：只删分组，组内图片保留且
  **仍收藏**。返回 `{"ok": true, "deleted": true, "removed_from": n}`。
- `POST /favorite-groups/{id}/images`（读写）：
  `{"image_ids": [...]}` 批量加入（未收藏的自动收藏），单次至多
  1000 个；不存在/已在回收站的 id 列入 `missing`，其余照常处理。
  返回 `{"ok": true, "group": {...含 count}, "updated": n,
  "ids": [...], "missing": [...]}`。
- `DELETE /favorite-groups/{id}/images`（读写）：同上批量移出，
  图片仍收藏。
- 按组筛选：`GET /images?group_id=<id>`；`group_id=none` 只看
  已收藏但未分组的图；未知分组 id 返回 404。
- 单图/批量改分组：`PATCH /images/{id}` 或
  `POST /images/batch-patch` 带 `group_ids`（见上规则）。

```bash
# 新建分组并把两张图加进去（自动收藏）
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"name": "精选"}' https://gallery.example.com/api/v1/favorite-groups
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"image_ids": ["a358f784a1772d10"]}' \
  https://gallery.example.com/api/v1/favorite-groups/<group_id>/images
# 只看未分组的收藏
curl -H "Authorization: Bearer $KEY" \
  "https://gallery.example.com/api/v1/images?group_id=none"
```

### GET /groups

相似图分组，规则与网页端分组视图完全一致（服务端移植同一算法）：
提示词完全相同（忽略大小写/首尾空白）直接成组；否则提示词 token
Jaccard 相似度 ≥ 0.88 且（有共同标签或入库相差 ≤ 2 天）才成组；
只有 ≥ 2 张才算组，其余是单图。回收站中的图不参与。

```json
{"total_images": 1234,
 "groups": [{"count": 3, "cover_id": "a358f784a1772d10",
             "prompt": "a girl in a surreal landscape...",
             "latest_at": 1765723600,
             "image_ids": ["...", "...", "..."]}],
 "singles_count": 1200, "single_ids": ["..."]}
```

组内按入库时间倒序，组间按组内最新一张倒序。拿详情用 `GET /images/{id}`。

### GET /storage

存储明细（字节）：`parts` 分 `images`（原图）/`thumbs`/`previews`/
`packages`/`trash`，外加 `total`、`quota`、`percent`（占配额百分比），
以及 `backup`（最近备份报告，同 `GET /backup/status`，无报告时为 `null`）。
只读，不触发任何清理（过期回收站的常规清理由服务端顺带做，与网页端一致）。

### GET /sources/status

ComfyUI 来源实例列表与拉图状态：每项 `id/name/url/enabled/status`
（`unknown|ok|error`）/`last_ok_at/last_check_at/last_error/pulled_count/created_at`。
URL 已去掉查询串与账号信息；不含任何 token。来源的增删改仍是网页端操作。

### GET /backup/status

最近一次备份任务的报告：`{"backup": {"at": ..., "ok": true, "files": N,
"bytes": N, "error": ""}}`；从未报告过则 `{"backup": null}`。只读，
触发备份不在 API 范围（备份任务自己跑、自己上报）。

### 夸克备份（/quark/*）

规则与网页端完全一致：通过自部署 OpenList 把**明文原图（已清理元数据：
去提示词/工作流/EXIF，像素不变；图库原图不受影响）**同步到夸克网盘。
**永不自动同步**——只有显式调用 `POST /quark/sync` 才上传；**永不删除
远程文件**；浏览（`list`）零写入，不存在的文件夹只报告 `exists: false`。
OpenList 地址/账号/密码/Token 的配置只能在网页设置里做，API 任何响应
都不带这些（连打码版也没有）。未配置时 `list/mkdir/sync` 返回
`409 not_configured`；OpenList 本身上游报错返回 `422 upstream_error`。

### GET /quark/status

```json
{"configured": true, "default_dir": "/夸克/comfyui-gallery",
 "last_target_dir": "/夸克/精选", "last_date_subfolder": true,
 "synced_count": 42, "syncing": false, "last_error": "",
 "last_run_at": 1765723600,
 "last_result": {"total": 3, "uploaded": 2, "skipped": 1,
                 "failed": 0, "errors": []}}
```

`default_dir` 是网页设置里的默认远程文件夹，`last_target_dir` 是上次
同步实际用的目录（选择器记忆），`last_result`/`last_run_at` 是最近一次
同步结果（从未同步过为 `null`）。同步进度也内嵌在这里。

### POST /quark/list（只读）

浏览远程文件夹。路径放在请求体里所以是 POST，但这是**纯只读**操作，
只读 Key 即可调用（唯一的只读 POST 例外）：

```bash
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"path": "/夸克"}' https://gallery.example.com/api/v1/quark/list
# {"ok": true, "path": "/夸克", "parent": "/", "exists": true,
#  "folders": [{"name": "comfyui-gallery", "path": "/夸克/comfyui-gallery", "size": 0}],
#  "files": [{"name": "旧图.png", "path": "/夸克/旧图.png", "size": 12345}]}
```

`path` 可省略（默认 `/`）。含 `..`、反斜杠、控制字符或未知字段返回 400。
文件夹不存在返回 `exists: false` + 空列表，不会顺手创建。

### POST /quark/mkdir（读写）

新建一个远程文件夹，两种传法：`{"path": "/夸克/精选/2026"}`（完整路径，
父级不存在会自动补建），或网页选择器同款 `{"path": "/夸克/精选", "name": "2026"}`
（`name` 只能是单段）。成功 `201 {"ok": true, "path": ..., "parent": ..., "name": ...}`；
已存在（文件夹或同名文件）返回 `409 conflict`；路径穿越/非法名返回 400。

### POST /quark/sync（读写）

把选定图片同步到夸克（后台执行）：

```bash
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"image_ids": ["a358f784a1772d10"], "target_dir": "/夸克/精选",
       "date_subfolder": false}' \
  https://gallery.example.com/api/v1/quark/sync
# 202 {"ok": true, "started": true, "job_id": "…", "total": 1,
#      "target_dir": "/夸克/精选", "date_subfolder": false, "syncing": true}
```

| 字段 | 说明 |
|---|---|
| `image_ids` | 必填，非空列表，一次最多 500 张（重复 id 自动去重） |
| `target_dir` | 目标文件夹，省略用默认目录；不存在会自动创建（同步时才建） |
| `date_subfolder` | 布尔，默认 `true`：在目标下再按图片入库日期（北京时间，与服务器时区无关）分子目录；跨日期的图片会拆到多个子目录 |

已有同步在跑时返回 `200 {"started": false, ...}` 不重复启动。
不存在/已删的 id 不整单报错，计入结果的 `failed`/`errors`。
同名不同内容不覆盖、不跳过：自动加 `-<id前8位>` 后缀另存一份（仍冲突再加序号）。跳过只发生在内容核实一致时（远程哈希一致，或同步记录同 sha 同路径且大小仍在）；逐文件结果带 `reason`（跳过/改名原因）与 `remote_path`。图片对象带 `quark_sync`（`{remote_path, at}` 或 `null`）与 `github_sync`（布尔）同步标识字段。
API 同步不会改默认目录（网页选择器的「设为默认」是网页端操作，
API 每次传 `target_dir` 即可）。

### GET /quark/sync/status

同步进度：`{"configured": true, "syncing": false, "sync_job": {...}|null,
"last_run_at": ..., "last_result": {"total": N, "uploaded": N,
"skipped": N, "failed": N, "errors": [...]}, "last_error": ""}`。
`sync_job` 是最近一次夸克同步任务（结构见下）。同样的字段也内嵌在
`GET /quark/status` 里，二选一即可。

### 同步进度查询 /sync/jobs（夸克 + GitHub）

每次同步（夸克手动同步、发布包同步、GitHub 原图同步）都是一个任务，
网页任务中心和这里看到的是同一份进度，刷新页面不丢。只读 Key 即可查；
进度里没有任何凭据。

```bash
curl -H "Authorization: Bearer $KEY" \
  https://gallery.example.com/api/v1/sync/jobs
curl -H "Authorization: Bearer $KEY" \
  https://gallery.example.com/api/v1/sync/jobs/<job_id>
# {"job": {"id": "…", "type": "quark_sync", "status": "running",
#   "progress": 40, "total": 5, "done": 2,
#   "sync": {"kind": "quark", "total": 5, "uploaded": 1,
#     "skipped": 1, "failed": 0, "processed": 2, "percent": 40,
#     "current": "原图.png", "bytes_done": 10485760,
#     "bytes_total": 52428800, "speed_bps": 2097152,
#     "eta_seconds": 20, "started_at": …, "finished_at": null,
#     "target_dir": "/夸克/精选", "package_id": "",
#     "results": [{"id": "…", "name": "原图.png",
#                  "status": "uploaded", "bytes": …, "error": ""}]}}}
```

`type` 为 `quark_sync` 或 `github_sync`；`status` 为
`queued/running/done/failed/cancelled`（部分文件失败时 `done` +
`sync.failed > 0`）。轮询间隔 ≥ 2 秒，到终态停。取消用
`POST /jobs/{id}/cancel`（当前文件传完后停，不删已同步文件）；
重试失败文件用 `POST /jobs/{id}/retry`（只重试失败/未处理文件，
读写 Key）。GitHub 同步任务由网页端发起（发布包「同步缺失到
GitHub」、设置页迁移、新图入库），进度同样在这里查。

### POST /packages/{id}/sync-quark（读写）

把发布包内原图（明文、已去元数据）同步到夸克，规则同 `/quark/sync`：
手动触发、已同步且大小一致的跳过、永不删除远程文件。

```bash
curl -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"target_dir": "/夸克/发布包", "date_subfolder": false}' \
  https://gallery.example.com/api/v1/packages/<id>/sync-quark
# 202 {"ok": true, "started": true, "job_id": "…", "total": 4}
```

`target_dir` 省略用默认目录；未配置夸克返回 `409 not_configured`；
已有同步在跑返回 `200 {"started": false}`。进度查 `/sync/jobs/{job_id}`。

### AI 修图工具箱 /edit 与任务 /jobs

把图库里的一张图发给已配置的 ComfyUI 地址（设置 → ComfyUI 地址）跑
`templates/edit/*.json` 工作流模板，结果入库为**新图**（原图不动），
新图带 `parent_id` / `edit_of`（原图 id）与 `edit_tool`，并自动打
`AI修图` + 工具名标签。模板可替换，见 `templates/edit/README.md`。

```bash
# 工具与可用 ComfyUI 地址（只读）
curl -H "$AUTH" $BASE/edit/tools
# 预检：节点/模型齐不齐（只读；bgremove 可带 bg_mode=transparent|color|image）
curl -H "$AUTH" "$BASE/edit/preflight?tool=upscale"
# {"ok": true, "missing": {"nodes": [], "models": []}, ...}
# 缺东西时 ok=false，missing 逐条列出缺的节点类与模型名

# 提交修图（读写）→ 202 {"job": {...}}
curl -X POST -H "$AUTH" -H 'Content-Type: application/json' $BASE/edit -d '{
  "tool": "upscale",                 # upscale|outpaint|bgremove|inpaint
  "source_image_id": "<图片id>",
  "source_id": "<可选，ComfyUI 地址 id，缺省用第一个启用的>",
  "params": {"scale": 2, "denoise": 0.35}}'
# outpaint: {"direction": "all|left|right|top|bottom", "amount": 256, "denoise": 0.85, "prompt": "..."}
# bgremove: {"bg_mode": "transparent|color|image", "bg_color": "#ffffff", "bg_image_id": "<背景图id>"}
# inpaint:  {"denoise": 0.8, "prompt": "..."}   # 去水印，免蒙版
# 参数越界/未知字段 -> 400；预检缺节点/模型 -> 422 {"error": {...}, "missing": {...}} 且不创建任务；
# ComfyUI 连不上 -> 502（错误信息写明是哪个地址连不上）

# 任务（共享契约）
curl -H "$AUTH" $BASE/jobs           # {"jobs": [job, ...]}，新到旧
curl -H "$AUTH" $BASE/jobs/<id>      # {"job": job}
curl -X POST -H "$AUTH" $BASE/jobs/<id>/cancel   # 读写；排队/生成中可取消
curl -X POST -H "$AUTH" $BASE/jobs/<id>/retry    # 读写；失败/取消可重试（预检重跑）
# job = {"id", "type": "edit", "status": "queued|running|done|failed|cancelled",
#        "source_image_id", "result_image_ids": [...], "progress": 0-100,
#        "label", "error", "created_at", "updated_at",
#        "params": {"tool", ...提交参数, "seed", "source_id"}}
```

### 后台任务 /jobs（复刻 / 变体出图）

把一张图保存的 ComfyUI 工作流（PNG 元数据）发回配置好的 ComfyUI
重新出图。`replicate` 同 Seed 复刻，`variant` 每张换新 Seed。
新图自动入库，`parent_id` / `variant_of` 指向原图（图片详情里
也能看到）。任务是异步的：提交返回 202 + job，轮询
`GET /jobs/{id}` 看 `status`（queued/running/done/failed/
cancelled）、`progress`（0-100）、`label`、`error`（中文原因）、
`result_image_ids`。ComfyUI 离线、缺节点/缺模型、工作流不可
转换都会让任务 failed 并写明原因，不产生半成品图；修好后
`POST /jobs/{id}/retry` 重跑，`POST /jobs/{id}/cancel` 取消
（排队中删队列、运行中 interrupt）。

### POST /jobs（读写）

```bash
curl -X POST $BASE/jobs -H "$H" -H 'Content-Type: application/json' -d '{
  "type": "variant",                 # replicate | variant
  "source_image_id": "<图片id>",
  "count": 3,                        # 1-8
  "source_id": "<ComfyUI来源id，可省=第一个启用的>",
  "tweaks": {                        # 全部可选，保守改节点
    "prompt": "new positive prompt",
    "loras": [{"name": "x.safetensors", "strength_model": 0.6}],
    "steps": 30, "cfg": 6.5, "width": 1024, "height": 1024,
    "seed": 12345}}'
# 202 {"job": {"id": "...", "type": "variant", "status": "queued", ...}}
```

参数范围：count 1-8、steps 1-150、cfg 0-30、宽高 64-4096、
LoRA 权重 -3..3，越界 400；原图没有工作流 422；只读 Key 403。
等价的按图端点：`POST /images/{id}/replicate`、
`POST /images/{id}/variant`（body 省略 type/source_image_id）。

### GET /jobs / GET /jobs/{id}（只读）

任务列表（新→旧，可 `?type=replicate&status=failed` 过滤）与
单个任务。job 字段：`id/type/status/source_image_id/
result_image_ids/progress/label/error/created_at/updated_at/
params`（外加批处理用的 `total/done/result`）。

### POST /jobs/{id}/cancel · /retry（读写）

cancel：排队/运行中任务取消，已出完的图保留。retry：仅
failed/cancelled 可重试（否则 409），生成一个新 job 返回 202。

## Python 示例

```python
import requests

BASE = "https://gallery.example.com/api/v1"
H = {"Authorization": "Bearer gk_live_你的Key"}

# 列出最近 20 张动漫图
r = requests.get(f"{BASE}/images", headers=H,
                 params={"category": "动漫", "page_size": 20})
for img in r.json()["items"]:
    print(img["id"], img["filename"], img["prompt"][:40])

# 上传
with open("image.png", "rb") as f:
    r = requests.post(f"{BASE}/images", headers=H,
                      files={"file": f}, data={"tags": "api上传"})
print(r.status_code, r.json()["duplicate"])

# 下载原图
img_id = r.json()["item"]["id"]
data = requests.get(f"{BASE}/images/{img_id}/file", headers=H,
                    params={"variant": "original"}).content
open("out.png", "wb").write(data)

# 触发拉图并等完成
import time
requests.post(f"{BASE}/refresh", headers=H)
while True:
    st = requests.get(f"{BASE}/refresh/status", headers=H).json()
    if not st["pending"]:
        print("新增", st["added"], "张"); break
    time.sleep(3)
```

### POST /images/{id}/ai-tag（读写）

用网页「设置 → AI 文案」里配置的视觉模型给一张图打标：缩略图只发送到
你配置的服务商。返回 `{ok, item, added_tags, note_filled,
note_suggestion, category_suggestion}`。AI 标签与现有标签合并去重，
**永不删除用户标签**；备注（`note`）为空时直接填入 AI 备注，否则 AI 备注存为（评价 `evaluation` 永不被 AI 改动）
`ai_note_suggestion` 待采用/忽略；分类只给建议、不自动改（改分类会移动
原图文件）。未配置服务商或服务商报错返回 422（错误信息不含 Key）。

### POST /ai-tag/batch（读写）/ GET /ai-tag/batch/{job_id}

`{"ids": [...]}` 一次最多 50 张（费用护栏），服务端并发 2 调用服务商，
返回 202 `{ok, job_id, total}`；轮询 `GET /ai-tag/batch/{job_id}` 看
`job.status`（queued/running/done/error）、`done/total/progress` 与
`result {ok, failed, errors}`。

### POST /semantic/search（只读）

语义搜索：`{"query": "海边日落的少女", "limit": 60}` 按描述找图，或
`{"image_id": "<id>", "limit": 60}` 找与某张图语义相近的图（不含自身）。
`query`/`image_id` 需且只能填一个，`limit` 1–200。返回
`{ok, results: [{item, score}]}`，按余弦相似度降序，`score` 为 -1~1。
前提：网页设置里已打开语义搜索开关、填了 Embedding 模型名并重建过索引；
未开启/未配置返回 422 并说明原因。索引文本为提示词+标签+评价+备注+分类+模型名，
通过独立的语义服务地址（`semantic_base_url`，留空跟随 AI 服务商地址；
本地部署可用 `deploy/semantic-embed/` 的 bge-small-zh ONNX 服务，
127.0.0.1 无需 Key）的 `/embeddings` 接口生成向量（只发送文本）。

### GET /semantic/status

`{ok, enabled, configured, embedding_model, indexed, total, rebuild, hint}`：
开关、是否已配置、已索引/总图数、最近一次重建 job 的进度。不含任何密钥。

### POST /semantic/rebuild（读写）

为全部图片重建语义索引（异步，同一时间只跑一个），返回 202
`{ok, started, job_id}`；进度轮询 `GET /semantic/status` 的 `rebuild`。
未配置 Embedding 模型返回 422。新图入库时若语义搜索已开启会自动增量索引；
图片彻底删除时其向量会被清理。


## 说明

- 时间戳均为 Unix 秒；`date` 为入库日期 `YYYY-MM-DD`（服务器时区）。
- 图片 `id` 为 16 位十六进制字符串，长期稳定。
- `DELETE /images/{id}` 与批量删除是软删除（回收站保留 30 天后自动彻底删除）；彻底删除走 `DELETE /trash/{id}` / `POST /trash/empty`（需读写 Key）。
- 内部接口 `/api/*`（网页端/puller 使用）不在本文档范围，不要依赖。

## 仅网页端（API 有意不提供）

以下操作**故意不进 API**，只能登录网页端做，原因是它们要么涉及凭据/
会话安全，要么是低频的人工管理动作，不该让一把 API Key 拿到：

- **登录密码**的校验与修改（在网页「设置 → 账号安全」里改，需输入当前
  密码，改完其他设备全部下线；API Key 无论只读还是读写都不能改密码，
  API v1 没有改密码端点）；**API Key** 的创建/吊销/列表（Key 不能管理 Key）。
- **登录会话/设备**列表与下线。
- **一切设置里的密钥与连接配置**：GitHub LFS（PAT）、Filebase
  （Access/Secret Key）、AI 文案（API Key、模型、风格模板）、夸克/OpenList
  （地址、账号、密码、Token、默认目录、「设为默认位置」、连接测试）。
  API 只给夸克的状态/浏览/建文件夹/同步，响应永不带凭据。
- **偏好设置**（外观、密度等）的读写——那是浏览器 UI 的事。
- **ComfyUI 来源**的添加/编辑/删除/启停（API 只读状态）；
  puller 的上报接口（拉图结果、来源状态、备份报告）走内部 upload token，不走 API Key。
- **发布包文案的手工编辑、AI 候选文案、清理旧发布包**：API 只提供状态切换与整篇重新生成。
- **分享链接 token 的找回**：只存哈希，创建时显示一次，丢了只能撤销重建（网页端同样如此）。


## ComfyUI 地址自动发现

普通 SaveImage 的 PNG 只含 `prompt`/`workflow` 元数据，没有服务器地址。
SaveToGallery 节点与 puller 上传图片时可附带 `comfyui_url` 表单字段
（或 `X-ComfyUI-URL` 请求头）上报 ComfyUI 地址；旧节点未上报时，图库
对内网/回环/tailnet 来源 IP 推测 `http://<IP>:8188/`。候选只记录、
不自动启用：`GET /api/sources/discover?probe=1`（登录会话）列出并
探测 `/system_stats`，`POST /api/sources/discover/dismiss` 忽略候选，
确认后用现有 `POST /api/sources` 添加。
