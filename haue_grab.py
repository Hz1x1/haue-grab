#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
河南工程学院 新版正方教务系统 (jwglxt) 自动抢课脚本
--------------------------------------------------
只保留「自动抢课」，已去掉原版的短信通知 (Twilio)。

后端接口依据正方 jwglxt（河南工程学院 jwglxt，实测登录页无验证码）：
  GET  /xtgl/login_slogin.html                 取 csrftoken
  GET  /xtgl/login_getPublicKey.html           取 RSA 公钥
  POST /xtgl/login_slogin.html                 RSA(PKCS#1 v1.5) 加密密码登录
  GET  /xsxk/zzxkyzb_cxZzxkYzbIndex.html       自主选课页（拿页面参数 / xkkz_id）
  POST /xsxk/zzxkyzb_cxZzxkYzbPartDisplay.html 查询可选课程
  POST /xsxk/zzxkyzbjk_cxJxbWithKchZzxkYzb.html 取教学班（教师/容量/do_jxb_id）
  POST /xsxk/zzxkyzbjk_xkBcZyZzxkYzb.html      提交选课

仅使用 Python 标准库，无需 pip install 任何依赖。
"""
import argparse
import base64
import datetime
import html as html_lib
import http.cookiejar
import json
import os
import random
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
EXAMPLE_PATH = os.path.join(HERE, "config.example.json")

# 学校预设：base_urls 按顺序尝试，第一个能打开登录页的会被采用。
# 其它学校如果是新版正方 jwglxt，可在网页里选“自定义”并填入口地址（形如 https://xxx.edu.cn/jwglxt）。
SCHOOL_PRESETS = {
    "haue": {
        "name": "河南工程学院",
        "base_urls": [
            "http://106.system.haue.edu.cn/jwglxt",
            "http://124.system.haue.edu.cn/jwglxt",
            "http://125.system.haue.edu.cn/jwglxt",
        ],
    },
    "custom": {
        "name": "自定义（手动填教务入口）",
        "base_urls": [],
    },
}
DEFAULT_BASE_URLS = SCHOOL_PRESETS["haue"]["base_urls"]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# 正方选课页面里下发、但发给查询/提交接口会导致服务端报错的渲染字段
DEFAULT_BAD_KEYS = {"localeKey", "cdTsxx", "pageNumber", "queryModel", "totalResult",
                    "currentPage", "currentResult", "rangeable", "sortable"}


class SessionExpired(Exception):
    pass


class LoginError(Exception):
    pass


class JwglxtError(Exception):
    pass


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def b64_to_int(s):
    s = s.strip()
    pad = "=" * ((4 - len(s) % 4) % 4)
    return int.from_bytes(base64.b64decode(s + pad), "big")


def rsa_encrypt(plain: bytes, modulus_b64: str, exponent_b64: str, mode: str = "pkcs1") -> str:
    """正方登录密码加密。默认 PKCS#1 v1.5（type 2）填充，与正方 rsa.js 一致。"""
    n = b64_to_int(modulus_b64)
    e = b64_to_int(exponent_b64)
    k = (n.bit_length() + 7) // 8
    if mode == "raw":  # 少数学校改过的 rsa.js 不做填充
        m = int.from_bytes(plain, "big")
    else:
        if len(plain) > k - 11:
            raise LoginError("密码过长，无法用 RSA 加密")
        ps = bytes(random.SystemRandom().randrange(1, 256) for _ in range(k - 3 - len(plain)))
        em = b"\x00\x02" + ps + b"\x00" + plain
        m = int.from_bytes(em, "big")
    c = pow(m, e, n)
    return base64.b64encode(c.to_bytes(k, "big")).decode("ascii")


ATTR_RE = re.compile(r'([\w:.-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', re.S)
INPUT_RE = re.compile(r"<input\b[^>]*>", re.I)


def parse_inputs(page: str) -> dict:
    """解析页面里的 <input>，返回 name -> value（优先 hidden，含普通 name 值）。"""
    result = {}
    for tag in INPUT_RE.findall(page):
        attrs = {}
        for m in ATTR_RE.finditer(tag):
            key = m.group(1).lower()
            val = m.group(2)
            if val is None:
                val = m.group(3)
            if val is None:
                val = m.group(4)
            attrs[key] = html_lib.unescape(val or "")
        name = attrs.get("name")
        if not name:
            continue
        typ = (attrs.get("type") or "text").lower()
        if typ == "hidden" or "value" in attrs:
            result.setdefault(name, attrs.get("value", ""))
    return result


def parse_xkkz_ids(page: str) -> dict:
    """从选课首页提取 课程类型 kklxdm -> xkkz_id 的映射。"""
    mapping = {}
    # onclick="queryCourse(this,'10','<xkkz_id>','2026','2027')"
    for m in re.finditer(
            r"queryCourse\s*\(\s*this\s*,\s*['\"](\d+)['\"]\s*,\s*['\"]([^'\"]+)['\"]", page):
        mapping[m.group(1)] = m.group(2)
    # JSON / JS 变量里的 {'kklxdm':'10','xkkz_id':'...'}
    for m in re.finditer(
            r"kklxdm['\"]?\s*[:=]\s*['\"](\d+)['\"][^{}]{0,200}?xkkz_id['\"]?\s*[:=]\s*['\"]([^'\"]+)['\"]",
            page):
        mapping.setdefault(m.group(1), m.group(2))
    for m in re.finditer(r"xkkz_id['\"]?\s*[:=]\s*['\"]([^'\"]+)['\"]", page):
        mapping.setdefault("*", m.group(1))
    return mapping


def looks_like_login(page: str) -> bool:
    if not page:
        return False
    return ("login_slogin" in page and "csrftoken" in page) or "用户登录" in page


def decode_resp(raw: bytes) -> str:
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


class Http:
    def __init__(self, timeout=15, cookie_file=None):
        self.timeout = timeout
        self.cookie_file = cookie_file
        self.loaded_cookies = False
        if cookie_file:
            self.jar = http.cookiejar.LWPCookieJar(cookie_file)
            if os.path.exists(cookie_file):
                try:
                    self.jar.load(ignore_discard=True, ignore_expires=True)
                    self.loaded_cookies = len(self.jar) > 0
                except Exception:
                    self.loaded_cookies = False
        else:
            self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def save_cookies(self):
        if self.cookie_file and isinstance(self.jar, http.cookiejar.LWPCookieJar):
            try:
                self.jar.save(ignore_discard=True, ignore_expires=True)
                self.loaded_cookies = True
            except Exception:
                pass

    def request(self, method, url, data=None, headers=None, referer=None):
        hdrs = {"User-Agent": UA, "Accept": "*/*"}
        if referer:
            hdrs["Referer"] = referer
        if data is not None:
            hdrs["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            if isinstance(data, dict):
                data = urllib.parse.urlencode(data).encode("utf-8")
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                return resp.status, decode_resp(resp.read()), resp.geturl()
        except urllib.error.HTTPError as e:
            body = e.read() if hasattr(e, "read") else b""
            return e.code, decode_resp(body), getattr(e, "geturl", lambda: url)()

    def get(self, url, headers=None, referer=None):
        return self.request("GET", url, headers=headers, referer=referer)

    def post(self, url, data, headers=None, referer=None):
        return self.request("POST", url, data=data, headers=headers, referer=referer)


# --------------------------------------------------------------------------
# 教务客户端
# --------------------------------------------------------------------------
class JwClient:
    def __init__(self, base_url, username, password, timeout=15, rsa_mode="pkcs1",
                 xkxnm="", xkxqm="", cookie_file=None, log=None):
        self.base = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.log = log or print
        self.http = Http(timeout, cookie_file)
        self.rsa_mode = rsa_mode
        self.xkxnm = xkxnm
        self.xkxqm = xkxqm
        self.page_html = ""
        self.page_params = {}
        self.xkkz_map = {}
        self.logged_in = False
        self.index_url = self.base + "/xtgl/index_initMenu.html"

    # ---------- 登录 ----------
    def login(self):
        login_url = self.base + "/xtgl/login_slogin.html"
        status, page, _ = self.http.get(login_url)
        if status != 200:
            raise LoginError("无法打开登录页 HTTP %s: %s" % (status, login_url))
        params = parse_inputs(page)
        csrf = params.get("csrftoken", "")
        if not csrf:
            m = re.search(r'csrftoken[^>]*value=["\']([^"\']+)', page)
            csrf = m.group(1) if m else ""
        if not csrf:
            raise LoginError("登录页里没找到 csrftoken，页面结构可能变了")

        status, pub, _ = self.http.get(self.base + "/xtgl/login_getPublicKey.html",
                                       headers={"X-Requested-With": "XMLHttpRequest"},
                                       referer=login_url)
        try:
            pubj = json.loads(pub)
            modulus, exponent = pubj["modulus"], pubj["exponent"]
        except Exception:
            raise LoginError("获取 RSA 公钥失败: " + pub[:120])

        enc = rsa_encrypt(self.password.encode("utf-8"), modulus, exponent, self.rsa_mode)

        # 带登录页的隐藏字段（去掉重复的 mm），再覆盖 yhm/mm/csrftoken
        form = dict(params)
        form.pop("mm", None)
        form.pop("yzm", None)
        form["yhm"] = self.username
        form["mm"] = enc
        form["csrftoken"] = csrf
        form.setdefault("language", "zh_CN")

        status, out, final_url = self.http.post(login_url, form, referer=login_url)
        if "用户名或密码不正确" in out or "用户名或密码错误" in out:
            raise LoginError("用户名或密码不正确（若确定账号密码没问题，可试 rsa_mode=raw）")
        if "验证码" in out and "yzm" in out.lower() and "login_slogin" in final_url:
            raise LoginError("该账号登录需要验证码；先到浏览器手动登录一次，或把验证码识别补上（本脚本暂不处理）")
        if "login_slogin" in final_url and looks_like_login(out):
            raise LoginError("登录失败：仍停留在登录页。请检查账号密码 / 是否被要求验证码")

        self.http.save_cookies()
        self.logged_in = True

    # ---------- 选课页 ----------
    def load_select_page(self):
        url = (self.base + "/xsxk/zzxkyzb_cxZzxkYzbIndex.html"
               "?gnmkdm=N253512&layout=default&su=" + urllib.parse.quote(self.username))
        status, page, final_url = self.http.get(url, referer=self.index_url)
        if status != 200 or looks_like_login(page):
            raise SessionExpired("登录状态已失效，正在重新登录")
        if ("当前不属于选课时间" in page or "不在选课时间" in page
                or "当前不属于选课阶段" in page or "不属于选课阶段" in page):
            self.log("[提示] 教务系统当前提示：不在选课阶段内（页面仍会打开，但暂时没有选课轮次/课程）。")
        self.page_html = page
        self.page_params = parse_inputs(page)
        self.xkkz_map = parse_xkkz_ids(page)
        self.select_url = url
        return page

    def all_kklxdm(self):
        keys = [k for k in self.xkkz_map.keys() if k.isdigit()]
        return sorted(set(keys))

    def resolve_xkkz(self, kklxdm, override=""):
        if override:
            return override
        if kklxdm in self.xkkz_map and self.xkkz_map[kklxdm]:
            return self.xkkz_map[kklxdm]
        if self.xkkz_map.get("*"):
            return self.xkkz_map["*"]
        raise JwglxtError(
            "没取到 xkkz_id（选课轮次）。请在浏览器 F12 → Network 里找到 "
            "cxZzxkYzbPartDisplay 请求的 Payload，把 xkkz_id 填进 config.json 的 xkkz_id")

    # ---------- 查询课程 ----------
    def _base_page_fields(self, bad_keys):
        fields = {}
        for k, v in self.page_params.items():
            if k in bad_keys:
                continue
            # 页面按钮/分页类字段一律不带
            if k.startswith(("queryModel", "page", "btn", "search", "chosen")):
                continue
            fields[k] = v
        return fields

    def search_courses(self, keyword, kklxdm, xkkz_override="", pages=0, bad_keys=None):
        xkkz = self.resolve_xkkz(kklxdm, xkkz_override)
        bad = set(DEFAULT_BAD_KEYS) | set(bad_keys or ())
        url = (self.base + "/xsxk/zzxkyzb_cxZzxkYzbPartDisplay.html"
               "?gnmkdm=N253512&su=" + urllib.parse.quote(self.username))
        headers = {"X-Requested-With": "XMLHttpRequest"}
        result = []
        seen = set()
        page_no = 0
        while page_no < 60:
            fields = self._base_page_fields(bad)
            fields.update({
                "filter_list[0]": keyword,
                "kklxdm": kklxdm,
                "xkkz_id": xkkz,
                "kspage": str(1 + page_no * 10),
                "jspage": str(10 + page_no * 10),
            })
            if not fields.get("xkxnm") and self.xkxnm:
                fields["xkxnm"] = self.xkxnm
            if not fields.get("xkxqm") and self.xkxqm:
                fields["xkxqm"] = self.xkxqm
            status, out, _ = self.http.post(url, fields, headers=headers, referer=self.select_url)
            if looks_like_login(out):
                raise SessionExpired("登录状态已失效，正在重新登录")
            data = self._try_json(out)
            if data is None:
                # 回退：用最小字段集重试一次（有些学校不能带整页隐藏域）
                minimal = {
                    "rwlx": self.page_params.get("rwlx", "1"),
                    "xkly": self.page_params.get("xkly", "0"),
                    "bklx_id": self.page_params.get("bklx_id", "0"),
                    "sfkxq": "0", "sfkcf": "0",
                    "xkkz_id": xkkz, "cxbj": "0", "fxbj": "0",
                    "filter_list[0]": keyword, "kklxdm": kklxdm,
                    "kspage": str(1 + page_no * 10), "jspage": str(10 + page_no * 10),
                }
                status, out, _ = self.http.post(url, minimal, headers=headers, referer=self.select_url)
                data = self._try_json(out)
                if data is None:
                    raise JwglxtError("查询课程失败（返回不是 JSON，HTTP %s）：%s" % (status, out[:160]))
            tmp = data.get("tmpList") if isinstance(data, dict) else None
            if not tmp:
                if page_no == 0:
                    return []
                break
            new_count = 0
            for c in tmp:
                key = (c.get("kch_id") or c.get("kch") or "",
                       c.get("jxb") or c.get("jxbmc") or c.get("kcmc") or "")
                if key in seen:
                    continue
                seen.add(key)
                result.append(c)
                new_count += 1
            if pages and page_no + 1 >= pages:
                break
            if new_count == 0:
                break
            page_no += 1
        return result

    @staticmethod
    def _try_json(text):
        text = (text or "").strip()
        if not text or text[0] not in "[{":
            return None
        try:
            return json.loads(text)
        except Exception:
            return None

    # ---------- 取教学班 ----------
    def fetch_jxb(self, course, kklxdm, xkkz_override=""):
        xkkz = self.resolve_xkkz(kklxdm, xkkz_override)
        kch_id = course.get("kch_id") or ""
        if not kch_id:
            raise JwglxtError("课程缺少 kch_id，无法查询教学班")
        body = {
            "kch_id": kch_id,
            "xkkz_id": xkkz,
            "kklxdm": kklxdm,
            "njdm_id": course.get("njdm_id") or self.page_params.get("njdm_id", ""),
            "zyh_id": course.get("zyh_id") or self.page_params.get("zyh_id", ""),
            "xkxnm": course.get("xkxnm") or self.page_params.get("xkxnm") or self.xkxnm,
            "xkxqm": course.get("xkxqm") or self.page_params.get("xkxqm") or self.xkxqm,
        }
        headers = {"X-Requested-With": "XMLHttpRequest"}
        last = ""
        for path in ("/xsxk/zzxkyzbjk_cxJxbWithKchZzxkYzb.html",
                     "/xsxk/zzxkyzb_cxJxbWithKchZzxkYzb.html"):
            url = self.base + path + "?gnmkdm=N253512&su=" + urllib.parse.quote(self.username)
            status, out, _ = self.http.post(url, body, headers=headers, referer=self.select_url)
            if looks_like_login(out):
                raise SessionExpired("登录状态已失效，正在重新登录")
            data = self._try_json(out)
            if isinstance(data, list):
                return data
            if isinstance(data, dict) and "list" in data:
                return data["list"]
            last = out[:120]
        raise JwglxtError("获取教学班失败：" + last)

    # ---------- 提交选课 ----------
    def submit(self, course, jxb, kklxdm, xkkz_override=""):
        xkkz = self.resolve_xkkz(kklxdm, xkkz_override)
        p = self.page_params
        kch_id = course.get("kch_id") or jxb.get("kch_id") or ""
        do_jxb_id = jxb.get("do_jxb_id") or jxb.get("jxb_id") or ""
        if not do_jxb_id:
            raise JwglxtError("教学班缺少 do_jxb_id")
        kch = course.get("kch") or jxb.get("kch") or ""
        kcmc_plain = course.get("kcmc") or jxb.get("kcmc") or ""
        xf = course.get("xf") or jxb.get("xf") or ""
        kcmc = "(%s)%s" % (kch, kcmc_plain)
        if xf:
            kcmc += " - %s 学分" % xf
        rlkz = course.get("rlkz") or p.get("rlkz") or "0"
        cdrlkz = course.get("cdrlkz") or p.get("cdrlkz") or "0"
        rlzlkz = course.get("rlzlkz") or p.get("rlzlkz") or "1"
        sxbj = "1" if "1" in (rlkz, cdrlkz, rlzlkz) else "0"
        body = {
            "jxb_ids": do_jxb_id,
            "kch_id": kch_id,
            "kcmc": kcmc,
            "rwlx": course.get("rwlx") or p.get("rwlx") or "1",
            "rlkz": rlkz,
            "cdrlkz": cdrlkz,
            "rlzlkz": rlzlkz,
            "sxbj": sxbj,
            "xxkbj": course.get("xxkbj") or "0",
            "qz": "0",
            "cxbj": course.get("cxbj") or "0",
            "xkkz_id": xkkz,
            "njdm_id": course.get("njdm_id") or p.get("njdm_id", ""),
            "zyh_id": course.get("zyh_id") or p.get("zyh_id", ""),
            "kklxdm": kklxdm,
            "xklc": course.get("xklc") or p.get("xklc") or "2",
            "xkxnm": course.get("xkxnm") or p.get("xkxnm") or self.xkxnm,
            "xkxqm": course.get("xkxqm") or p.get("xkxqm") or self.xkxqm,
            "jcxx_id": course.get("jcxx_id") or "",
        }
        url = (self.base + "/xsxk/zzxkyzbjk_xkBcZyZzxkYzb.html"
               "?gnmkdm=N253512&su=" + urllib.parse.quote(self.username))
        headers = {"X-Requested-With": "XMLHttpRequest"}
        status, out, _ = self.http.post(url, body, headers=headers, referer=self.select_url)
        if looks_like_login(out):
            raise SessionExpired("登录状态已失效，正在重新登录")
        return status, out


def classify_submit(status, out):
    """把教务返回归为 ok / already / full / conflict / not_open / session / stop / unknown"""
    text = out or ""
    data = None
    try:
        if text.strip()[:1] in "{[":
            data = json.loads(text)
    except Exception:
        data = None
    flag = ""
    msg = ""
    if isinstance(data, dict):
        flag = str(data.get("flag", ""))
        msg = str(data.get("msg", "") or "")
    blob = msg + "\n" + text
    if "登录" in text and "login_slogin" in text:
        return "session", msg
    if flag in ("1", "3", "6") or "选课成功" in blob:
        return "ok", msg or ("flag=" + flag if flag else "选课成功")
    if any(w in blob for w in ("已选过", "重复选课", "已选定", "已经选过")):
        return "already", msg or "已选过"
    if any(w in blob for w in ("已满", "容量已满", "余量不足")):
        return "full", msg or "人数已满"
    if flag == "2" or "冲突" in blob:
        return "conflict", msg or "上课时间冲突"
    if any(w in blob for w in ("不在选课时间", "选课时间", "未开放", "未开始")):
        return "not_open", msg or "当前不在选课时间"
    if "无选课权限" in blob or "无操作权限" in blob:
        return "stop", msg or "无选课权限"
    if status == 910 and not flag:
        return "not_open", "HTTP 910（通常是当前不在选课时间）"
    if status in (404, 500, 502, 503, 504) and not flag:
        return "gateway", "HTTP %s" % status
    if not flag and not msg:
        return "unknown", "回包无 flag（可能是端点/参数不对或不在选课时间）"
    return "unknown", msg or text[:120]


def teacher_name(jxb):
    jsxx = jxb.get("jsxx") or ""
    if "/" in jsxx:
        parts = [x for x in jsxx.split("/") if x]
        if len(parts) >= 2:
            return parts[1]
    return jsxx


def remaining(jxb):
    try:
        cap = int(float(jxb.get("jxbrl") or jxb.get("jxbrs") or 0))
    except Exception:
        cap = 0
    try:
        used = int(float(jxb.get("yxzrs") or 0))
    except Exception:
        used = 0
    if cap:
        return cap - used
    return None


# --------------------------------------------------------------------------
# 配置 / 入口
# --------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "school": "haue",
    "base_urls": DEFAULT_BASE_URLS,
    "username": "",
    "password": "",
    "rsa_mode": "pkcs1",
    "kklxdm": "10",
    "xkkz_id": "",
    "xkxnm": "",
    "xkxqm": "",
    "interval": 0.8,
    "timeout": 8,
    "start_at": "",
    "early_submit_seconds": 5,
    "slow_interval": 300,
    "bad_keys": [],
    "targets": [
        {"kcmc": "", "teacher": "", "kch": ""}
    ],
}


def parse_start_at(text, now=None):
    """解析开抢时间。支持 'YYYY-MM-DD HH:MM[:SS]'、'HH:MM[:SS]'；纯时间已过则视为明天。"""
    if not text:
        return None
    s = str(text).strip().replace("T", " ")
    now = time.time() if now is None else now
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            return time.mktime(datetime.datetime.strptime(s, fmt).timetuple())
        except ValueError:
            continue
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = datetime.datetime.strptime(s, fmt).time()
            day = datetime.datetime.fromtimestamp(now).date()
            ts = time.mktime(datetime.datetime.combine(day, t).timetuple())
            if ts < now - 5:
                ts += 86400
            return ts
        except ValueError:
            continue
    raise ValueError("start_at 格式不对：%r（例：2026-12-28 18:00:00）" % text)


def read_config(config_path=None):
    """读取配置（不退出）。文件不存在时返回默认配置。"""
    path = config_path or CONFIG_PATH
    if not os.path.exists(path):
        return dict(DEFAULT_CONFIG)
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    return merged


def save_config(cfg, config_path=None):
    path = config_path or CONFIG_PATH
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return path


def load_config():
    if not os.path.exists(CONFIG_PATH):
        print("找不到 config.json。请双击 run_web.bat 在网页里填写，或复制 config.example.json 为 config.json 后填写。")
        print("提示：课程关键字可以先留空，用 --list 列出全部可选课程后再填。")
        sys.exit(2)
    return read_config()


def resolve_base_urls(cfg):
    urls = [str(u).strip() for u in (cfg.get("base_urls") or []) if str(u).strip()]
    if urls:
        return urls
    preset = SCHOOL_PRESETS.get(cfg.get("school") or "")
    if preset and preset.get("base_urls"):
        return list(preset["base_urls"])
    raise JwglxtError("没有配置教务系统入口 URL（base_urls）")


def pick_base(http_cls, base_urls, timeout, log=None):
    log = log or print
    for base in base_urls:
        try:
            status, page, _ = http_cls(timeout).get(base + "/xtgl/login_slogin.html")
            if status == 200 and "csrftoken" in page:
                return base
        except Exception as e:
            log("[入口] %s 连接失败：%s" % (base, e))
            continue
    raise JwglxtError("所有教务入口都连不上，请检查网络/是否在校园网内，以及入口地址是否填对")



def match_target(course, target):
    """返回 True/False：课程是否命中配置的目标。"""
    want_name = target.get("kcmc") or ""
    want_kch = target.get("kch") or ""
    cname = course.get("kcmc") or ""
    ckch = course.get("kch") or ""
    if want_kch and want_kch not in ckch:
        return False
    if want_name and want_name not in cname:
        return False
    return True


def _normalize_weekday(text):
    text = str(text or "")
    return text.replace("星期", "周").replace("礼拜", "周").replace("周天", "周日")


def schedule_text(jxb):
    """把教学班里的时间字段拼成一段文本（实际字段名随正方版本略有不同，这里全收集）。"""
    vals = []
    for k, v in (jxb or {}).items():
        if isinstance(v, (str, int, float)) and str(v).strip():
            vals.append(str(v))
    return _normalize_weekday(" ".join(vals))


def _periods_regex(periods):
    nums = re.findall(r"\d+", str(periods or ""))
    if len(nums) >= 2:
        a, b = str(int(nums[0])), str(int(nums[1]))
        return re.compile(r"(?<!\d)0*%s\s*[-~—–至,，、/]\s*0*%s(?!\d)" % (a, b))
    if len(nums) == 1:
        a = str(int(nums[0]))
        return re.compile(r"第\s*0*%s\s*节" % a)
    return None


def parse_schedule_spec(target):
    weekday = _normalize_weekday(target.get("weekday") or "")
    periods = str(target.get("periods") or "")
    tstr = target.get("time") or ""
    if tstr and (not weekday or not periods):
        toks = tstr.replace("，", " ").split()
        for tok in toks:
            if "周" in _normalize_weekday(tok):
                if not weekday:
                    weekday = _normalize_weekday(tok)
                break
        if not periods:
            periods = " ".join(tok for tok in toks if "周" not in _normalize_weekday(tok))
    return weekday, periods


def match_jxb_schedule(jxb, target):
    weekday, periods = parse_schedule_spec(target)
    if not weekday and not periods:
        return True
    text = schedule_text(jxb)
    if weekday and weekday not in text:
        return False
    if periods:
        rx = _periods_regex(periods)
        if rx and not rx.search(text):
            return False
    return True


def choose_jxb(jxbs, target):
    """按教师、上课时间过滤；优先余量 > 0 的教学班。"""
    want_teacher = target.get("teacher") or ""
    pool = [j for j in jxbs
            if (not want_teacher or want_teacher in teacher_name(j))
            and match_jxb_schedule(j, target)]
    if not pool:
        return None
    avail = [j for j in pool if (remaining(j) is None or remaining(j) > 0)]
    return (avail or pool)[0]


def _sleep(seconds, stop_event=None):
    """可中断 sleep；返回 True 表示期间收到了停止信号。"""
    end = time.time() + max(0.0, float(seconds))
    while True:
        if stop_event is not None and stop_event.is_set():
            return True
        remain = end - time.time()
        if remain <= 0:
            return False
        time.sleep(min(0.2, remain))


def build_client(cfg, log=None):
    """根据配置挑一个可用入口并创建 JwClient。"""
    log = log or print
    timeout = float(cfg.get("timeout", 8) or 8)
    base_urls = resolve_base_urls(cfg)
    base = pick_base(lambda t: Http(t), base_urls, timeout, log=log)
    log("使用入口：%s" % base)
    cookie_file = cfg.get("_cookie_file") or os.path.join(HERE, "session.cookies")
    return JwClient(base, cfg.get("username", ""), cfg.get("password", ""), timeout,
                    cfg.get("rsa_mode", "pkcs1"), cfg.get("xkxnm", ""), cfg.get("xkxqm", ""),
                    cookie_file, log=log)


def ensure_login(client, cfg, log=None, stop_event=None, quiet=False):
    """优先复用已保存 cookie；失败就登录，网络/高峰类错误无限重试。"""
    log = log or print
    if not client.logged_in and getattr(client.http, "loaded_cookies", False):
        try:
            client.load_select_page()
            client.logged_in = True
            if not quiet:
                log("已用保存的登录状态打开选课页（免登录）")
            return True
        except SessionExpired:
            pass
        except Exception as e:
            if not quiet:
                log("[免登录检查失败] %s，改为重新登录" % e)
    attempt = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            return False
        attempt += 1
        try:
            client.login()
            log("登录成功：%s" % cfg.get("username", ""))
            client.load_select_page()
            return True
        except Exception as e:
            msg = str(e)
            if "用户名或密码不正确" in msg or "需要验证码" in msg:
                log("[登录失败] %s" % msg)
                return False
            wait = min(60, 2 * attempt)
            log("[登录失败 第%d次] %s；%.0f 秒后重试（高峰期服务器卡顿会持续重试）"
                % (attempt, msg, wait))
            if _sleep(wait, stop_event):
                return False


def collect_courses(cfg, keyword="", teacher="", kklxdm=None, log=None, stop_event=None, client=None):
    """登录后查询可选课程及教学班，返回结构化结果（给 CLI --list 和网页共用）。"""
    log = log or print
    if client is None:
        client = build_client(cfg, log=log)
        if not ensure_login(client, cfg, log=log, stop_event=stop_event):
            return {"entries": [], "xkkz_map": {}, "error": "登录失败", "errors": ["登录失败"]}
    override_xkkz = cfg.get("xkkz_id") or ""
    types = [kklxdm] if kklxdm else (client.all_kklxdm() or [cfg.get("kklxdm", "10")])
    entries = []
    errors = []
    for kk in types:
        try:
            courses = client.search_courses(keyword, kk, override_xkkz)
        except SessionExpired:
            ensure_login(client, cfg, log=log, stop_event=stop_event, quiet=True)
            try:
                courses = client.search_courses(keyword, kk, override_xkkz)
            except Exception as e:
                log("[kklxdm=%s] 查询失败：%s" % (kk, e))
                errors.append(str(e))
                continue
        except Exception as e:
            log("[kklxdm=%s] 查询失败：%s" % (kk, e))
            errors.append(str(e))
            continue
        for c in courses or []:
            item = {
                "kcmc": c.get("kcmc", ""),
                "kch": c.get("kch", ""),
                "kch_id": c.get("kch_id", ""),
                "kklxdm": kk,
                "jxbs": [],
            }
            try:
                jxbs = client.fetch_jxb(c, kk, override_xkkz)
            except Exception as e:
                log("%s 取教学班失败：%s" % (c.get("kcmc", ""), e))
                jxbs = []
            for j in jxbs or []:
                t = teacher_name(j)
                if teacher and teacher not in t:
                    continue
                item["jxbs"].append({
                    "jxb": j.get("jxb", ""),
                    "do_jxb_id": j.get("do_jxb_id", ""),
                    "teacher": t,
                    "remaining": remaining(j),
                    "time": (j.get("sksj") or schedule_text(j))[:160],
                    "place": j.get("cdmc", ""),
                })
            if not item["jxbs"] and teacher:
                continue
            entries.append(item)
    return {"entries": entries, "xkkz_map": dict(getattr(client, "xkkz_map", {})),
            "error": "", "errors": errors}


def run_list(cfg, keyword="", teacher="", kklxdm=None, log=None, stop_event=None, client=None):
    """CLI --list 模式：打印课程与教学班，不提交选课。"""
    log = log or print
    res = collect_courses(cfg, keyword=keyword, teacher=teacher, kklxdm=kklxdm,
                          log=log, stop_event=stop_event, client=client)
    entries = res.get("entries") or []
    idx = 0
    for e in entries:
        idx += 1
        log("%3d. %s  课程号=%s  kch_id=%s  [kklxdm=%s]" % (
            idx, e["kcmc"], e["kch"], e["kch_id"], e["kklxdm"]))
        for j in e["jxbs"]:
            log("       - 教师:%-8s 余量:%-5s 教学班:%s  时间:%s  地点:%s" % (
                j["teacher"], ("%s" % j["remaining"]) if j["remaining"] is not None else "?",
                j["jxb"], j["time"], j["place"]))
    if not entries:
        log("没有查到课程。可能当前不在选课时间，或 xkkz_id/kklxdm 需要手动指定。")
        log("当前页面提取到的 xkkz 映射：%s" % res.get("xkkz_map"))
    return 0 if res.get("error") in ("", None) else 1


def run_grab(cfg, log=None, stop_event=None, client=None):
    """核心抢课循环。stop_event（threading.Event 风格）用于网页上点“停止”。"""
    log = log or print

    def stopped():
        return stop_event is not None and stop_event.is_set()

    try:
        start_ts = parse_start_at(cfg.get("start_at"))
    except ValueError as e:
        log("[配置错误] %s" % e)
        return 2
    early_submit = float(cfg.get("early_submit_seconds", 5) or 0)
    submit_start = (start_ts - early_submit) if start_ts else None

    try:
        if client is None:
            client = build_client(cfg, log=log)
    except JwglxtError as e:
        log("[错误] %s" % e)
        return 1

    def relogin(quiet=True):
        client.logged_in = False
        return ensure_login(client, cfg, log=log, stop_event=stop_event, quiet=quiet)

    if not ensure_login(client, cfg, log=log, stop_event=stop_event):
        if stopped():
            log("已手动停止。")
            return 0
        return 1

    override_xkkz = cfg.get("xkkz_id") or ""
    kklxdm_list = client.all_kklxdm() or [cfg.get("kklxdm", "10")]

    targets = [t for t in (cfg.get("targets") or []) if (t.get("kcmc") or t.get("kch") or "")]
    if not targets:
        log("没有配置要抢的课程。请先查询课程，然后在目标的课程名称/课程号里填写。")
        return 2

    def target_key(t):
        return (t.get("kcmc") or "", t.get("teacher") or "", t.get("kch") or "",
                t.get("weekday") or t.get("time") or "", t.get("periods") or "")

    def types_now():
        return client.all_kklxdm() or kklxdm_list

    interval = max(0.05, float(cfg.get("interval", 0.8) or 0.8))
    slow_interval = float(cfg.get("slow_interval", 300) or 300)
    log("开始抢课，目标：%s" % targets)
    if start_ts:
        log("计划开抢时间：%s，提前 %.0f 秒开始提交；开抢后轮询间隔 %.2fs"
            % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start_ts)), early_submit, interval))
    else:
        log("轮询间隔 %.2fs" % interval)

    def idle_interval(now):
        """离抢课还远时降低刷新频率，避免自己把教务系统刷爆，同时保持登录在线。"""
        if start_ts is None:
            return max(interval, 5.0)
        remain = start_ts - now
        if remain > 2 * 3600:
            return max(slow_interval, 300.0)
        if remain > 10 * 60:
            return 60.0
        if remain > 3 * 60:
            return 10.0
        if remain > 60:
            return 2.0
        return 1.0

    done = set()
    stopped_targets = set()
    missing_noted = set()
    jobs = {}
    last_try = {}
    waiting_noted = False
    ready_noted = False
    last_page_refresh = time.time()

    def build_job(t):
        """搜课程 -> 取教学班 -> 按教师/时间挑出目标教学班。"""
        tk = target_key(t)
        last_try[tk] = time.time()
        for kk in types_now():
            try:
                courses = client.search_courses(t.get("kcmc") or "", kk, override_xkkz)
            except SessionExpired:
                relogin()
                continue
            except Exception as e:
                log("[查询失败 kklxdm=%s] %s" % (kk, e))
                continue
            matched = [c for c in (courses or []) if match_target(c, t)]
            if not matched:
                continue
            for c in matched:
                tag = "[%s | 教师:%s]" % (c.get("kcmc", ""), t.get("teacher") or "任意")
                try:
                    jxbs = client.fetch_jxb(c, kk, override_xkkz)
                except SessionExpired:
                    relogin()
                    continue
                except Exception as e:
                    log("%s 取教学班失败：%s" % (tag, e))
                    continue
                if not jxbs:
                    continue
                jxb = choose_jxb(jxbs, t)
                if not jxb:
                    nm = tk + ("nomatch",)
                    if nm not in missing_noted:
                        wd, pd = parse_schedule_spec(t)
                        log("[提示] 有教学班但没匹配「教师=%s 时间=%s%s」："
                            % (t.get("teacher") or "任意", wd or "", pd or ""))
                        for j in jxbs:
                            log("      - 教师:%s 时间:%s" % (teacher_name(j), (schedule_text(j) or "")[:140]))
                        missing_noted.add(nm)
                    continue
                missing_noted.discard(tk)
                missing_noted.discard(tk + ("nomatch",))
                return {"course": c, "jxb": jxb, "kk": kk, "ts": time.time(), "tag": tag}
        return None

    def do_submit(t, job):
        """提交一次选课，返回 (结果, 消息)。"""
        c, jxb, kk = job["course"], job["jxb"], job["kk"]
        try:
            status, out = client.submit(c, jxb, kk, override_xkkz)
        except SessionExpired:
            relogin()
            return "session", "登录失效，已尝试重新登录"
        except Exception as e:
            return "error", "提交异常：%s" % e
        return classify_submit(status, out)

    while True:
        if stopped():
            log("已手动停止。")
            return 0
        now = time.time()
        pending = [t for t in targets
                   if target_key(t) not in done and target_key(t) not in stopped_targets]
        if not pending:
            log("所有目标都已抢到或已停止，程序退出。")
            return 0

        # 1) 拿选课轮次（xkkz_id）
        if not (override_xkkz or client.xkkz_map):
            try:
                client.load_select_page()
            except SessionExpired:
                relogin()
            except Exception as e:
                log("[刷新选课页失败] %s" % e)
        if not (override_xkkz or client.xkkz_map):
            if not waiting_noted:
                if start_ts:
                    log("[等待] 已登录就绪，当前不在选课阶段；计划 %s 开抢，先低频检查（约每 %.0f 秒一次）"
                        % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start_ts)),
                           idle_interval(now)))
                else:
                    log("[等待] 当前不在选课阶段，等待选课开放后自动开始（约每 %.0f 秒检查一次）"
                        % idle_interval(now))
                waiting_noted = True
            if _sleep(idle_interval(time.time()), stop_event):
                log("已手动停止。")
                return 0
            continue
        if waiting_noted:
            log("检测到选课阶段已开放！")
            waiting_noted = False

        if time.time() - last_page_refresh > 30 and start_ts is None:
            try:
                client.load_select_page()
            except SessionExpired:
                relogin()
            except Exception as e:
                log("[刷新选课页失败] %s" % e)
            last_page_refresh = time.time()

        # 2) 找到/刷新每个目标的课程+教学班缓存；开抢后每 20 秒刷新一次
        now = time.time()
        for t in pending:
            tk = target_key(t)
            job = jobs.get(tk)
            if job is None:
                if now - last_try.get(tk, 0) < 2.0:
                    continue
                built = build_job(t)
                if built:
                    jobs[tk] = built
                    log("已锁定教学班：%s 教师:%s 时间:%s 余量:%s" % (
                        built["course"].get("kcmc", ""), teacher_name(built["jxb"]),
                        (schedule_text(built["jxb"]) or "")[:60], remaining(built["jxb"])))
                elif tk not in missing_noted:
                    log("[提示] 暂未找到匹配「%s」的课程，继续轮询（选课开放或课程放出后会自动发现）"
                        % (t.get("kcmc") or t.get("kch") or ""))
                    missing_noted.add(tk)
            elif now - job["ts"] > 20.0 and (submit_start is None or time.time() >= submit_start):
                built = build_job(t)
                if built:
                    jobs[tk] = built

        # 3) 未到开抢时间：拿到课程缓存就等，别提前乱发提交
        if submit_start is not None and time.time() < submit_start:
            have = [t for t in pending if target_key(t) in jobs]
            if have and not ready_noted:
                for t in have:
                    job = jobs[target_key(t)]
                    log("[就绪] %s / 教师:%s / 时间:%s 已锁定，等待 %s 开始提交（提前 %.0f 秒）"
                        % (job["course"].get("kcmc", ""), teacher_name(job["jxb"]),
                           (schedule_text(job["jxb"]) or "")[:60],
                           time.strftime("%H:%M:%S", time.localtime(submit_start)), early_submit))
                ready_noted = True
            wait = submit_start - time.time()
            if _sleep(max(0.1, min(wait, 2.0)), stop_event):
                log("已手动停止。")
                return 0
            continue

        # 4) 提交
        for t in pending:
            if stopped():
                log("已手动停止。")
                return 0
            tk = target_key(t)
            job = jobs.get(tk)
            if not job:
                continue
            if time.time() < (submit_start or 0):
                continue
            tag = job["tag"]
            rem = remaining(job["jxb"])
            kind, msg = do_submit(t, job)
            log("%s 余量:%s 教师:%s -> %s (%s)" % (
                tag, rem if rem is not None else "?", teacher_name(job["jxb"]), kind, (msg or "")[:80]))
            if kind in ("ok", "already"):
                log("🎉 抢课成功：%s（%s）%s" % (
                    job["course"].get("kcmc", ""), teacher_name(job["jxb"]),
                    "，[已选过，视为成功]" if kind == "already" else ""))
                if os.name == "nt":
                    try:
                        import winsound
                        for _ in range(3):
                            winsound.Beep(1000, 250)
                            time.sleep(0.15)
                    except Exception:
                        pass
                done.add(tk)
                jobs.pop(tk, None)
            elif kind == "stop":
                log("   → 该课程被判定为无权限/不可选，停止抢它。")
                stopped_targets.add(tk)
                jobs.pop(tk, None)

        # 5) 下一轮
        now = time.time()
        if submit_start is not None and now < submit_start:
            delay = max(0.1, min(submit_start - now, 2.0))
        else:
            delay = interval + random.uniform(0, 0.25)
        if _sleep(delay, stop_event):
            log("已手动停止。")
            return 0


def _cli_log(msg):
    print("%s %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def main():
    ap = argparse.ArgumentParser(description="正方教务系统自动抢课（默认适配河南工程学院，无短信）")
    ap.add_argument("--web", action="store_true", help="启动本地网页界面（推荐）")
    ap.add_argument("--port", type=int, default=None, help="网页界面端口（默认 8765）")
    ap.add_argument("--no-browser", action="store_true", help="启动网页界面时不自动打开浏览器")
    ap.add_argument("--list", action="store_true", help="登录后列出匹配的课程与教学班，不提交选课")
    ap.add_argument("--keyword", default=None, help="课程名称关键字（仅用于 --list / 单目标）")
    ap.add_argument("--teacher", default=None, help="教师姓名关键字（仅用于 --list）")
    ap.add_argument("--kch", default=None, help="课程号")
    ap.add_argument("--kklxdm", default=None, help="课程类型代码（默认取配置，如 10）")
    ap.add_argument("--xkkz-id", default=None, help="手动指定选课轮次 xkkz_id")
    ap.add_argument("--base", default=None, help="手动指定教务入口，如 http://124.system.haue.edu.cn/jwglxt")
    ap.add_argument("--interval", type=float, default=None, help="开抢后的轮询间隔秒数（默认 0.8）")
    ap.add_argument("--at", default=None, help="计划开抢时间，如 \"2026-12-28 18:00:00\"（覆盖配置 start_at）")
    ap.add_argument("--time", default=None, help="上课时间关键字（覆盖配置），如 \"周五 1-2\"")
    ap.add_argument("--weekday", default=None, help="星期（覆盖配置），如 周五")
    ap.add_argument("--periods", default=None, help="节次（覆盖配置），如 1-2")
    args = ap.parse_args()

    if args.web:
        import web_ui
        return web_ui.serve(port=args.port or 8765, open_browser=not args.no_browser)

    cfg = load_config()
    if args.base:
        cfg["base_urls"] = [args.base]
    if args.kklxdm:
        cfg["kklxdm"] = args.kklxdm
    if args.xkkz_id:
        cfg["xkkz_id"] = args.xkkz_id
    if args.interval:
        cfg["interval"] = args.interval
    if args.at:
        cfg["start_at"] = args.at
    if not cfg.get("username") or not cfg.get("password"):
        print("请先在 config.json 里填入学号和密码（或运行 --web 在网页里填写）。")
        return 2

    if args.list:
        return run_list(cfg, keyword=args.keyword or "", teacher=args.teacher or "",
                        kklxdm=args.kklxdm, log=_cli_log)

    if args.keyword is not None or args.teacher is not None or args.kch is not None:
        one = {"kcmc": args.keyword or "", "teacher": args.teacher or "", "kch": args.kch or ""}
        if args.time:
            one["time"] = args.time
        if args.weekday:
            one["weekday"] = args.weekday
        if args.periods:
            one["periods"] = args.periods
        cfg["targets"] = [one]
    try:
        return run_grab(cfg, log=_cli_log)
    except KeyboardInterrupt:
        print("\n已手动停止。")
        return 0


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    sys.exit(main())
