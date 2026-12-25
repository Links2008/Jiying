"""让随包 QuickJS-NG 以 UTF-8 读取 Windows 命令行中的脚本路径。"""
from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile


# 与 prepare-quickjs.ps1 核对的上游 0.19.0 未签名程序一致。其他来源的程序不改写。
UPSTREAM_SHA256 = "b1315b129faab4fd7fa466946289f33446917476e86cbb5ad523124318e6628c"
UTF8_SETTINGS = (
    b'<application xmlns="urn:schemas-microsoft-com:asm.v3"><windowsSettings>'
    b'<activeCodePage xmlns="http://schemas.microsoft.com/SMI/2019/WindowsSettings">'
    b'UTF-8</activeCodePage></windowsSettings></application>'
)


def prepare(runtime: Path) -> None:
    from PyInstaller.utils.win32 import winmanifest

    if hashlib.sha256(runtime.read_bytes()).hexdigest() == UPSTREAM_SHA256:
        original = winmanifest.read_manifest_from_executable(str(runtime))
        if original.count(b"</assembly>") != 1 or b"activeCodePage" in original:
            raise RuntimeError("QuickJS-NG 的程序清单不符合预期")
        # 只更新发布目录内的副本。保留原有权限级别、系统声明和外部工具源文件。
        updated = original.replace(b"</assembly>", UTF8_SETTINGS + b"</assembly>")
        winmanifest.write_manifest_to_executable(str(runtime), updated)
        if winmanifest.read_manifest_from_executable(str(runtime)) != updated:
            raise RuntimeError("QuickJS-NG 的 UTF-8 程序清单回读不一致")

    # 同时覆盖空格、中文和常见 ANSI 代码页无法表示的补充平面字符。
    with tempfile.TemporaryDirectory(prefix="即影 脚本 ") as folder:
        script = Path(folder) / "路径 \U0001f3ac.js"
        script.write_text('console.log("ready");', encoding="utf-8")
        check = subprocess.run([str(runtime), "--script", str(script)], timeout=15,
                               creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True)
        if check.returncode or check.stdout.strip() != b"ready":
            raise RuntimeError("随包 QuickJS 无法打开跨语言临时路径，请检查其 UTF-8 支持")
    print("随包 QuickJS 的跨语言脚本路径验证通过")


if __name__ == "__main__":
    prepare(Path(sys.argv[1]).resolve(strict=True))
