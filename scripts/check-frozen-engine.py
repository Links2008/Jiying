"""在隔离数据目录启动冻结引擎，验证真实 API 版本、鉴权和退出。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests


def unprotect(encoded: str) -> str:
    # 复用产品中 Windows 用户级 DPAPI 的实现。
    source = Path(__file__).resolve().parents[1] / "video-subtitler"
    sys.path.insert(0, str(source))
    from app.core.windows_data import unprotect as read_credential

    return read_credential(encoded)


def main(engine: Path, state: Path):
    version = (engine.parent / "_internal/app/VERSION").read_text(encoding="utf-8").strip()
    env = os.environ | {"LOCALAPPDATA": str(state), "APPDATA": str(state), "TEMP": str(state), "TMP": str(state),
                        "HF_HOME": str(state / "hf"), "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                        "JIYING_ENABLE_DOCS": "1"}
    data = state / "VideoSubtitler"
    data.mkdir(parents=True)
    (data / "config.yaml").write_text("update:\n  yt_dlp_auto: false\n", encoding="utf-8")
    # 覆盖多语言临时目录。仅用回环服务和自生成静音，不访问外部平台。
    scratch = state / "听写 \U0001f3ac"
    scratch.mkdir()
    env.update(TEMP=str(scratch), TMP=str(scratch), NO_PROXY="localhost,127.0.0.1", no_proxy="localhost,127.0.0.1")
    name = hashlib.sha256(os.path.normcase(str(engine.parent)).encode("utf-8")).hexdigest() + ".json"
    descriptor = data / "runtime" / name
    # 独立进程加载实际随包运行库，隔离机器已有的 FFmpeg、Python 与脚本运行时。
    system = Path(os.environ["SystemRoot"])
    env["PATH"] = os.pathsep.join(map(str, (system / "System32", system)))
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        env.pop(name, None)
    # 无控制台引擎把启动异常写入临时目录。只回读本次离线自检进程的日志，保留原始失败状态。
    with subprocess.Popen([str(engine), "--check-components"], env=env, cwd=engine.parent,
                          creationflags=subprocess.CREATE_NO_WINDOW) as probe:
        try:
            status = probe.wait(timeout=90)
            if status:
                raise subprocess.CalledProcessError(status, probe.args)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if probe.poll() is None:
                probe.kill()
                probe.wait(timeout=10)
            report = scratch / "jiying" / f"engine_frozen_dump_{probe.pid}.log"
            if report.is_file():
                print(report.read_text(encoding="utf-8", errors="replace")[-4096:], file=sys.stderr)
            raise
    print("脚本运行时、离线解析脚本、显卡组件清单、模型下载模块、CPU 推理与静音检测通过")
    process = subprocess.Popen([str(engine)], env=env, cwd=engine.parent, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        with requests.Session() as http:
            http.trust_env = False
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(f"冻结引擎提前退出 {process.returncode}")
                try:
                    record = json.loads(descriptor.read_text(encoding="utf-8"))
                    assert record["pid"] == process.pid
                    api = f"http://127.0.0.1:{record['port']}"
                    headers = {"Authorization": "Bearer " + unprotect(record["token_dpapi"])}
                    if http.get(api + "/api/v1/session/health", headers=headers, timeout=1).status_code == 204:
                        break
                except (FileNotFoundError, requests.RequestException):
                    pass
                time.sleep(.2)
            else:
                raise TimeoutError("冻结引擎未就绪")

            assert http.get(api + "/api/v1/tasks", timeout=3).status_code == 401
            doc = http.get(api + "/openapi.json", headers=headers, timeout=4)
            doc.raise_for_status()
            assert doc.json()["info"]["version"] == version

            # 离线回环实测 /api/v1/probe（涵盖直链快探针与完整 yt-dlp 导入链，打包阶段拦截缺失标准库 500）
            import threading
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

            mp4_sample = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 128

            uploads = []

            class _ProbeHandler(BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_POST(self):
                    import io
                    import wave

                    if self.path != "/v1/audio/transcriptions" or self.headers.get("Authorization") != "Bearer local-test":
                        self.send_error(400)
                        return
                    payload = self.rfile.read(int(self.headers["Content-Length"]))
                    assert b"silence.wav" in payload and b"do-not-send" not in payload
                    with wave.open(io.BytesIO(payload[payload.index(b"RIFF"):]), "rb") as sample:
                        assert (sample.getframerate(), sample.getnframes(), sample.getnchannels()) == (16000, 16000, 1)
                        assert sample.readframes(16000) == bytes(32000)
                    uploads.append(self.path)
                    body = b'{"text":"","language":"zh"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_HEAD(self):
                    if self.path.endswith(".mp4"):
                        self.send_response(200)
                        self.send_header("Content-Type", "video/mp4")
                        self.send_header("Content-Length", str(len(mp4_sample)))
                        self.end_headers()
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.end_headers()

                def do_GET(self):
                    if self.path.endswith(".mp4"):
                        self.send_response(200)
                        self.send_header("Content-Type", "video/mp4")
                        self.send_header("Content-Length", str(len(mp4_sample)))
                        self.end_headers()
                        self.wfile.write(mp4_sample)
                    else:
                        body = b"<html><head><title>Plain Page</title></head><body>No video</body></html>"
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

            probe_srv = ThreadingHTTPServer(("127.0.0.1", 0), _ProbeHandler)
            probe_th = threading.Thread(target=probe_srv.serve_forever, daemon=True)
            probe_th.start()
            try:
                base_srv = f"http://127.0.0.1:{probe_srv.server_port}"
                # 1) 直链快探针应返回 200
                r_mp4 = http.post(api + "/api/v1/probe", headers=headers,
                                  json={"url": f"{base_srv}/sample.mp4", "force_refresh": True}, timeout=15)
                assert r_mp4.status_code == 200, f"直链解析失败：{r_mp4.status_code} {r_mp4.text[:300]}"
                # 2) 普通无视频页面会回退至完整 yt-dlp（检验 ftplib/urllib/yt_dlp 全链不报 500）
                r_html = http.post(api + "/api/v1/probe", headers=headers,
                                   json={"url": f"{base_srv}/empty.html", "force_refresh": True}, timeout=20)
                assert r_html.status_code != 500, f"yt-dlp 回退解析触发 500：{r_html.text[:300]}"
                # 3) 实际冻结引擎应只上传一次一秒的静音样本，不得附带用户提示词。
                cfg = {"transcriber_provider": "cloud", "asr_vendor": "openai", "asr_model": "whisper-1",
                       "asr_base_url": f"{base_srv}/v1/audio/transcriptions", "asr_api_key": "local-test",
                       "asr_prompt": "do-not-send"}
                http.post(api + "/api/v1/config", headers=headers, json=cfg, timeout=10).raise_for_status()
                response = http.post(api + "/api/v1/config/test-asr", headers=headers, timeout=25)
                assert response.status_code == 200 and len(uploads) == 1, (
                    f"听写自检失败，状态码 {response.status_code}，静音上传次数 {len(uploads)}")
                print("本地听写接口收到一秒静音，未附带提示词")
            finally:
                probe_srv.shutdown()
                probe_srv.server_close()
                probe_th.join(timeout=2)

            exit_code = 0
            for _ in range(10):
                ex = http.post(api + "/api/v1/session/exit", headers=headers, timeout=4)
                exit_code = ex.status_code
                if exit_code == 202:
                    break
                time.sleep(0.3)
            assert exit_code == 202, f"退出请求异常：{exit_code}"
            assert process.wait(timeout=10) == 0
        print(f"冻结引擎版本、会话、离线解析自检及退出全部通过，版本 {version}")
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=6)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
