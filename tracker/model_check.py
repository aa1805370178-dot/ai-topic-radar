"""CLI-only diagnostics. A requested encoder must pass without a fallback or cached embeddings."""
import os
import sys
import tempfile
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .clustering import CPU_MODEL, GPU_MODEL, ZeroCostTopicEngine, qwen_batch_size


def check_environment(probe=None, offline=False):
    if offline:
        os.environ["HF_HUB_OFFLINE"] = "1"
    packages = {}
    for name in ("numpy", "scikit-learn", "fastembed", "onnxruntime", "evoc", "torch",
                 "sentence-transformers", "transformers"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            packages[name] = None
    hf = Path(os.environ.get("HF_HOME", Path(os.getenv("XDG_CACHE_HOME", Path.home() / ".cache")) / "huggingface"))
    gpu_cache = Path(os.environ.get("SENTENCE_TRANSFORMERS_HOME", os.environ.get("HF_HUB_CACHE", hf / "hub")))
    cpu_cache = Path(os.environ.get("FASTEMBED_CACHE_PATH", Path(tempfile.gettempdir()) / "fastembed_cache"))
    gpu = {"cuda_available": False}
    try:
        import torch

        gpu.update(cuda_build=torch.version.cuda, cuda_available=torch.cuda.is_available())
        if gpu["cuda_available"]:
            free, total = torch.cuda.mem_get_info()
            gpu.update(name=torch.cuda.get_device_name(), free_mib=free // 2**20, total_mib=total // 2**20,
                       batch_size=qwen_batch_size(torch), capability=list(torch.cuda.get_device_capability()))
    except (ImportError, OSError, RuntimeError) as exc:
        gpu.update(cuda_available=False, error=type(exc).__name__)
    result = {"python": sys.executable, "python_version": sys.version.split()[0], "packages": packages,
              "gpu": gpu, "cpu_cache": str(cpu_cache), "gpu_cache": str(gpu_cache),
              "auto_preference": "gpu" if gpu["cuda_available"] and packages["sentence-transformers"]
              and os.getenv("RADAR_DEVICE", "").lower() != "cpu" else "cpu",
              "offline": os.getenv("HF_HUB_OFFLINE", "").lower() in ("1", "true", "yes", "on"),
              "probe": None, "note": "依赖与设备检测不代表模型已就绪。用 --probe cpu 或 --probe gpu 实测。"}
    if probe:
        model = GPU_MODEL if probe == "gpu" else CPU_MODEL
        check = result["probe"] = {"model": model, "ok": False}
        try:
            import numpy as np

            vectors = ZeroCostTopicEngine(None)._encode(model, ["电影开播", "游戏发布"])
            if (vectors.ndim != 2 or len(vectors) != 2 or not np.isfinite(vectors).all()
                    or not np.allclose(np.linalg.norm(vectors, axis=1), 1, atol=.01)):
                raise ValueError("invalid embeddings")
            check.update(ok=True, dimension=int(vectors.shape[1]))
            result["note"] = "指定编码器实测通过，未使用话题缓存或备用模型。聚类另需 scikit-learn。"
        except Exception as exc:
            check.update(error=type(exc).__name__)
            result["note"] = "实测失败。请检查依赖、模型缓存或下载权限。GPU 还需核对驱动、PyTorch 构建和空闲显存。"
    return result
