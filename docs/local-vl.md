# 本机图文向量

同一 Python 服务中的空间共用一个推理进程。首次请求启动，空闲 300 秒退出。CPU 六线程，线性层逐通道 INT8，输出 2048 维。自动召回等待向量最多 2.5 秒，超时后继续已有检索，后台完成加载。模型仅从本地读取，失败不切回云端。

## 安装和启动

本机已经安装。换机时从仓库根目录执行以下命令。可用 VEC_VL_HOME 指定 vl-env 和 qwen3-vl-2b 所在的父目录。

    uv venv private/vl-env --python 3.13
    uv pip install --python private/vl-env/Scripts/python.exe torch==2.9.1 torchvision==0.24.1 --index-url https://download.pytorch.org/whl/cpu
    uv pip install --python private/vl-env/Scripts/python.exe transformers==4.57.6
    private/vl-env/Scripts/python.exe -c "from huggingface_hub import snapshot_download; snapshot_download('Qwen/Qwen3-VL-Embedding-2B',revision='9f2f7e710d6d81056aa5c0a4f04764fec6bb7bda',local_dir='private/qwen3-vl-2b')"
    Get-FileHash private/qwen3-vl-2b/model.safetensors

权重 SHA-256 应为 c73fa9caeddeb3ff831d46c085a7a5708343248ca777e90f2d486964464509c1。

各空间 settings.json 设置 localVL 为 true，并开启 indexMessages、indexEvents、indexRecent。服务需带 --enable-models。此设置优先于原有嵌入端点。整理模型有独立配置。单空间 serve 的 --embedding-config 同样支持 {"localVL":true}。

本机 start-local-vl.cmd 对应 private/local-vl-service，监听 127.0.0.1:18091。该目录是独立的历史副本，开发凭据存于目录内的 development-tokens.json。不要把生产队列直接改指向副本。原矩阵只用于本地相似段落检索，新向量独立保存。

## 图文接口

路径相对于 /api/v1/spaces/{sid}，沿用原有空间鉴权。

- POST messages 接收用户消息。本地图片索引开启时回执包含 localImageUpload。QQ 插件仅对本机服务读取 image-cache，按媒体下标取第一张图片。缓存未就绪时最多尝试 8 次。每条消息最多一张，最大 2,100,000 字节。支持 JPEG、PNG、WebP、GIF 首帧，编码时上限 1600 万像素，缩放至 512 像素以内。
- POST messages/image 传 messageId、conversationId、actorId、image。image 为纯 Base64。原图保存在空间 SQLite 内，与文字一起编码。相同图片可重复提交，已有图片不可被覆盖。完整备份包括图片，排除消息的备份也排除图片。
- POST recall 传 scope 和 query，可传 queryImage 做以图搜图或图文混合检索。返回 sourceRefs 中的消息 ID 和 imageSha256。POST messages/image/read 传 messageId、conversationId、imageSha256 取原图。自动召回只注入图片文字引用，不自动把原图发送到对话模型。
- 当前试用阈值为 0.65，图片进入自然自动召回的阈值为 0.72。仅做过小样本检查，需用实际聊天校准。视频文件未接入。语音继续使用宿主转写。

## 验证与历史索引

    .venv/Scripts/python.exe tools/check_local_vl.py ../linfun-agent/assets/icon.png 一个应用程序图标
    .venv/Scripts/python.exe tools/rebuild_local_vl.py private/local-vl-service --limit 3

重建工具需在独立服务停止时使用。去掉 --limit 将逐空间重建旧事件和小时摘要矩阵。中断后重复执行即可复用同一编码身份和文本的缓存。完整写入且校验后才更新该空间清单，旧矩阵文件保留。旧消息没有原图的无法补回视觉信息。历史副本与线上存在时间差，正式切换仍需按验收计划迁移最新数据。
