# SaveToGallery（ComfyUI 自定义节点）

给「出图不存盘」模式用：替代 `SaveImageWebsocket`。出图时图片照常
以全尺寸 PNG 推给前端显示（体验不变、不写 ComfyUI output 目录），
同时把带 prompt/workflow 元数据的 PNG 异步上传到图库
（你的图库地址），自动分类入库，内容去重。

支持**双边保存**：`config.json` 的 `gallery_urls` 可填多个图库
（primary + replica），同一张图并行上传到每一边，各自重试、
互不阻塞；一边连不上另一边照常保存。旧版单地址 `gallery_url`
仍兼容（`gallery_urls` 非空时以它为准）。

## 安装

1. 把 `SaveToGallery` 文件夹放进 ComfyUI 的 `custom_nodes/` 目录
   （即 `ComfyUI/custom_nodes/SaveToGallery/__init__.py` 存在）。
2. 确认同目录 `config.json` 里 `upload_token` 已填（交付包已预填
   双边地址：primary 公网 + replica 公网域名；也可以改用环境变量
   `GALLERY_UPLOAD_TOKEN`，地址可用 `GALLERY_UPLOAD_URLS`
   逗号分隔覆盖）。replica 走公网 HTTPS 域名，
   OpenI notebook 里也能直达双投。
3. 重启 ComfyUI。
4. 工作流里把 `SaveImageWebsocket` 换成 `Save to Gallery`
   （分类 image/gallery），images 输入接法不变。

## 节点输入

- `images`：必填，接法同 SaveImageWebsocket。
- `filename_prefix`：可选，图库里文件名前缀，默认 `ComfyUI`。
- `enabled`：可选开关，关掉则只推前端、不上传。

## 说明

- 上传在后台线程进行，不阻塞出图；失败自动重试（默认 3 次），
  最终失败会在 ComfyUI 控制台日志里以 `[SaveToGallery]` 报错。
- 上传的 PNG 含 prompt 与 workflow 元数据（同 SaveImage），图库可
  解析提示词分类；ComfyUI 以 `--disable-metadata` 启动时则不写。
- 同一张图不要同时接 SaveImage 和本节点：字节不同（元数据/命名），
  图库内容去重拦不住，会重复入库。
- `config.json` 含上传令牌，不要分享给别人、不要提交到公开仓库。

- **自动上报 ComfyUI 地址**：每次上传会顺带把本机 ComfyUI 地址
  （`comfyui_url` 字段）发给图库，图库在「设置 → ComfyUI 地址」
  里列为候选，点一下就能添加，复刻/修图不用再手填。默认自动
  探测（朝图库方向的本机 IP + ComfyUI 监听端口，默认 8188）；
  notebook 代理等图库直连不到本机 IP 的场景，在 `config.json`
  填 `comfyui_url` 为图库能访问的完整地址（如
  `https://xxx/proxy/8188/`），或用环境变量 `COMFYUI_PUBLIC_URL`
  覆盖。地址只随上传请求发送，不写进图片元数据。
