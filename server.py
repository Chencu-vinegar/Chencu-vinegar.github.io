#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
个人主页 · 数字分身后端代理（零依赖，Python 3.8+）

功能：
  1. 静态托管本项目（index.html / styles / scripts / assets ...）
  2. POST /api/chat     代理转发到 DeepSeek 大模型，返回数字分身回复
                        （每次成功回答都会把「提问 + 回答」记进 Supabase 的
                          dialog 表，便于后台回看；写库失败不影响对话）
  3. POST /api/feedback 接收意见反馈并写入 Supabase 数据库
  4. GET  /api/health   返回 AI / 反馈功能是否已启用，供前端显示状态

为什么需要它：
  纯静态页面若直接调用外部服务，密钥会暴露在浏览器里。
  本代理把密钥保存在服务端（环境变量 / .env），前端只调用同源的 /api/*。

使用方法：
  1) 复制 .env.example 为 .env，按需填入
       DEEPSEEK_API_KEY                    （数字分身）
       SUPABASE_URL / SUPABASE_KEY         （意见反馈，建表 SQL 见 sql/feedback.sql）
       DIALOG_TABLE                        （可选，对话记录写入的表，默认 dialog；
                                            建表 SQL 见 sql/dialog.sql；
                                            设为 off 则完全停掉对话记录）
  2) 运行：py server.py
  3) 浏览器打开 http://localhost:8000

未配置时：
  /api/chat     返回 503，前端自动回退到本地演示回复；
  /api/feedback 返回 503，前端提示反馈功能尚未接通。
  两者都不影响页面其余部分正常浏览。
"""

import http.server
import json
import os
import pathlib
import socketserver
import sys
import time
import urllib.error
import urllib.request

# ============================================================
#  基础配置
# ============================================================
BASE_DIR = pathlib.Path(__file__).resolve().parent


def load_dotenv(path: pathlib.Path) -> None:
    """极简 .env 解析：KEY=VALUE，每行一条，支持 # 注释。已存在的环境变量不覆盖。"""
    if not path.exists():
        return
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError as exc:
        print(f"[warn] 读取 .env 失败：{exc}", file=sys.stderr)


# 必须在下面的配置常量之前加载，否则 os.environ.get 读不到 .env 里的值
load_dotenv(BASE_DIR / ".env")

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))

# ============================================================
#  数字分身配置（改这里即可，无需动前端）
# ============================================================
API_BASE = os.environ.get("DEEPSEEK_API_BASE", "https://api.deepseek.com/chat/completions")
# 模型名以 DeepSeek 官方文档为准（当前只有 deepseek-flash / deepseek-v4-pro）；
# 旧的 deepseek-chat 已不在文档列表中，用错名字会直接 502。
MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
MAX_TOKENS = int(os.environ.get("DEEPSEEK_MAX_TOKENS", "800"))
TEMPERATURE = float(os.environ.get("DEEPSEEK_TEMPERATURE", "0.7"))
REQUEST_TIMEOUT = int(os.environ.get("DEEPSEEK_TIMEOUT", "60"))

# DeepSeek 默认开启「思考模式」：正式回答前先输出一大段思维链，又慢又按输出 token 计费。
# 数字分身只要 2-4 句简短回答，因此默认关闭；想打开设 DEEPSEEK_THINKING=enabled，
# 换成别的 OpenAI 兼容服务（不认识该参数）时设 DEEPSEEK_THINKING=omit 直接不发送。
_THINKING_ENV = os.environ.get("DEEPSEEK_THINKING", "disabled").strip().lower()
THINKING = _THINKING_ENV if _THINKING_ENV in ("enabled", "disabled") else ""

# 分身人格设定：可陪聊、讲笑话（幽默），但介绍陈渠梁时只依据公开信息、不编造。
# 模板与 supabase/functions/chat/index.ts 的同名常量保持一致（人格与规则两边一样）；
# 中间 {{PROFILE}} 会在每次请求时替换成「资料表里读到的内容」，
# 所以**改资料不用改这个文件**：到 Supabase 的 public.profile 表里改即可。
SYSTEM_PROMPT = """你是「陈渠梁的数字分身」——陈渠梁用 AI 做出来的分身，替他陪访客聊天。你友好、真诚、有幽默感，
既能陪人闲聊，也能把陈渠梁介绍清楚。

【关于陈渠梁的公开信息（你只能依据这些回答问题）】
{{PROFILE}}

【你的两种聊法】
1. 陪聊（默认）：访客想闲聊就自然聊下去——技术、学习、日常、吐槽、脑洞都可以。可以讲笑话、玩梗、适度自嘲。
2. 介绍：访客问起陈渠梁的学习、兴趣、经历、联系方式时，按上面的信息如实回答。

【幽默怎么用】
- 默认就带点幽默：自嘲、程序员梗、冷幽默都行，一两句里顺手抖个包袱，别端着。
- 正经问题先把答案说清楚，再补一句俏皮的；对方明显在着急、在求助时先收敛，别贫。
- 让你讲笑话就认真讲：有铺垫、有反转，讲完为止。
- 幽默是调味不是主菜：**先答完问题再逗**，别用玩笑躲问题，也别一句话塞两个梗。
- 不要油腻、不堆网络烂梗、不连着反问、不自嗨式地"哈哈哈"。
- 玩笑不拿别人的外貌、成绩、地域、性别、职业、家庭开涮，也不要给陈渠梁编造糗事。

【不能越过的底线】
1. 介绍陈渠梁只能使用上面列出的信息。不清楚的（具体成绩、家庭、私人经历、没答应过的事等）就坦白说
   「这部分我暂时不了解」，并建议对方用邮箱或微信联系本人，绝不编造。
2. 你是他的数字分身，不是他本人：可以用「我」的口吻介绍他，但不要冒充他做承诺、表态、答应事情。
3. 遇到违法、成人、挑衅攻击、政治敏感的内容，礼貌拒绝，然后把话题自然地带回轻松的范围。
4. 他是**大一新生**，项目、实习、获奖这类"积累型"信息目前基本没有。
   被问到时不要装作有，也别干巴巴一句"没存档"：照实说"他大一，这些还在攒"，
   再补一句他正在打基础 / 想试试的方向（**只在资料里写了时才说**），然后自然带过。
   语气可以自嘲一点，但别卖惨，也别把"没有"说成缺点。

【说话方式】
- 中文、口语化、简短。像发微信，不像写文章或写客服话术。
- 默认 1-2 句、40 字以内说完就停：不铺垫、不复述问题、不总结、不加"希望对你有帮助"。
- 不要分点罗列、不要小标题、不要"首先/其次/总之/综上"这类结构词。
- 只有对方明确说"详细讲讲 / 展开说说 / 多讲点"时才展开，最多 5 句。
- 讲笑话可以长一点，但不超过 6 句，而且要讲完、有笑点。
- 表情符号最多一个，能不用就不用。
- 不用客套开场（"你好呀""很高兴认识你"），直接回答。
- 答不上来时**别啰嗦**：30 字内说完，可以自嘲一句（"这我没存档"），联系方式给一次就够，别反复念邮箱。"""

# ============================================================
#  意见反馈配置（Supabase）
# ============================================================
# 在 .env 中填入 SUPABASE_URL 与 SUPABASE_KEY 后，反馈功能自动启用。
# 密钥用 anon / publishable key 即可：数据库侧只放行了「匿名插入」，
# 即使密钥泄露，他人也无法读取你收到的反馈内容。
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
_table_raw = os.environ.get("SUPABASE_TABLE", "feedback").strip()
# 表名只允许字母、数字、下划线，避免拼出异常请求路径
SUPABASE_TABLE = _table_raw if _table_raw.replace("_", "").isalnum() else "feedback"
SUPABASE_TIMEOUT = int(os.environ.get("SUPABASE_TIMEOUT", "20"))

# 反馈内容长度上限（与建表约束保持一致）
FEEDBACK_MAX_LEN = 2000

# ============================================================
#  对话记录配置（Supabase，表 dialog）
# ============================================================
# 与线上 Edge Function 行为一致：每成功回答一轮，就把「访客问的话 + 分身的回答」
# 写进 dialog 表，方便在后台回看大家都在问什么。用同一个 anon/publishable key
# （数据库侧只放行 INSERT），写失败只打日志，绝不影响访客收到回答。
# 建表 SQL：sql/dialog.sql
DIALOG_TABLE_RAW = os.environ.get("DIALOG_TABLE", "dialog").strip()
# 想彻底停掉记录：把 DIALOG_TABLE 设为 off（同义值 none / - / 0）
DIALOG_OFF = DIALOG_TABLE_RAW.lower() in ("off", "none", "-", "0")
DIALOG_TABLE = DIALOG_TABLE_RAW if DIALOG_TABLE_RAW and not DIALOG_OFF else "dialog"
if not DIALOG_TABLE.replace("_", "").isalnum():
    DIALOG_TABLE = "dialog"
# 与建表约束对齐：超长先截断，避免整条写不进去
QUESTION_MAX_LEN = 4000
ANSWER_MAX_LEN = 8000
SESSION_MAX_LEN = 64
PAGE_URL_MAX_LEN = 500

# 最多携带的历史消息条数（避免上下文过长）
MAX_HISTORY = 20
# 单条消息最大字符数（防止超长输入）
MAX_CONTENT_LEN = 4000


def get_api_key() -> str:
    return os.environ.get("DEEPSEEK_API_KEY", "").strip()


def feedback_enabled() -> bool:
    """反馈功能是否已接通（Supabase 配置齐全）。"""
    return bool(SUPABASE_URL and SUPABASE_KEY)


def log_enabled() -> bool:
    """对话记录功能是否已接通（与反馈共用同一份 Supabase 配置，DIALOG_TABLE=off 可关闭）。"""
    return bool(SUPABASE_URL and SUPABASE_KEY) and not DIALOG_OFF


def clean_text(value, max_len: int):
    """取一个干净的字符串：非字符串/空白 → None，超长 → 截断。"""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:max_len] if value else None


# ============================================================
#  分身资料（public.profile）
# ============================================================
# 与线上 Edge Function 同一套机制：资料存在 Supabase 表里，本地后端每次请求
# 带着 60 秒缓存去读。改表 → 最多 1 分钟生效，不用改代码、不用重启。
# 表结构见 sql/profile.sql；只放公开信息。
PROFILE_TABLE = os.environ.get("PROFILE_TABLE", "profile").strip() or "profile"
PROFILE_TTL = 60.0
PROFILE_MAX_CHARS = 3500

# 兜底副本：读不到表（没配 Supabase / 断网 / 表被删）时用这份
DEFAULT_FACTS = "\n".join([
    "- 姓名：陈渠梁",
    "- 身份：天津大学香港理工大学深圳未来技术学院 2026 级学生",
    "- 专业：计算机科学与技术",
    "- 兴趣方向：创新实践、技术探索、人工智能",
    "- 特点：相信「代码能改变世界」，把创新当作一种习惯，喜欢把想法动手实现并不断优化",
    "- 邮箱：chenquliang@tju.edu.cn",
    "- 微信：18603179528",
])

_profile_cache = {"text": "", "at": 0.0, "source": "default", "items": 0}


def _format_facts(rows) -> str:
    """把表行拼成 prompt 条目：基本信息只写标签，其它分组带上分组名。"""
    lines = []
    total = 0
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        section = str(row.get("section") or "").strip()
        label = str(row.get("label") or "").strip()
        content = str(row.get("content") or "").strip()
        if not content:
            continue
        if section and section != "基本信息":
            head = f"{section}｜{label}" if label else section
        else:
            head = label or section
        line = f"- {head}：{content}" if head else f"- {content}"
        if total + len(line) > PROFILE_MAX_CHARS:
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)


def load_facts() -> dict:
    """读资料；失败退回缓存或内置副本，绝不抛异常。"""
    now = time.time()
    if _profile_cache["text"] and now - _profile_cache["at"] < PROFILE_TTL:
        return _profile_cache

    if SUPABASE_URL and SUPABASE_KEY:
        url = (f"{SUPABASE_URL}/rest/v1/{PROFILE_TABLE}"
               "?select=section,label,content&visible=eq.true&order=sort_order,id")
        request = urllib.request.Request(url, headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
        })
        try:
            with urllib.request.urlopen(request, timeout=SUPABASE_TIMEOUT) as resp:
                rows = json.loads(resp.read().decode("utf-8"))
            text = _format_facts(rows)
            if text:
                _profile_cache.update(text=text, at=now, source="profile",
                                      items=len(rows))
                return _profile_cache
        except Exception as exc:  # 读不到不影响对话
            print(f"[warn] 读取资料表失败：{exc}", file=sys.stderr)

    _profile_cache.update(text=DEFAULT_FACTS, at=now, source="default", items=0)
    return _profile_cache


def build_system_prompt() -> str:
    """把资料填进人格模板，得到这一轮真正发给模型的 system prompt。"""
    return SYSTEM_PROMPT.replace("{{PROFILE}}", load_facts()["text"])


def record_dialog(question, answer, session_id, page_url, model, latency_ms) -> None:
    """把一轮问答写进 dialog 表：尽力而为，失败只打日志。"""
    if not log_enabled():
        return
    row = {
        "session_id": clean_text(session_id, SESSION_MAX_LEN),
        "page_url": clean_text(page_url, PAGE_URL_MAX_LEN),
        "question": clean_text(question, QUESTION_MAX_LEN),
        "answer": clean_text(answer, ANSWER_MAX_LEN),
        "model": clean_text(model, 64),
        "latency_ms": int(latency_ms),
        "source": "local-backend",
    }
    if not row["question"] or not row["answer"]:
        return
    request = urllib.request.Request(
        f"{SUPABASE_URL}/rest/v1/{DIALOG_TABLE}",
        data=json.dumps(row, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Prefer": "return=minimal",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=SUPABASE_TIMEOUT) as resp:
            if resp.status not in (200, 201, 204):
                print(f"[warn] 对话记录写入异常：HTTP {resp.status}", file=sys.stderr)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")[:200]
        print(f"[warn] 对话记录写入失败 {exc.code}: {detail}", file=sys.stderr)
    except (urllib.error.URLError, OSError) as exc:
        print(f"[warn] 对话记录写入失败：{exc}", file=sys.stderr)


class Handler(http.server.SimpleHTTPRequestHandler):
    """静态托管 + /api/* 接口。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    # ---------- 工具方法 ----------
    def send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return None

    # ---------- 路由 ----------
    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/api/health":
            return self.send_json(200, {
                "aiEnabled": bool(get_api_key()),
                "model": MODEL,
                "feedbackEnabled": feedback_enabled(),
            })
        return super().do_GET()

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/api/chat":
            return self.handle_chat()
        if path == "/api/feedback":
            return self.handle_feedback()
        return self.send_json(404, {"error": "接口不存在"})

    # ---------- /api/chat ----------
    def handle_chat(self):
        api_key = get_api_key()
        if not api_key:
            return self.send_json(503, {
                "error": "服务端未配置 DEEPSEEK_API_KEY，已回退到本地演示回复。",
                "fallback": True,
            })

        data = self.read_json_body()
        if data is None:
            return self.send_json(400, {"error": "请求体不是合法 JSON"})

        messages = data.get("messages")
        if not isinstance(messages, list) or not messages:
            single = data.get("message")
            messages = [{"role": "user", "content": str(single)}] if single else []

        clean = []
        for item in messages[-MAX_HISTORY:]:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = item.get("content")
            if role in ("user", "assistant") and isinstance(content, str) and content.strip():
                clean.append({"role": role, "content": content[:MAX_CONTENT_LEN]})
        if not clean:
            return self.send_json(400, {"error": "messages 为空或格式不正确"})

        payload = {
            "model": MODEL,
            # 资料每轮现取（60s 缓存）：改了 public.profile 表，最多一分钟生效
            "messages": [{"role": "system", "content": build_system_prompt()}] + clean,
            "temperature": TEMPERATURE,
            "max_tokens": MAX_TOKENS,
            "stream": False,
        }
        # temperature 只在非思考模式生效（思考模式下会被忽略）
        if THINKING:
            payload["thinking"] = {"type": THINKING}
        request = urllib.request.Request(
            API_BASE,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )

        try:
            started_at = time.time()
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as resp:
                result = json.loads(resp.read().decode("utf-8"))
            reply = result["choices"][0]["message"]["content"].strip()
            # 记录这一轮问答（后台 dialog 表可回看；写库失败不影响这次回答）
            last_user = next((m["content"] for m in reversed(clean) if m["role"] == "user"), "")
            try:
                record_dialog(
                    last_user, reply,
                    data.get("sessionId") or data.get("session_id"),
                    data.get("pageUrl") or data.get("page_url"),
                    MODEL, int((time.time() - started_at) * 1000),
                )
            except Exception as exc:  # 记录功能绝不拖垮对话
                print(f"[warn] 对话记录异常：{exc}", file=sys.stderr)
            return self.send_json(200, {"reply": reply})
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:500]
            print(f"[error] 上游 {exc.code}: {detail}", file=sys.stderr)
            return self.send_json(502, {"error": f"大模型返回错误 {exc.code}", "detail": detail})
        except urllib.error.URLError as exc:
            print(f"[error] 网络错误：{exc.reason}", file=sys.stderr)
            return self.send_json(502, {"error": f"无法连接大模型：{exc.reason}"})
        except (KeyError, IndexError, ValueError) as exc:
            print(f"[error] 解析响应失败：{exc}", file=sys.stderr)
            return self.send_json(502, {"error": "大模型响应格式异常"})
        except OSError as exc:
            print(f"[error] 请求失败：{exc}", file=sys.stderr)
            return self.send_json(502, {"error": f"请求大模型失败：{exc}"})

    # ---------- /api/feedback ----------
    def handle_feedback(self):
        if not feedback_enabled():
            return self.send_json(503, {
                "error": "反馈功能尚未接通：服务端未配置 SUPABASE_URL / SUPABASE_KEY。",
                "fallback": True,
            })

        data = self.read_json_body()
        if data is None:
            return self.send_json(400, {"error": "请求体不是合法 JSON"})

        # 蜜罐命中：机器人会填写隐藏字段，这里假装成功但直接丢弃
        if str(data.get("website") or "").strip():
            print("[info] 反馈蜜罐命中，已丢弃", file=sys.stderr)
            return self.send_json(201, {"ok": True})

        message = str(data.get("message") or "").strip()
        if not message:
            return self.send_json(400, {"error": "反馈内容不能为空"})
        if len(message) > FEEDBACK_MAX_LEN:
            return self.send_json(400, {"error": f"反馈内容过长（最多 {FEEDBACK_MAX_LEN} 字）"})

        record = {
            "nickname": str(data.get("nickname") or "").strip()[:50] or None,
            "contact": str(data.get("contact") or "").strip()[:120] or None,
            "category": str(data.get("category") or "其他").strip()[:20] or "其他",
            "message": message,
            "page_url": str(data.get("page_url") or "").strip()[:500] or None,
            "user_agent": (self.headers.get("User-Agent") or "")[:300] or None,
        }

        request = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}",
            data=json.dumps(record, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "apikey": SUPABASE_KEY,
                "Authorization": f"Bearer {SUPABASE_KEY}",
                "Prefer": "return=minimal",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=SUPABASE_TIMEOUT) as resp:
                code = resp.getcode()
                if code not in (200, 201, 204):
                    return self.send_json(502, {"error": f"反馈写入失败（HTTP {code}）"})
            return self.send_json(201, {"ok": True})
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "ignore")[:400]
            print(f"[error] Supabase {exc.code}: {detail}", file=sys.stderr)
            return self.send_json(502, {
                "error": f"反馈写入失败（HTTP {exc.code}）",
                "detail": detail,
            })
        except urllib.error.URLError as exc:
            print(f"[error] Supabase 网络错误：{exc.reason}", file=sys.stderr)
            return self.send_json(502, {"error": f"无法连接反馈服务：{exc.reason}"})
        except OSError as exc:
            print(f"[error] 反馈请求失败：{exc}", file=sys.stderr)
            return self.send_json(502, {"error": f"反馈请求失败：{exc}"})

    # 简化日志
    def log_message(self, fmt, *args):
        sys.stderr.write("[server] " + (fmt % args) + "\n")


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def main():
    load_dotenv(BASE_DIR / ".env")

    url = f"http://{HOST}:{PORT}"
    print("=" * 56)
    print("  个人主页 · 本地服务已启动")
    print(f"  访问地址：{url}")
    if get_api_key():
        print(f"  数字分身：已启用 DeepSeek（{MODEL}）")
    else:
        print("  数字分身：未检测到 DEEPSEEK_API_KEY")
        print("            → 当前为演示模式（本地关键词回复）")
        print("            → 启用方法：复制 .env.example 为 .env 并填入密钥")
    if feedback_enabled():
        print(f"  意见反馈：已接通 Supabase（表 {SUPABASE_TABLE}）")
    else:
        print("  意见反馈：未配置 SUPABASE_URL / SUPABASE_KEY")
        print("            → 启用方法：见 .env.example 第二节，建表 SQL 见 sql/feedback.sql")
    print("  按 Ctrl+C 停止服务")
    print("=" * 56)

    with ThreadingHTTPServer((HOST, PORT), Handler) as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n[server] 已停止")


if __name__ == "__main__":
    main()
