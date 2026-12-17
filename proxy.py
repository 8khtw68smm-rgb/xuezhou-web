#!/usr/bin/env python3
# 学舟 · 极简后端代理（零依赖，Python 3.8+ 自带库）
# 作用：把 API Key 藏在服务端，前端只拿到一个地址；同时处理 CORS 和每日额度。
#
# 本地自测（上游指向本机 Ollama）：
#   UPSTREAM=http://127.0.0.1:11434/v1 python3 server/proxy.py
# 上线（上游指向 OpenRouter 的免费开源模型）：
#   UPSTREAM=https://openrouter.ai/api/v1 UPSTREAM_KEY=sk-or-xxx \
#   ALLOWED_ORIGINS=https://你的站点 DAILY_LIMIT=80 python3 server/proxy.py

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8787"))
UPSTREAM = os.environ.get("UPSTREAM", "http://127.0.0.1:11434/v1").rstrip("/")
KEY = os.environ.get("UPSTREAM_KEY", "")
UPSTREAM2 = os.environ.get("UPSTREAM2", "").rstrip("/")      # 可选的第二上游（如 OpenRouter）
KEY2 = os.environ.get("UPSTREAM2_KEY", "")
ORIGINS = [s.strip() for s in os.environ.get("ALLOWED_ORIGINS", "*").split(",") if s.strip()]
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "80"))
PER_REQ_TOKEN_LIMIT = int(os.environ.get("PER_REQ_TOKEN_LIMIT", "10000"))  # 每人每次请求 token 上限（输入+输出）
DAILY_TOKEN_LIMIT = int(os.environ.get("DAILY_TOKEN_LIMIT", "60000"))    # 每人每天 token 上限
DEFAULT_MAX_OUT = int(os.environ.get("DEFAULT_MAX_OUT", "1200"))          # 页面没给 max_tokens 时的默认输出上限
MODEL_ALLOW = [m.strip() for m in os.environ.get("MODEL_ALLOW", "").split(",") if m.strip()]  # 非空则只允许这些模型
DEFAULT_MODEL = os.environ.get("DEFAULT_MODEL", "").strip()                               # 客户端没指定模型时的默认值
REASONING_EFFORT = os.environ.get("REASONING_EFFORT", "").strip()                         # 如 none/low，用于关掉思考省时间
PAGE_DIR = os.environ.get("PAGE_DIR", "")  # 设了就直接把页面也托管出去，一个地址搞定
PAGE_INDEX = os.environ.get("PAGE_INDEX", "index.html")  # 首页文件名（如 学舟.html）

MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
        ".ico": "image/x-icon", ".woff2": "font/woff2"}

buckets = {}  # cid -> {"day": "2026-01-01", "calls": 0, "tok": 0}


def est_tokens(x):
    """粗估 token：中文约 0.75 token/字，其它约 3.5 字符/token（偏保守，宁紧不松）"""
    if not isinstance(x, str):
        x = json.dumps(x, ensure_ascii=False)
    cjk = 0
    for ch in x:
        if "\u4e00" <= ch <= "\u9fff":
            cjk += 1
    other = len(x) - cjk
    return int(cjk * 0.75 + other / 3.5) + 8


def bucket_of(cid):
    today = date.today().isoformat()
    b = buckets.get(cid)
    if not b or b.get("day") != today:
        b = {"day": today, "calls": 0, "tok": 0}
        buckets[cid] = b
    return b


def client_id(headers, ip):
    cid = (headers.get("X-Client-Id") or "").strip()
    if cid and len(cid) <= 64:
        return "u:" + cid
    return "ip:" + ip


def over_quota(ip):
    b = bucket_of("ip:" + ip)
    if b["calls"] >= DAILY_LIMIT:
        return True
    b["calls"] += 1
    return False


def cors(origin):
    allow = "*" if "*" in ORIGINS else (origin if origin in ORIGINS else "")
    return {
        "Access-Control-Allow-Origin": allow or "null",
        "Access-Control-Allow-Headers": "content-type,authorization",
        "Access-Control-Allow-Methods": "POST,GET,OPTIONS",
        "Access-Control-Max-Age": "86400",
        "Vary": "Origin",
    }


def over_quota(ip):
    today = date.today().isoformat()
    day, n = buckets.get(ip, (today, 0))
    if day != today:
        buckets[ip] = (today, 1)
        return False
    if n >= DAILY_LIMIT:
        return True
    buckets[ip] = (today, n + 1)
    return False



RES_INDEX = os.environ.get("RES_INDEX", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "resources.json"))
_mat_cache = {}


def strip_html(h):
    h = re.sub(r"<(script|style|nav|header|footer)[\s\S]*?</\1>", " ", h, flags=re.I)
    h = re.sub(r"<[^>]+>", " ", h)
    h = re.sub(r"&[a-z]+;", " ", h)
    return re.sub(r"\s+", " ", h).strip()


def open_material(q, limit=2, chars=2600):
    """按科目关键词找开放教材，抓正文并截断（供 RAG 使用）"""
    try:
        idx = json.load(open(RES_INDEX, encoding="utf-8"))
    except Exception:
        return []
    subj = None
    for s in idx.get("subjects", []):
        if any(k.lower() in q.lower() for k in s["keys"]):
            subj = s
            break
    if not subj:
        return []
    out = []
    for page in subj["pages"][:limit]:
        url = subj["base"] + page
        if url in _mat_cache:
            out.append(_mat_cache[url])
            continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                body = strip_html(r.read().decode("utf-8", "ignore"))
        except Exception:
            continue
        if len(body) < 400:
            continue
        item = {"title": subj["book"] + " · " + page.replace("-", " ")[:40],
                "url": url, "text": body[:chars]}
        _mat_cache[url] = item
        out.append(item)
    return out



MAT_DIR = os.path.join(os.path.dirname(RES_INDEX), "materials")


def mat_slug(q):
    return re.sub(r"[^\w\u4e00-\u9fff]+", "_", q)[:40] or "misc"


def local_material(q, limit=2, chars=2600):
    """先查本地资料库：老师/同学录入过的资料，按科目关键词匹配"""
    if not os.path.isdir(MAT_DIR):
        return []
    hits = []
    for fn in sorted(os.listdir(MAT_DIR)):
        if not fn.endswith(".json"):
            continue
        try:
            d = json.load(open(os.path.join(MAT_DIR, fn), encoding="utf-8"))
        except Exception:
            continue
        keys = d.get("keys") or []
        if not any(k and (k.lower() in q.lower() or q.lower() in k.lower()) for k in keys):
            continue
        for doc in d.get("docs", []):
            hits.append({"title": doc.get("title") or d.get("subject", fn), "url": doc.get("url", ""),
                         "text": (doc.get("text") or "")[:chars], "src": "本地资料库"})
            if len(hits) >= limit:
                return hits
    return hits


def save_material(subject, title, url, text):
    os.makedirs(MAT_DIR, exist_ok=True)
    fn = os.path.join(MAT_DIR, mat_slug(subject) + ".json")
    d = {"subject": subject, "keys": [subject], "docs": []}
    if os.path.exists(fn):
        try:
            d = json.load(open(fn, encoding="utf-8"))
        except Exception:
            pass
        if subject not in d.get("keys", []):
            d.setdefault("keys", []).append(subject)
    for doc in d["docs"]:
        if doc.get("title") == title:
            doc["text"] = text
            doc["url"] = url
            break
    else:
        d["docs"].append({"title": title, "url": url, "text": text})
    json.dump(d, open(fn, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return fn



BANK_DIR = os.path.join(os.path.dirname(RES_INDEX), "banks")
BANK_KEYS = {"cet4": ("四级", "cet4", "cet-4"), "cet6": ("六级", "cet6", "cet-6")}
_banks = None


def load_banks():
    """加载 data/banks/*.json（多来源、多科目）"""
    global _banks
    if _banks is not None:
        return _banks
    banks = {}
    files = []
    if os.path.isdir(BANK_DIR):
        files = [os.path.join(BANK_DIR, f) for f in sorted(os.listdir(BANK_DIR)) if f.endswith(".json")]
    old = os.path.join(os.path.dirname(RES_INDEX), "cet4_bank.json")   # 兼容最早的单文件题库
    if os.path.exists(old):
        files.append(old)
    for fn in files:
        try:
            d = json.load(open(fn, encoding="utf-8"))
        except Exception:
            continue
        exam = d.get("exam") or os.path.basename(fn).split("_")[0]
        if not d.get("papers"):
            continue
        if exam in banks:   # 同科目多文件：合并试卷
            have = {(p.get("year"), p.get("set")) for p in banks[exam]["papers"]}
            banks[exam]["papers"] += [p for p in d["papers"] if (p.get("year"), p.get("set")) not in have]
        else:
            d.setdefault("exam", exam)
            d.setdefault("label", "大学英语四级（CET-4）" if exam == "cet4" else exam.upper())
            banks[exam] = d
    _banks = banks
    return banks


def match_exam(q):
    """从科目名判断考哪种卷：四级/六级"""
    s = (q or "").lower().replace(" ", "")
    has4 = any(k in s for k in BANK_KEYS["cet4"])
    has6 = any(k in s for k in BANK_KEYS["cet6"])
    if has4 and not has6:
        return "cet4"
    if has6 and not has4:
        return "cet6"
    if has4 and has6:
        return None
    if "大学英语" in s or "英语" in s or "english" in s:
        return "cet4"
    return None


def bank_index(q):
    """题库索引：只返回每套的元信息，正文按 id 单独取"""
    exam = match_exam(q)
    d = load_banks().get(exam) if exam else None
    if not d:
        return {"query": q, "exam": "", "label": "", "total": 0, "years": []}
    years = {}
    for p in d.get("papers", []):
        ps = p.get("passages") or []
        item = {"id": "%s-%s-%s" % (exam, p.get("year"), p.get("set")),
                "set": p.get("set"),
                "passages": len(ps),
                "questions": sum(len(x.get("questions") or []) for x in ps),
                "answers": p.get("answer_keys") or 0,
                "writing": bool(p.get("writing")),
                "translation": bool(p.get("translation"))}
        years.setdefault(p.get("year") or "", []).append(item)
    return {"query": q, "exam": exam, "label": d.get("label", ""), "source": d.get("source", ""),
            "total": len(d.get("papers", [])), "years": [{"year": y, "papers": years[y]} for y in sorted(years, reverse=True)]}


def bank_paper(pid):
    """按 id（如 cet4-2025.12-1）取单套完整内容"""
    parts = (pid or "").split("-")
    if len(parts) != 3:
        return None
    exam, year, st = parts[0], parts[1], parts[2]
    d = load_banks().get(exam)
    if not d:
        return None
    for p in d.get("papers", []):
        if str(p.get("year")) == year and str(p.get("set")) == st:
            p = dict(p)
            p["id"] = pid
            p["exam"] = exam
            p["label"] = d.get("label", "")
            p["source"] = d.get("source", "")
            return p
    return None


_search_cache = {}
_page_cache = {}
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")


def fetch_page(url, timeout=5, maxbytes=900000):
    """抓网页正文（带缓存，失败返回空串）"""
    if url in _page_cache:
        return _page_cache[url]
    txt = ""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(maxbytes)
            enc = r.headers.get_content_charset() or "utf-8"
        txt = strip_html(raw.decode(enc, "ignore"))
    except Exception:
        txt = ""
    _page_cache[url] = txt
    return txt


BLOCK_HOSTS = ("docin.com", "doc88.com", "wenku.baidu.com", "360doc.com", "wenku.so.com",
               "zizhiok.com", "renrendoc.com", "book118.com", "doc.sogou.com")


def web_material(q, limit=2, chars=2200):
    """自动从网上取可引用的教材/讲义正文（不依赖用户导入教材）"""
    hits = [h for h in web_search(q + " 教材 知识点", 10)
            if h.get("url") and not any(b in h["url"] for b in BLOCK_HOSTS)][:5]
    if not hits:
        return []
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=3) as ex:
        texts = list(ex.map(lambda h: fetch_page(h["url"]), hits))
    out = []
    for h, t in zip(hits, texts):
        body = t if len(t) >= 600 else (h.get("snippet") or "")
        if len(body) < 200:
            continue
        out.append({"title": h["title"], "url": h["url"], "text": body[:chars], "src": "网络讲义"})
        if len(out) >= limit:
            break
    return out


def exam_search(q, limit=6):
    """检索该科目的期末试卷/真题页（非英语科目也能找到网络真题）"""
    hits = web_search(q + " 期末试卷 真题 答案", 8)
    return [h for h in hits if h.get("url")][:limit]


def _parse_so(html, limit):
    """解析 360 搜索结果（data-mdurl 是真实地址）"""
    out = []
    for m in re.finditer(r'<li class="res-list"[\s\S]*?</li>', html):
        blk = m.group(0)
        h3 = re.search(r'<h3[^>]*class="res-title[^"]*"[^>]*>([\s\S]*?)</h3>', blk)
        if not h3:
            continue
        a = re.search(r'<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>', h3.group(1))
        if not a:
            continue
        md = re.search(r'data-mdurl="([^"]+)"', h3.group(1))
        url = md.group(1) if md else a.group(1)
        title = strip_html(a.group(2))
        sm = (re.search(r'class="res-list-summary"[^>]*>([\s\S]*?)</span>', blk)
              or re.search(r'class="res-desc"[^>]*>([\s\S]*?)</p>', blk))
        snip = strip_html(sm.group(1)) if sm else ""
        if title and url.startswith("http"):
            out.append({"title": title[:120], "url": url, "snippet": snip[:300]})
        if len(out) >= limit:
            break
    return out


def _parse_bing(html, limit):
    out = []
    for m in re.finditer(r'<li class="b_algo"[\s\S]*?</li>', html):
        blk = m.group(0)
        tm = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>', blk)
        if not tm:
            continue
        title = strip_html(tm.group(2))
        sm = re.search(r'<p[^>]*>([\s\S]*?)</p>', blk)
        snip = strip_html(sm.group(1)) if sm else ""
        if title and tm.group(1).startswith("http"):
            out.append({"title": title[:120], "url": tm.group(1), "snippet": snip[:300]})
        if len(out) >= limit:
            break
    return out


def web_search(q, limit=5):
    """先 360 再 Bing：360 对中文长词的切分更准，且直接给真实地址"""
    key = q.strip()
    if key in _search_cache:
        return _search_cache[key]
    quote = urllib.parse.quote(q)
    out = []
    for url, parser in (("https://www.so.com/s?q=" + quote, _parse_so),
                        ("https://cn.bing.com/search?q=" + quote + "&setlang=zh-CN&count=10", _parse_bing)):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
            with urllib.request.urlopen(req, timeout=8) as r:
                html = r.read().decode("utf-8", "ignore")
            out = parser(html, limit)
        except Exception:
            out = []
        if out:
            break
    _search_cache[key] = out
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 安静一点，只留错误
        pass

    def _cors_headers(self):
        return cors(self.headers.get("Origin", ""))

    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        for k, v in self._cors_headers().items():
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        for k, v in self._cors_headers().items():
            self.send_header(k, v)
        self.end_headers()

    def _serve_page(self):
        rel = self.path.split("?")[0].lstrip("/") or PAGE_INDEX
        full = os.path.normpath(os.path.join(PAGE_DIR, rel))
        if not full.startswith(os.path.abspath(PAGE_DIR)) or not os.path.isfile(full):
            full = os.path.join(PAGE_DIR, PAGE_INDEX)  # 单文件应用：兜底回首页
        if not os.path.isfile(full):
            return self._send_json(404, {"error": "page not found"})
        data = open(full, "rb").read()
        ext = os.path.splitext(full)[1].lower()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _proxy(self, method):
        path = self.path
        if not path.startswith("/v1/"):
            if PAGE_DIR:
                return self._serve_page()
            return self._send_json(404, {"error": "not found"})
        body = None
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            body = self.rfile.read(length)

        if path.endswith("/chat/completions"):
            ip = (self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                  or self.client_address[0])
            cid = client_id(self.headers, ip)
            b = bucket_of(cid)

            if b["calls"] >= DAILY_LIMIT:
                return self._send_json(429, {"error": {"message": "今天的次数用完了（每人每天 %d 次），明天再来" % DAILY_LIMIT}})
            if b["tok"] >= DAILY_TOKEN_LIMIT:
                return self._send_json(429, {"error": {"message": "今天的 token 额度用完了（每人每天 %d），明天再来" % DAILY_TOKEN_LIMIT}})

            # 每次请求：输入 + 输出 不得超过 PER_REQ_TOKEN_LIMIT
            if body:
                try:
                    obj = json.loads(body.decode("utf-8"))
                except Exception:
                    obj = None
                if isinstance(obj, dict):
                    mdl = obj.get("model") or DEFAULT_MODEL
                    if MODEL_ALLOW and mdl not in MODEL_ALLOW:
                        return self._send_json(403, {"error": {
                            "message": "本服务只开放 %s，不支持 %s" % ("/".join(MODEL_ALLOW), mdl)}})
                    if mdl:
                        obj["model"] = mdl
                    if REASONING_EFFORT:
                        obj["reasoning_effort"] = REASONING_EFFORT
                    intok = est_tokens(obj.get("messages") or obj.get("prompt") or "")
                    want = obj.get("max_tokens") or obj.get("max_completion_tokens") or DEFAULT_MAX_OUT
                    try:
                        want = int(want)
                    except Exception:
                        want = DEFAULT_MAX_OUT
                    room = PER_REQ_TOKEN_LIMIT - intok
                    if room < 120:
                        return self._send_json(413, {"error": {
                            "message": "这次输入约 %d token，已超过单次上限 %d。请缩短教材节选或减少题目数量后重试。" % (intok, PER_REQ_TOKEN_LIMIT),
                            "input_tokens": intok, "limit": PER_REQ_TOKEN_LIMIT}})
                    if want > room:
                        obj["max_tokens"] = room
                        if "max_completion_tokens" in obj:
                            obj.pop("max_completion_tokens", None)
                        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                        want = room
                    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                    b["calls"] += 1
                    b["tok"] += intok + want
                    self._used = {"cid": cid, "input": intok, "output": want}

        url = UPSTREAM + path[len("/v1"):]
        headers = {"Content-Type": self.headers.get("Content-Type", "application/json")}
        if KEY:
            headers["Authorization"] = "Bearer " + KEY

        # 按模型名分流：带 "/" 的走第二上游（OpenRouter 等），其余走本地
        if UPSTREAM2 and body:
            try:
                model = json.loads(body.decode("utf-8")).get("model", "")
            except Exception:
                model = ""
            if isinstance(model, str) and "/" in model:
                url = UPSTREAM2 + path[len("/v1"):]
                headers.pop("Authorization", None)
                if KEY2:
                    headers["Authorization"] = "Bearer " + KEY2
        if self.headers.get("Accept"):
            headers["Accept"] = self.headers["Accept"]

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            resp = urllib.request.urlopen(req, timeout=300)
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "ignore")
            return self._send_json(e.code, {"error": {"message": detail[:500]}})
        except Exception as e:
            return self._send_json(502, {"error": {"message": "后端连不上上游模型服务：%s" % e}})

        self.send_response(resp.status)
        for k, v in self._cors_headers().items():
            self.send_header(k, v)
        self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
        self.send_header("Cache-Control", "no-cache")
        if resp.headers.get("Transfer-Encoding") == "chunked" or "text/event-stream" in (resp.headers.get("Content-Type") or ""):
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                chunk = resp.read(2048)
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        else:
            data = resp.read()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/api/search"):
            from urllib.parse import parse_qs, urlparse
            q = (parse_qs(urlparse(self.path).query).get("q") or [""])[0].strip()
            if not q:
                return self._send_json(400, {"error": "缺少 q 参数"})
            return self._send_json(200, {"query": q, "results": web_search(q)})
        if self.path.startswith("/api/material"):
            from urllib.parse import parse_qs, urlparse
            q = (parse_qs(urlparse(self.path).query).get("q") or [""])[0].strip()
            if not q:
                return self._send_json(400, {"error": "缺少 q 参数"})
            items = local_material(q) or open_material(q)
            return self._send_json(200, {"query": q, "sources": items})
        if self.path.startswith("/api/exam"):
            from urllib.parse import parse_qs, urlparse
            q = (parse_qs(urlparse(self.path).query).get("q") or [""])[0].strip()
            if not q:
                return self._send_json(400, {"error": "缺少 q 参数"})
            return self._send_json(200, {"query": q, "results": exam_search(q)})
        if self.path.startswith("/api/bank"):
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            pid = (qs.get("id") or [""])[0].strip()
            if pid:
                d = bank_paper(pid)
                if not d:
                    return self._send_json(404, {"error": "没有这套真题：%s" % pid})
                return self._send_json(200, d)
            q = (qs.get("q") or [""])[0].strip()
            return self._send_json(200, bank_index(q))
        # 模型列表：本地 + 第二上游合并；设了 MODEL_ALLOW 就只暴露白名单里的
        if self.path.split("?")[0] == "/v1/models":
            ids = []
            bases = [(UPSTREAM, KEY)] + ([(UPSTREAM2, KEY2)] if UPSTREAM2 else [])
            for base, k in bases:
                try:
                    h = {"Authorization": "Bearer " + k} if k else {}
                    with urllib.request.urlopen(urllib.request.Request(base + "/models", headers=h), timeout=20) as r:
                        for m in json.loads(r.read().decode("utf-8")).get("data", []):
                            mid = m.get("id") or m.get("name")
                            if mid and mid not in ids:
                                ids.append(mid)
                except Exception:
                    continue
            if MODEL_ALLOW:
                ids = [i for i in ids if i in MODEL_ALLOW]
            if ids:
                return self._send_json(200, {"object": "list", "data": [{"id": i, "object": "model"} for i in ids]})
        self._proxy("GET")

    def do_POST(self):
        if self.path.split("?")[0] == "/api/ingest":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8"))
            except Exception:
                return self._send_json(400, {"error": "body 需要 JSON"})
            subject = (body.get("subject") or "").strip()
            text = (body.get("text") or "").strip()
            url = (body.get("url") or "").strip()
            title = (body.get("title") or subject or "未命名资料").strip()
            if not subject:
                return self._send_json(400, {"error": "缺少 subject（科目名）"})
            if not text and url:
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=30) as r:
                        text = strip_html(r.read().decode("utf-8", "ignore"))
                except Exception as e:
                    return self._send_json(502, {"error": "抓取失败：" + str(e)[:80]})
            if len(text) < 200:
                return self._send_json(400, {"error": "资料太短（<200 字），请提供更完整的文本"})
            fn = save_material(subject, title, url, text[:20000])
            return self._send_json(200, {"ok": True, "file": os.path.basename(fn), "chars": len(text)})
        self._proxy("POST")


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("学舟后端已启动: http://127.0.0.1:%d/v1" % PORT, file=sys.stderr)
    print("上游: %s | 模型: %s | 单次<=%d tok | 每天<=%d tok/%d 次 | 来源: %s" % (UPSTREAM, "/".join(MODEL_ALLOW) or "不限", PER_REQ_TOKEN_LIMIT, DAILY_TOKEN_LIMIT, DAILY_LIMIT, ",".join(ORIGINS)), file=sys.stderr)
    srv.serve_forever()
