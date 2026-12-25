"""本地语音识别所需的 CUDA 检测及运行库加载。"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from ..core.paths import bin_dir, data_dir

log = logging.getLogger(__name__)
_cuda_dll_handles: dict[str, object] = {}
_verified_bundled_dirs: dict[str, Path] = {}
_cuda_probe_cache: tuple[float, bool] | None = None


def _has_cuda() -> bool:
    global _cuda_probe_cache
    if os.environ.get("JIYING_CPU_ONLY") == "1":
        return False
    now = time.monotonic()
    if _cuda_probe_cache is not None and now - _cuda_probe_cache[0] < 5.0:
        return _cuda_probe_cache[1]
    try:
        if os.name == 'nt':
            import ctypes
            driver = ctypes.WinDLL('nvcuda.dll', winmode=0x800)
            driver.cuInit.argtypes, driver.cuInit.restype = [ctypes.c_uint], ctypes.c_int
            driver.cuDeviceGetCount.argtypes = [ctypes.POINTER(ctypes.c_int)]
            driver.cuDeviceGetCount.restype = ctypes.c_int
            count = ctypes.c_int()
            ok = driver.cuInit(0) == 0 and driver.cuDeviceGetCount(ctypes.byref(count)) == 0 and count.value > 0
            if ok and hasattr(driver, 'cuDriverGetVersion'):
                driver.cuDriverGetVersion.argtypes = [ctypes.POINTER(ctypes.c_int)]
                driver.cuDriverGetVersion.restype = ctypes.c_int
                drv_ver = ctypes.c_int()
                if driver.cuDriverGetVersion(ctypes.byref(drv_ver)) == 0 and 0 < drv_ver.value < 12000:
                    log.info("NVIDIA 驱动支持的 CUDA 版本过低（%s），将使用 CPU 识别", drv_ver.value)
                    ok = False
            if ok and hasattr(driver, 'cuDeviceGet') and hasattr(driver, 'cuDeviceComputeCapability'):
                driver.cuDeviceGet.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int]
                driver.cuDeviceGet.restype = ctypes.c_int
                driver.cuDeviceComputeCapability.argtypes = [
                    ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), ctypes.c_int,
                ]
                driver.cuDeviceComputeCapability.restype = ctypes.c_int
                has_supported_arch = False
                for idx in range(count.value):
                    dev, major, minor = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
                    if (driver.cuDeviceGet(ctypes.byref(dev), idx) == 0
                            and driver.cuDeviceComputeCapability(ctypes.byref(major), ctypes.byref(minor), dev.value) == 0):
                        if major.value >= 5:
                            has_supported_arch = True
                            break
                    else:
                        has_supported_arch = True
                        break
                if not has_supported_arch:
                    log.info("检测到较老 NVIDIA 架构（Compute Capability < 5.0），将使用 CPU 识别")
                    ok = False
        else:
            import ctranslate2
            ok = ctranslate2.get_cuda_device_count() > 0
    except Exception:
        ok = False
    _cuda_probe_cache = (now, ok)
    return ok


def _add_nvidia_dll_dirs(check_cancel=None, on_status=None) -> None:
    """注册随包及 pip CUDA 运行库；已成功挂载的运行库不再每次重复全盘校验 400MB DLL。"""
    import sys
    if os.name != "nt":
        return
    from .cuda_runtime import _NAMES, ensure_cuda_runtime
    bundled = bin_dir() / "cuda"
    if (bundled / "runtime.json").is_file():
        key = str(bundled.resolve())
        cached_dir = _verified_bundled_dirs.get(key)
        if cached_dir is not None and str(cached_dir.resolve()) in _cuda_dll_handles and all(
            (cached_dir / name).is_file() for name in _NAMES
        ):
            bundled = cached_dir
        else:
            bundled = ensure_cuda_runtime(bundled, data_dir() / "cache" / "cuda",
                                          check_cancel, on_status)
            _verified_bundled_dirs[key] = bundled
    candidates = [bundled] + [
        Path(base) / "nvidia" / pkg / "bin"
        for pkg in ("cublas", "cudnn") for base in list(sys.path)]
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        path = str(candidate.resolve())
        if path in _cuda_dll_handles:
            continue
        try:
            _cuda_dll_handles[path] = os.add_dll_directory(path)
            if path not in os.environ.get("PATH", "").split(os.pathsep):
                os.environ["PATH"] = path + os.pathsep + os.environ.get("PATH", "")
            log.info("已注册 CUDA 运行库目录：%s", path)
        except OSError as exc:
            log.debug("注册 CUDA 运行库目录失败（%s）：%s", path, exc)
