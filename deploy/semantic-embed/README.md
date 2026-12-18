# 本地语义搜索服务（bge-small-zh-v1.5 / ONNX）

小配置部署：模型约 95MB，依赖 onnxruntime+tokenizers+numpy，
运行时内存约 300–500MB，线程默认 2，只绑 127.0.0.1。

```bash
python3 -m venv venv && venv/bin/pip install onnxruntime "tokenizers==0.22.1" numpy  # tokenizers 1.x 改了 API，必须锁版本
mkdir model
# 从 HuggingFace Xenova/bge-small-zh-v1.5 下载 onnx/model_quantized.onnx（改名 model.onnx，约24MB）与 tokenizer.json 到 model/
EMBED_THREADS=2 venv/bin/python embed_server.py   # 127.0.0.1:8199
```

图库设置 → AI 设置 → 点「使用本地语义服务」→ 保存 → 重建语义索引。
回滚：停掉本服务、设置里关语义搜索开关即可，图库其余功能不受影响。
