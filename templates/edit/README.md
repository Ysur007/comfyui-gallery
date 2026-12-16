# AI 修图工具箱 · ComfyUI 工作流模板

详情页「更多 → 修图工具箱」的四个工具各跑一个这里的模板。模板是
**ComfyUI API 格式**工作流（ComfyUI 里「Save (API Format)」导出的那种），
图库提交前会把占位符替换成实际参数、把原图上传到 ComfyUI 的
`/upload/image`，再 `POST /prompt`、轮询 `/history`、用 `/view` 取回结果
入库为一张新图（原图不动，新图带 `parent_id` / `edit_of` / `edit_tool`）。

## 文件与要求

| 文件 | 工具 | 需要的节点 | 需要的模型 |
|---|---|---|---|
| `upscale.json` | 高清修复 | 核心节点（LoadImage / UpscaleModelLoader / ImageUpscaleWithModel / ImageScaleBy / SaveImage） | `models/upscale_models/4x-UltraSharp.pth`（或改模板里的模型名） |
| `outpaint.json` | 扩图 | 核心节点（ImagePadForOutpaint / VAEEncodeForInpaint / KSampler 等） | `models/checkpoints/checkpoint.safetensors` ← **改成你实际有的大模型名** |
| `bgremove.json` | 抠图换背景（纯色） | **comfyui-rembg** 自定义节点的 `ImageRemoveBackground` + 核心节点 | rembg 模型由该节点自行下载 |
| `bgremove_transparent.json` | 抠图换背景（透明） | 同上 | 同上 |
| `bgremove_image.json` | 抠图换背景（背景图） | 同上 | 同上 |
| `inpaint.json` | 去水印（免蒙版整图重绘） | 核心节点（VAEEncode / KSampler 等） | `models/checkpoints/checkpoint.safetensors` ← **改成你实际有的大模型名** |

提交前图库会先 `GET /object_info` 做预检：模板需要的节点类和模型名
（manifest 里声明的 + 工作流里 `ckpt_name` / `model_name` 等输入自动
识别的）缺哪个，就在界面上逐条列出来，**不会**创建任务、也不会把
ComfyUI 的原始报错甩给你。

## 换成你自己的工作流

两种写法都支持：

1. **带 manifest**（自带模板的写法）：`{"manifest": {...}, "workflow": {...}}`。
   `manifest.required_nodes` / `manifest.required_models`
   （`[{"node": "CheckpointLoaderSimple", "input": "ckpt_name", "name": "xxx.safetensors"}]`）
   声明预检要查的东西。
2. **裸工作流**：把 ComfyUI 导出的 API 格式 JSON 直接覆盖对应文件。
   预检要求会从图本身推导（所有 `class_type` + 模型类输入）。

占位符（字符串值里写 `"{image}"` 这样；整串只有一个占位符时保留
数字类型，嵌在文字里时按字符串替换）：

| 占位符 | 含义 |
|---|---|
| `{image}` | 原图上传到 ComfyUI input 后的文件名（LoadImage 的 `image` 输入） |
| `{bg_image}` | 背景图同上（仅抠图换背景·背景图） |
| `{seed}` | 随机种子（界面不填则随机，记在任务 params 里） |
| `{scale}` / `{scale_by}` | 高清修复目标倍数 / 相对 4x 模型的缩放比（scale÷4） |
| `{denoise}` | 重绘强度 0–1 |
| `{amount}` `{pad_left}` `{pad_right}` `{pad_top}` `{pad_bottom}` | 扩图总像素 / 按方向拆好的四边像素 |
| `{bg_color}` / `{bg_color_int}` | 背景色 `#rrggbb` / 同色的整数值（EmptyImage 的 color） |
| `{prompt}` | 界面填的提示词（没填时用各工具的默认提示词） |
| `{width}` / `{height}` | 原图宽高 |
| `{filename_prefix}` | `gallery-edit-<tool>`，给 SaveImage 用 |

注意：

- 工作流里必须有能输出图片的节点（通常 SaveImage），图库取
  `/history` 里所有 `images` 输出入库。
- 抠图三种背景是三个文件，因为占位符换不了图结构；改抠图节点
  （比如换 BRIA RMBG）时三个文件一起改。
- 模板文件改完不用重启图库，下一次提交就生效。
