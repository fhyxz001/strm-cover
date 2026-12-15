#!/usr/bin/env python3
"""STRM 封面提取后台：扫描 STRM 文件，抽非黑帧生成同名封面图。
只用 Python 标准库 + ffmpeg，无第三方依赖，构建更快。

v4 针对 115 网盘风控:
- 单并发 + 每文件后随机间隔 + 每 50 个长歇一次
- 只有黑屏才换时间点重试(且间隔几秒); HTTP/网络错误立刻放弃该文件,
  不再对同一条直链连发请求
- 403/429 视为风控信号, 立刻停止整轮; 连续失败 5 个也自动停止,
  避免挂一夜把整库都请求一遍加重风控
- 失败文件记在媒体目录 .strm-cover-failed.json, 普通扫描自动跳过,
  页面上可单独「重试上次失败」
"""
import json
import os
import re
import subprocess
import threading
import time
import random
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MEDIA_DIR = Path(os.environ.get("MEDIA_DIR", "/media"))
COVER_SUFFIX = os.environ.get("COVER_SUFFIX", "")  # ""=同名.jpg
SKIP_SECONDS = [float(x) for x in os.environ.get(
    "SKIP_SECONDS", "30,120,300").split(",") if x.strip()]
WORKERS = max(1, int(os.environ.get("WORKERS", "1")))
# 115 网盘风控: 每文件处理后随机歇息, 模拟正常播放节奏
DELAY_MIN = float(os.environ.get("DELAY_MIN", "3"))
DELAY_MAX = float(os.environ.get("DELAY_MAX", "8"))
# 每处理 REST_EVERY 个文件长歇 REST_MIN~REST_MAX 秒
REST_EVERY = int(os.environ.get("REST_EVERY", "50"))
REST_MIN = float(os.environ.get("REST_MIN", "60"))
REST_MAX = float(os.environ.get("REST_MAX", "120"))
# 连续失败达到这个数自动停止整轮(403/429 不等这个数, 立刻停)
MAX_CONSEC_FAIL = int(os.environ.get("MAX_CONSEC_FAIL", "5"))
PORT = int(os.environ.get("PORT", "8090"))
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36")
FAILED_FILE = MEDIA_DIR / ".strm-cover-failed.json"

state = {"running": False, "done": 0, "total": 0, "current": "", "log": []}
lock = threading.Lock()
stop_event = threading.Event()


def log(msg):
    with lock:
        state["log"] = (state["log"] + [msg])[-200:]


def load_failed():
    try:
        data = json.loads(FAILED_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_failed(failed):
    try:
        FAILED_FILE.write_text(
            json.dumps(failed, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass  # 记不上也不影响抽帧本身


def strm_files(subdirs=None):
    if not MEDIA_DIR.is_dir():
        return []
    roots = [MEDIA_DIR]
    if subdirs:
        roots = []
        for d in subdirs:
            p = (MEDIA_DIR / d).resolve()
            if MEDIA_DIR.resolve() in p.parents or p == MEDIA_DIR.resolve():
                roots.append(p)
    files = []
    for root in roots:
        if root.is_dir():
            files += [p for p in root.rglob("*")
                      if p.is_file() and p.suffix.lower() == ".strm"]
    return sorted(set(files))


def list_dirs():
    """目录树：每个目录含自身及所有子目录的 STRM 总数，供前端树形勾选。"""
    if not MEDIA_DIR.is_dir():
        return []
    own = {}
    for p in MEDIA_DIR.rglob("*"):
        if p.is_file() and p.suffix.lower() == ".strm":
            rel = str(p.parent.relative_to(MEDIA_DIR))
            own[rel] = own.get(rel, 0) + 1
    # 所有祖先目录都建节点，count 汇总子树
    nodes = {}
    for rel, c in own.items():
        parts = [] if rel == "." else rel.split("/")
        for i in range(len(parts) + 1):
            key = "/".join(parts[:i]) or "."
            nodes[key] = nodes.get(key, 0) + c
    return [{"path": k, "count": v, "depth": 0 if k == "." else k.count("/") + 1}
            for k, v in sorted(nodes.items())]


def cover_path(strm_path):
    return strm_path.with_name(strm_path.stem + COVER_SUFFIX + ".jpg")


def is_black(img_path):
    """ffmpeg signalstats 平均亮度过低视为黑屏。"""
    try:
        out = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "info", "-i", str(img_path),
             "-vf", "signalstats,metadata=print:key=lavfi.signalstats.YAVG",
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=30)
        for line in out.stderr.splitlines():
            if "YAVG=" in line:
                return float(line.rsplit("YAVG=", 1)[1]) < 12
    except Exception:
        pass
    return False


def extract_cover(strm_path, force=False):
    """返回 (结果说明, 类别): 类别 ok/skip/fail/risk。
    risk = 403/429 疑似风控, 调用方应立刻停止整轮。"""
    cover = cover_path(strm_path)
    if cover.exists() and not force:
        return "skip（已有封面）", "skip"
    lines = [ln.strip() for ln in
             strm_path.read_text(encoding="utf-8", errors="ignore").splitlines()
             if ln.strip()]
    if not lines:
        return "fail（STRM 为空）", "fail"
    url = lines[0]
    tmp = cover.with_name(cover.name + ".tmp.jpg")
    last_err = ""
    for idx, sec in enumerate(SKIP_SECONDS):
        if idx:
            # 黑屏换时间点 = 对同一直链再发一次请求, 先歇几秒
            time.sleep(random.uniform(2, 5))
        cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
        if url.lower().startswith(("http://", "https://")):
            # 只带浏览器 UA; 不开断线重连, 断了就放弃, 不对网盘连发请求
            cmd += ["-user_agent", USER_AGENT, "-rw_timeout", "30000000"]
        cmd += ["-probesize", "10000000", "-analyzeduration", "5000000",
                "-ss", str(sec), "-i", url, "-frames:v", "1",
                "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", str(tmp)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            tmp.unlink(missing_ok=True)
            return "fail（超时，已放弃不重试）", "fail"
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 500:
            if not is_black(tmp):
                tmp.replace(cover)  # 成功才覆盖，全部重做失败也不丢旧封面
                return f"ok（{sec:g}s 处抽帧）", "ok"
            last_err = "抽到的都是黑屏"
            continue  # 只有黑屏才值得换时间点再试
        # HTTP/网络/格式错误: 换时间点还是同一条直链, 不再重试
        err_text = r.stderr or ""
        m = re.search(r"(?:HTTP error|Server returned) (\d{3})", err_text)
        tmp.unlink(missing_ok=True)
        if m and m.group(1) in ("403", "429"):
            return f"fail（HTTP {m.group(1)}，疑似网盘风控）", "risk"
        err = err_text.strip().splitlines()
        # 直链可能带 token，日志里绝不回显 URL
        last_err = (err[-1].replace(url, "<直链>")[:160]
                    if err else f"ffmpeg 退出码 {r.returncode}")
        return f"fail（{last_err}）", "fail"
    tmp.unlink(missing_ok=True)
    return f"fail（{last_err}）", "fail"


def scan(force=False, subdirs=None, retry_failed=False):
    failed = load_failed()
    files = strm_files(subdirs)
    if retry_failed:
        files = [f for f in files
                 if str(f.relative_to(MEDIA_DIR)) in failed]
    stop_event.clear()
    with lock:
        state.update(running=True, done=0, total=len(files), current="")
    mode = "重试上次失败" if retry_failed else ("全部重做" if force else "补封面")
    log(f"开始{mode}：共 {len(files)} 个 STRM")
    consec_fail = 0
    processed = 0  # 真正发过请求的文件数, 用于长歇计数

    def job(f):
        nonlocal consec_fail, processed
        rel = str(f.relative_to(MEDIA_DIR))
        if stop_event.is_set():
            return
        if not force and not retry_failed and rel in failed:
            log(f"{rel}: skip（上次失败，点「重试上次失败」再试）")
            with lock:
                state["done"] += 1
            return
        with lock:
            state["current"] = rel
        try:
            result, kind = extract_cover(f, force=force)
        except Exception as e:  # 单条失败不拖垮整批
            result, kind = f"error（{e}）", "fail"
        log(f"{rel}: {result}")
        with lock:
            state["done"] += 1
        if kind == "skip":
            return
        processed += 1
        if kind == "ok":
            consec_fail = 0
            if rel in failed:
                del failed[rel]
                save_failed(failed)
        else:
            consec_fail += 1
            failed[rel] = result
            save_failed(failed)
            if kind == "risk":
                log("⚠ 疑似网盘风控，已立刻停止整轮。等一段时间再点「重试上次失败」。")
                stop_event.set()
                return
            if consec_fail >= MAX_CONSEC_FAIL:
                log(f"⚠ 已连续失败 {consec_fail} 个，自动停止整轮，"
                    "避免加重风控。查一下日志原因后再继续。")
                stop_event.set()
                return
        if REST_EVERY and processed % REST_EVERY == 0:
            rest = random.uniform(REST_MIN, REST_MAX)
            log(f"已处理 {processed} 个，长歇 {rest:.0f} 秒再继续…")
            time.sleep(rest)
        else:
            time.sleep(random.uniform(DELAY_MIN, DELAY_MAX))

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        list(pool.map(job, files))
    with lock:
        state.update(running=False, current="")
    log("已停止（未处理完）" if stop_event.is_set() else "扫描完成")


INDEX = Path(__file__).with_name("index.html")


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/dirs":
            self._send(200, json.dumps({"dirs": list_dirs()}, ensure_ascii=False))
        elif self.path == "/api/status":
            files = strm_files()
            covered = sum(1 for f in files if cover_path(f).exists())
            with lock:
                snapshot = dict(state)
            self._send(200, json.dumps(
                {**snapshot, "strm_total": len(files), "covered": covered,
                 "failed": len(load_failed())},
                ensure_ascii=False))
        else:
            self._send(404, json.dumps({"ok": False}))

    def do_POST(self):
        if self.path != "/api/scan":
            self._send(404, json.dumps({"ok": False}))
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            payload = {}
        with lock:
            running = state["running"]
        if running:
            self._send(200, json.dumps({"ok": False, "msg": "正在运行"},
                                       ensure_ascii=False))
            return
        threading.Thread(
            target=scan,
            args=(bool(payload.get("force")), payload.get("dirs") or None,
                  bool(payload.get("retry_failed"))),
            daemon=True).start()
        self._send(200, json.dumps({"ok": True}))

    def log_message(self, *args):  # 不刷容器日志
        pass


if __name__ == "__main__":
    print(f"STRM 封面提取已启动：http://0.0.0.0:{PORT}  目录 {MEDIA_DIR}",
          flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
