#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
正方教务系统自动抢课 - 本地网页界面
------------------------------------
只用 Python 标准库。启动后在浏览器打开 http://127.0.0.1:8765 ，
在页面上填写学校/入口/学号/密码/目标课程/开抢时间，点按钮即可保存配置、
查询可选课程、开始或停止抢课，并实时查看日志。

所有数据（账号密码、cookie）只保存在本机本目录，不会上传到任何服务器。
"""
import json
import os
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, "web")
sys.path.insert(0, HERE)

import haue_grab as core  # noqa: E402

STATE_LOCK = threading.Lock()
GRAB = {
    "thread": None,
    "stop_event": None,
    "logs": [],
    "log_total": 0,
    "returncode": None,
    "started_at": None,
    "finished_at": None,
}
MAX_LOGS = 5000


# ---------------------------------------------------------------------------
# 日志与状态
# ---------------------------------------------------------------------------
def append_log(msg):
    line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
    with STATE_LOCK:
        GRAB["logs"].append(line)
        GRAB["log_total"] += 1
        if len(GRAB["logs"]) > MAX_LOGS:
            del GRAB["logs"][:1000]


def is_running():
    t = GRAB.get("thread")
    return bool(t is not None and t.is_alive())


def logs_since(since):
    with STATE_LOCK:
        total = GRAB["log_total"]
        base = total - len(GRAB["logs"])
        start = max(0, min(since - base, len(GRAB["logs"])))
        return list(GRAB["logs"][start:]), total, base


def _grab_worker(cfg):
    try:
        rc = core.run_grab(cfg, log=append_log, stop_event=GRAB["stop_event"])
    except Exception as e:  # 后台线程异常要写进日志，不能静默死掉
        append_log("[异常] %s" % e)
        traceback.print_exc()
        rc = 1
    with STATE_LOCK:
        GRAB["returncode"] = rc
        GRAB["finished_at"] = time.time()
    append_log("任务结束（返回码 %s）。" % rc)


# ---------------------------------------------------------------------------
# 配置校验
# ---------------------------------------------------------------------------
def _to_float(value, default, lo, hi, name):
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s 需要是数字" % name)
    if v != v:  # NaN
        raise ValueError("%s 需要是数字" % name)
    return max(lo, min(hi, v))


def sanitize_config(data):
    """把网页提交的 JSON 整理成安全、完整的配置。"""
    if not isinstance(data, dict):
        raise ValueError("配置格式不对")

    cfg = dict(core.DEFAULT_CONFIG)
    cfg["base_urls"] = list(core.DEFAULT_CONFIG["base_urls"])
    cfg["targets"] = []

    school = str(data.get("school") or "haue")
    if school not in core.SCHOOL_PRESETS:
        school = "custom"
    cfg["school"] = school

    urls = data.get("base_urls") or []
    if isinstance(urls, str):
        urls = urls.replace(",", "\n").splitlines()
    cleaned = []
    for u in urls:
        u = str(u).strip().rstrip("/")
        if not u:
            continue
        if not (u.startswith("http://") or u.startswith("https://")):
            raise ValueError("教务入口 URL 需要以 http:// 或 https:// 开头：%s" % u)
        cleaned.append(u)
    if cleaned:
        cfg["base_urls"] = cleaned
    else:
        preset = core.SCHOOL_PRESETS.get(school) or {}
        cfg["base_urls"] = list(preset.get("base_urls") or [])

    cfg["username"] = str(data.get("username") or "").strip()
    cfg["password"] = str(data.get("password") or "")
    rsa_mode = str(data.get("rsa_mode") or "pkcs1")
    cfg["rsa_mode"] = rsa_mode if rsa_mode in ("pkcs1", "raw") else "pkcs1"
    cfg["kklxdm"] = str(data.get("kklxdm") or "10").strip() or "10"
    cfg["xkkz_id"] = str(data.get("xkkz_id") or "").strip()
    cfg["xkxnm"] = str(data.get("xkxnm") or "").strip()
    cfg["xkxqm"] = str(data.get("xkxqm") or "").strip()

    start_at = str(data.get("start_at") or "").strip()
    if start_at:
        try:
            core.parse_start_at(start_at)
        except ValueError as e:
            raise ValueError("开抢时间格式不对：%s" % e)
    cfg["start_at"] = start_at
    cfg["early_submit_seconds"] = _to_float(
        data.get("early_submit_seconds", 5), 5, 0, 120, "提前提交秒数")
    cfg["interval"] = _to_float(data.get("interval", 0.8), 0.8, 0.05, 60, "轮询间隔")
    cfg["timeout"] = _to_float(data.get("timeout", 8), 8, 2, 60, "超时时间")
    cfg["slow_interval"] = _to_float(
        data.get("slow_interval", 300), 300, 5, 3600, "低频检查间隔")

    targets = data.get("targets") or []
    if not isinstance(targets, list):
        raise ValueError("目标课程需要是列表")
    out_targets = []
    for t in targets:
        if not isinstance(t, dict):
            continue
        item = {
            "kcmc": str(t.get("kcmc") or "").strip(),
            "teacher": str(t.get("teacher") or "").strip(),
            "kch": str(t.get("kch") or "").strip(),
            "weekday": str(t.get("weekday") or "").strip(),
            "periods": str(t.get("periods") or "").strip(),
        }
        if t.get("time"):
            item["time"] = str(t.get("time")).strip()
        if any(item.get(k) for k in ("kcmc", "kch")):
            out_targets.append(item)
    cfg["targets"] = out_targets
    cfg.setdefault("bad_keys", [])
    return cfg


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "ZhengFangGrab/1.0"

    def log_message(self, fmt, *args):  # 安静一点，只在控制台打印重要请求
        pass

    # ---------- 工具 ----------
    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_ok(self, **kw):
        kw["ok"] = True
        self.send_json(kw)

    def send_error_json(self, msg, status=400):
        self.send_json({"ok": False, "error": str(msg)}, status)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("请求内容不是合法 JSON")

    # ---------- GET ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path in ("/", "/index.html"):
                self.serve_index()
            elif path == "/api/config":
                cfg = core.read_config()
                presets = [{"id": k, "name": v["name"], "base_urls": v["base_urls"]}
                           for k, v in core.SCHOOL_PRESETS.items()]
                with STATE_LOCK:
                    rc = GRAB["returncode"]
                self.send_ok(config=cfg, presets=presets, running=is_running(), returncode=rc)
            elif path == "/api/status":
                qs = parse_qs(parsed.query)
                try:
                    since = int((qs.get("since") or ["0"])[0])
                except ValueError:
                    since = 0
                lines, total, base = logs_since(since)
                with STATE_LOCK:
                    rc = GRAB["returncode"]
                self.send_ok(running=is_running(), logs=lines, total=total, base=base,
                             returncode=rc)
            else:
                self.send_error_json("未知接口：" + path, 404)
        except Exception as e:
            self.send_error_json("服务端错误：%s" % e, 500)

    def serve_index(self):
        path = os.path.join(WEB_DIR, "index.html")
        if not os.path.exists(path):
            self.send_error_json("找不到网页文件 web/index.html", 500)
            return
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---------- POST ----------
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            data = self.read_json()
            if path == "/api/config":
                cfg = sanitize_config(data)
                core.save_config(cfg)
                self.send_ok(config=cfg, message="配置已保存到 config.json")
            elif path == "/api/list":
                self.handle_list(data)
            elif path == "/api/start":
                self.handle_start()
            elif path == "/api/stop":
                self.handle_stop()
            else:
                self.send_error_json("未知接口：" + path, 404)
        except ValueError as e:
            self.send_error_json(e, 400)
        except Exception as e:
            traceback.print_exc()
            self.send_error_json("服务端错误：%s" % e, 500)

    def handle_list(self, data):
        if is_running():
            self.send_error_json("抢课正在进行中，请先停止再查询课程", 409)
            return
        cfg = core.read_config()
        if not cfg.get("username") or not cfg.get("password"):
            self.send_error_json("请先填写学号和密码并保存配置", 400)
            return
        keyword = str(data.get("keyword") or "").strip()
        teacher = str(data.get("teacher") or "").strip()
        kklxdm = str(data.get("kklxdm") or "").strip() or None
        log_lines = []

        def log(msg):
            line = "%s %s" % (time.strftime("%H:%M:%S"), msg)
            log_lines.append(line)

        res = core.collect_courses(cfg, keyword=keyword, teacher=teacher, kklxdm=kklxdm, log=log)
        if res.get("error"):
            self.send_json({"ok": False, "error": res["error"], "logs": log_lines}, 200)
            return
        entries = res.get("entries") or []
        notice = ""
        if not entries and res.get("errors"):
            notice = "查询没有成功：" + "；".join(dict.fromkeys(res["errors"]))
        self.send_ok(entries=entries, xkkz_map=res.get("xkkz_map") or {},
                     logs=log_lines, notice=notice)

    def handle_start(self):
        if is_running():
            self.send_error_json("已经在运行中，请先停止", 409)
            return
        cfg = core.read_config()
        if not cfg.get("username") or not cfg.get("password"):
            self.send_error_json("请先填写学号和密码并保存配置", 400)
            return
        targets = [t for t in (cfg.get("targets") or []) if (t.get("kcmc") or t.get("kch"))]
        if not targets:
            self.send_error_json("请至少填写一个目标课程（课程名或课程号）并保存配置", 400)
            return
        try:
            if cfg.get("start_at"):
                core.parse_start_at(cfg["start_at"])
        except ValueError as e:
            self.send_error_json("开抢时间格式不对：%s" % e, 400)
            return
        core.save_config(cfg)
        cfg = json.loads(json.dumps(cfg, ensure_ascii=False))  # 快照，避免线程读到一半改动
        with STATE_LOCK:
            GRAB["logs"] = []
            GRAB["log_total"] = 0
            GRAB["returncode"] = None
            GRAB["started_at"] = time.time()
            GRAB["finished_at"] = None
            GRAB["stop_event"] = threading.Event()
            t = threading.Thread(target=_grab_worker, args=(cfg,), daemon=True, name="grab-worker")
            GRAB["thread"] = t
            t.start()
        self.send_ok(message="已开始抢课")

    def handle_stop(self):
        ev = GRAB.get("stop_event")
        if is_running() and ev is not None:
            ev.set()
            self.send_ok(message="已发送停止信号，正在收尾（等待中的请求最多一个超时时间后结束）")
        else:
            self.send_ok(message="当前没有在运行的任务")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def serve(host="127.0.0.1", port=8765, open_browser=True):
    """启动本地网页服务。只监听 127.0.0.1，局域网/外网访问不到。"""
    httpd = None
    last_err = None
    for p in range(port, port + 20):
        try:
            httpd = ThreadingHTTPServer((host, p), Handler)
            port = p
            break
        except OSError as e:
            last_err = e
            continue
    if httpd is None:
        print("启动网页服务失败：%s" % last_err)
        return 1
    url = "http://%s:%d" % (host, port)
    print("=" * 52)
    print("  正方抢课助手 已启动")
    print("  在浏览器打开：%s" % url)
    print("  这个窗口不要关；按 Ctrl+C 停止服务")
    print("  所有数据只保存在本机，不会上传。")
    print("=" * 52, flush=True)
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止网页服务。")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="正方抢课助手 本地网页界面")
    ap.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = ap.parse_args()
    sys.exit(serve(port=args.port, open_browser=not args.no_browser))
