# 热点雷达 · 模型部署与显卡适配

## 选择运行方式

采样、SQLite、向量编码和聚类在运行 Python 的电脑执行。个人电脑就能运行，若要连续采样，让这台电脑保持开机并运行调度。面板监听 127.0.0.1，浏览器负责展示。手机原有客户端不承担这套桌面语义计算。MCP 在本机启动独立进程，DSH 通过本机 HTTP 调面板。访问远程模型的 Agent 可能把提供给它的摘要发送给对应服务，请按所用客户端配置判断。

| 场景 | 建议 |
| --- | --- |
| 查看榜单、关键词、曲线和本地存量数据 | Windows 基础安装包或 requirements.txt 即可。安装包内是 Python 运行时和源码，未打包向量依赖、权重或 Agent。 |
| 无独显、集显、苹果芯片、AMD 或 Intel 显卡 | 采用 CPU 方案。当前项目没有适配 MPS、DirectML、XPU 或专用 ROCm 路径。 |
| NVIDIA 显卡且 PyTorch 能执行 CUDA 运算 | 先打通 CPU，再验证 Qwen GPU。显卡型号、驱动、PyTorch 构建、可用显存和文本长度都会影响结果。 |
| 开发或长期搭建 | 从源码运行，更新 Python 后重启服务，前端改动刷新页面即可。保留 data 目录。安装版和源码版的数据库各自独立，避免同时占用 8765。 |

**Qwen3-Embedding 只负责把文本变成向量。** 聚类和榜单计算在雷达内部完成。需要撰写报告时，再接入单独安装的 Agent。没有 Agent 也能聚类。

## 1. 源码与 CPU 基线

以下命令在仓库根目录执行。建议使用 64 位 Python 3.11。Windows PowerShell 示例使用当前项目的 .venv，避免把依赖装进另一个解释器。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -m pip install -r requirements-cluster.txt
& $python radar_cli.py doctor
& $python radar_cli.py doctor --probe cpu
& $python radar_cli.py doctor --probe cpu --offline
```

Linux 或 macOS 可用以下命令。若当地平台没有对应的依赖包，请先检查 Python 版本与系统架构。

```bash
bash install.sh
.venv/bin/python -m pip install -r requirements-cluster.txt
.venv/bin/python radar_cli.py doctor --probe cpu
.venv/bin/python radar_cli.py doctor --probe cpu --offline
```

不带 probe 的 doctor 只检查当前解释器、包版本、缓存路径和设备，不下载权重、不建库。probe 会实际编码两段测试文本，检查维度、有限性和单位长度。它不使用业务数据，不读已保存的向量，也不静默切换模型。成功时 probe.ok 为 true，失败时进程返回非零。BGE CPU 走 FastEmbed 和 ONNX Runtime。首次联网准备好后再试离线探针。

## 2. CUDA 与 Qwen

先运行 nvidia-smi 查看驱动和空闲显存。如果没有此命令，先按机器厂商说明确认驱动。根据[PyTorch 安装选择器](https://pytorch.org/get-started/locally/)选择操作系统、Pip、Python 与对应的 CUDA 构建。在上一步相同的虚拟环境内安装 torch，再装 GPU 依赖。显卡较新时要选支持其计算能力的 PyTorch 构建。

下面示例复现一套实际通过探针的 Windows 配置。仅在显卡和驱动支持时使用此组合，其他组合查看[官方构建列表](https://pytorch.org/get-started/previous-versions/)。

```powershell
& $python -m pip install torch==2.6.0 --index-url https://download.pytorch.org/whl/cu124
& $python -m pip install -r requirements-gpu.txt
& $python -m pip check
& $python radar_cli.py doctor --probe gpu
& $python radar_cli.py doctor --probe gpu --offline
```

实测环境为 GTX 1650 Ti 4 GB、驱动 576.57、Python 3.11.13、PyTorch 2.6.0+cu124、sentence-transformers 5.1.1、transformers 4.56.2。Qwen GPU 输出 1024 维，BGE CPU 输出 512 维。样本探针不能保证长文本批处理永不耗尽显存。项目使用 [Qwen/Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B)，要求 transformers 4.51 或更高版本。GPU 权重用 FP16，输入最长 512 个 token。

**显存适配**按启动编码时的空闲显存选择批大小，以下数值是项目的初始策略，不是硬件支持承诺。

| 空闲显存 | 初始 batch size |
| --- | --- |
| 小于 4 GiB，或无法读取 | 2 |
| 4 至不足 6 GiB | 4 |
| 至少 6 GiB | 8 |

编码时显存不足会逐次减半至 1。模型自身无法载入或最小批次仍失败时，业务流程尝试 BGE CPU。关键词聚类还可回退到词频向量，整榜语义聚类只接受神经编码器。请以返回的 model_name、guidance 和 clustered_at 为准。历史模型名只能证明上次聚类所用的向量来源。全部向量命中缓存时不会再次运行推理。

## 3. 指定设备与缓存

按需要在**首次下载前**设置下列环境变量，然后从同一个终端启动服务。示例目录可以更换。已下载的模型不会随环境变量自动迁移。用 doctor 查看实际路径。FastEmbed 默认使用系统临时目录下的 fastembed_cache，长期部署建议指定持久目录。Hugging Face 缓存配置见[官方说明](https://huggingface.co/docs/huggingface_hub/en/package_reference/environment_variables)。

```powershell
$env:HF_HOME = 'D:\RadarModels\hf'
$env:FASTEMBED_CACHE_PATH = 'D:\RadarModels\fastembed'
$env:CUDA_VISIBLE_DEVICES = '0'
$env:RADAR_GPU_BATCH_SIZE = '2'
& $python radar_cli.py doctor --probe cpu
& $python radar_cli.py doctor --probe gpu
$env:HF_HUB_OFFLINE = '1'
& $python radar_cli.py doctor --probe gpu --offline
& $python radar_cli.py serve
```

- 多卡时选择一张可见卡，进程使用第一张可见卡。此项目不拆分模型到多张显卡。
- 只用 CPU 时设置 `$env:RADAR_DEVICE = 'cpu'` 后启动，跳过 GPU 探针。恢复自动选择可移除该变量。手动指定 `cluster --gpu` 或面板的 GPU 选项会覆盖自动偏好。
- 不指定 RADAR_GPU_BATCH_SIZE 时自动适配。手动值为 1 至 64，低显存可先设为 1。仍失败时改用 CPU。
- 断网部署应提前在相同环境准备 CPU 和所选 GPU 模型，复用对应缓存目录并复测。避免分发整个 HF_HOME，其中可能含账户令牌。离线选项只控制模型下载，在线热榜采集和部分 Agent 仍需要网络。
- Windows 计划任务和 MCP 可能有独立的进程环境。让它们使用相同的解释器、项目目录、数据库和缓存变量。用 doctor 输出的 python 路径核对。

## 4. 验收

1. 访问 [本机面板](http://127.0.0.1:8765/)，先看「分区热榜」里的采集时间和每站条数。选择「整榜语义聚类」并运行，核对实际模型、输入条数和未成组数。
2. 关键词话题至少需有 5 件作品才会尝试编码。运行 `python radar_cli.py cluster --topic-id 1 --cpu` 或 `--gpu`，按实际话题 ID 替换 1。检查 model_name、embeddings_computed、embeddings_cached 和 guidance。
3. 若只看到已缓存结果，使用 doctor --probe 单独验证推理。若 CUDA 可见但推理失败，先查 PyTorch 构建是否支持当前 GPU、模型缓存是否完整、剩余显存是否充足。若 CPU 失败，检查当前解释器的 fastembed、onnxruntime 和缓存权限。
4. Agent 按[接入指南](AGENT_SETUP.md)接入。只读历史无需重复部署模型，主动采样和重算需在装有对应依赖的环境中执行。
