# SaveToGallery（ComfyUI 自定义节点）

给「出图不存盘」模式用：替代 `SaveImageWebsocket`。出图时图片照常
以全尺寸 PNG 推给前端显示（体验不变、不写 ComfyUI output 目录），
同时把带 prompt/workflow 元数据的 PNG 异步上传到图库
（你的图库地址），自动分类入库，内容去重。

## 安装

1. 把 `SaveToGallery` 文件夹放进 ComfyUI 的 `custom_nodes/` 目录
   （即 `ComfyUI/custom_nodes/SaveToGallery/__init__.py` 存在）。
2. 确认同目录 `config.json` 里 `upload_token` 已填（交付包已预填；
   也可以改用环境变量 `GALLERY_UPLOAD_TOKEN`，图库地址可用
   `GALLERY_UPLOAD_URL` 覆盖）。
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
