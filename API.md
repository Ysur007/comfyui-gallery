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
| 只读 `read` | 所有 GET 查询与下载 |
| 读写 `write` | 只读全部 + 上传、改标签/分类/收藏/评分、删图、批量操作、回收站恢复/彻底删除、触发拉图、生成/管理发布包、收藏提示词、创建/撤销分享链接 |

只读 Key 调用写接口返回 `403`。Key 泄露或不用了，在设置页吊销即刻失效。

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
| PATCH | `/images/{id}` | 读写 | 改标签/分类/收藏 |
| DELETE | `/images/{id}` | 读写 | 移入回收站（30 天可恢复） |
| POST | `/images/batch-delete` | 读写 | 批量移入回收站 |
| POST | `/images/batch-patch` | 读写 | 批量改标签/分类/收藏/评分 |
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
| GET | `/packages/{id}/download` | 只读 | 下载发布包 ZIP |
| GET | `/prompts` | 只读 | 提示词库（去重、计数、最近使用、是否收藏） |
| GET | `/prompt-favs` | 只读 | 收藏的提示词列表 |
| POST | `/prompt-favs` | 读写 | 收藏一条提示词（幂等添加） |
| DELETE | `/prompt-favs` | 读写 | 取消收藏（JSON 体或 `?prompt=`） |
| GET | `/shares` | 只读 | 分享链接列表（管理用，见下） |
| POST | `/shares` | 读写 | 创建分享链接（图片或发布包） |
| DELETE | `/shares/{id}` | 读写 | 撤销分享链接 |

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
  "seed": 123456, "steps": 8, "cfg": 1.0, "sampler": "euler",
  "favorite": false,
  "rating": 0,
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
| `q` | 关键词，匹配提示词/文件名/标签/模型名 |
| `category` | 分类名，如 `动漫` |
| `favorite` | `1` 只看收藏 |
| `min_rating` | 只看评分 ≥ 该值（0-5）；`sort=rating_desc` 按评分排序 |
| `rating` | 只看评分恰好等于该值（0-5） |
| `unrated` | `1` 只看未评分（评分 0）；与 `rating`/`min_rating` > 0 同时传返回 400 |
| `model` | 模型名精确匹配，如 `flux1-dev.safetensors` |
| `lora` | LoRA 名精确匹配（图含该 LoRA 即命中） |
| `tag` | 标签精确匹配 |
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
| `file` | 是 | 图片文件（png/jpg/webp/gif） |
| `tags` | 否 | 逗号分隔标签 |
| `category` | 否 | 分类，缺省按提示词自动分类 |
| `prompt` | 否 | 提示词，缺省从 PNG 元数据解析 |

按内容哈希去重：重复上传返回 `200` 且 `"duplicate": true`（若原图在回收站会
自动恢复，`restored_from_trash: true`）；新图返回 `201`。

```bash
curl -H "Authorization: Bearer $KEY" \
  -F file=@image.png -F tags=测试,api \
  https://gallery.example.com/api/v1/images
```

### PATCH /images/{id}（读写）

JSON 体，字段都可选：`tags`（数组或逗号分隔字符串，至多 50 个、每个至多 100 字）、`category`（非空字符串，不能含路径分隔符）、`favorite`（布尔）、`rating`（整数 0-5，0 = 未评分）。类型或取值不对返回 400。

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

JSON 体 `{"ids": [...], "tags": [...], "category": "...", "favorite": true, "rating": 4}`，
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
打包在后台进行（同包并发只打一次、结果缓存），响应为流式传输：大包首字节立即返回、边打边传，不会因打包慢超时。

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
`id/type（image|package）/image_id/package_id/created_at/expires_at/allow_download/expired`
（发布包分享另含 `package_title/image_count/thumb_id`），以及 `url` 字段。

注意：分享 token 与网页端一样**只存哈希、明文只在创建响应里出现一次**，
所以列表里的 `url` 恒为 `null`，无法从列表找回链接；丢了链接就撤销后重新创建。
列表本身也只对持有 API Key 的调用方可见，不要把 Key 发到公开地方。
已过期的链接仍会列出（`expired: true`），可随时撤销清理。

### POST /shares（读写）

为一张图片或一个发布包创建临时公开链接，规则与网页端分享完全一致：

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
| `image_id` / `package_id` | 二选一必填（都传或都不传返回 400；目标不存在返回 404） |
| `days` | 有效期天数，只接受 `1` / `7` / `30`，默认 `7` |
| `allow_download` | 布尔，默认 `false`；为 `true` 时公开页可下载原图/发布包 ZIP |

公开链接免登录打开：图片分享只显示预览图（不含提示词等元数据），
发布包分享显示预览与文案。到期或撤销后链接立即失效。

### DELETE /shares/{id}（读写）

撤销分享链接，公开链接立即失效。返回 `{"ok": true, "revoked": true, "id": "..."}`；
id 不存在返回 404。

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

## 说明

- 时间戳均为 Unix 秒；`date` 为入库日期 `YYYY-MM-DD`（服务器时区）。
- 图片 `id` 为 16 位十六进制字符串，长期稳定。
- `DELETE /images/{id}` 与批量删除是软删除（回收站保留 30 天后自动彻底删除）；彻底删除走 `DELETE /trash/{id}` / `POST /trash/empty`（需读写 Key）。
- API 不提供密码、API Key、会话、设置与偏好的读写；这些只能在网页端操作。
- 发布包文案的手工编辑、AI 候选文案、清理旧发布包也仍是网页端操作；API 只提供状态切换与整篇重新生成。
- 内部接口 `/api/*`（网页端/puller 使用）不在本文档范围，不要依赖。
