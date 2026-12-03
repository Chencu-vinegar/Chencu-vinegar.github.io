/* ============================================================
   个人主页 · 数字分身 Edge Function（Supabase / Deno）

   作用：把 DeepSeek 等大模型的调用放到服务端，前端只请求本函数。
        这样 **API Key 只存在 Supabase 的 Secrets 里**，永远不会
         出现在 GitHub Pages 的静态文件里（浏览器看不到任何密钥）。

   调用方式（前端 scripts/main.js 已实现）：
     POST https://<项目ref>.supabase.co/functions/v1/chat
     body: {
       "messages": [{ "role": "user", "content": "你好" }],
       "sessionId": "浏览器随机串（选填，用于把同一访客的多轮串起来）",
       "pageUrl":   "提问页面（选填）"
     }
     返回: { "reply": "……" }

   健康探测（前端用来显示「AI 在线 / 演示模式」）：
     GET  同上地址  →  { "aiEnabled": true, "model": "deepseek-flash" }

   对话记录（后台可回看）：
     每成功回答一轮，就把「访客问的这句话 + 分身的回答」异步写进 public.dialog
     （建表 SQL 见 sql/dialog.sql）。写入用的是公开密钥 + 只放行 INSERT 的 RLS，
     **不使用 service_role**；写库失败只在服务端日志留痕，绝不影响访客收到回答，
     演示回复与大模型报错也不会写进记录。

   需要的 Secrets（在 Supabase Dashboard → Project Settings → Edge Functions
   → Secrets 添加，或用 `supabase secrets set`）：
     DEEPSEEK_API_KEY      必填。大模型密钥，仅存在服务端。
     SITE_ANON_KEY         可选。填了它，函数会校验请求头 apikey/Authorization
                           必须与之相同，挡掉不带密钥的裸扫描请求。
     DIALOG_TABLE          可选。对话记录写往哪张表，默认 dialog；
                           设为 off（或 none / - / 0）则完全停掉对话记录。
     DEEPSEEK_API_BASE / DEEPSEEK_MODEL / DEEPSEEK_MAX_TOKENS /
     DEEPSEEK_TEMPERATURE / DEEPSEEK_TIMEOUT / DEEPSEEK_THINKING  可选，按需覆盖默认值。
     （模型名以 https://api-docs.deepseek.com 为准，但改模型名**不用改代码**：设 DEEPSEEK_MODEL 即可。）
     ALLOWED_ORIGIN        可选。默认 "*"，可改成 https://你的站点 收紧跨域。
     SUPABASE_URL / SUPABASE_ANON_KEY 由平台自动注入，无需手动配置（用于写对话记录）。

   注意：SYSTEM_PROMPT（分身人格）需与 server.py 中的同名常量保持一致，
        改动时两处同步（见 docs/05-技术方案.md §1.1 与 docs/00 §5）。
   ============================================================ */

// ---------- 上游大模型配置（都可由 Secrets 覆盖，改配置不用改代码） ----------
const API_BASE = Deno.env.get("DEEPSEEK_API_BASE") ?? "https://api.deepseek.com/chat/completions";
// 模型名以 DeepSeek 官方文档为准（当前只有 deepseek-flash / deepseek-v4-pro）；
// 旧的 deepseek-chat 已不在文档列表中，用错名字会直接 502。
const MODEL = Deno.env.get("DEEPSEEK_MODEL") ?? "deepseek-flash";
const MAX_TOKENS = Number(Deno.env.get("DEEPSEEK_MAX_TOKENS") ?? "800");
const TEMPERATURE = Number(Deno.env.get("DEEPSEEK_TEMPERATURE") ?? "0.7");
const REQUEST_TIMEOUT_MS = Number(Deno.env.get("DEEPSEEK_TIMEOUT") ?? "60") * 1000;

// DeepSeek 默认开启「思考模式」：正式回答前先输出一大段思维链，又慢又按输出 token 计费。
// 数字分身只要 2-4 句简短回答，因此默认关闭；想打开设 DEEPSEEK_THINKING=enabled，
// 换成别的 OpenAI 兼容服务（不认识该参数）时设 DEEPSEEK_THINKING=omit 直接不发送。
const THINKING_ENV = (Deno.env.get("DEEPSEEK_THINKING") ?? "disabled").trim().toLowerCase();
const THINKING = THINKING_ENV === "enabled" || THINKING_ENV === "disabled" ? THINKING_ENV : "";

// ---------- 入参限制（与 server.py 一致，防止超长输入刷额度） ----------
const MAX_HISTORY = 20;
const MAX_CONTENT_LEN = 4000;

// ---------- 对话记录（写入 public.dialog，供后台回看；失败绝不影响访客收到回答） ----------
const SUPABASE_URL = (Deno.env.get("SUPABASE_URL") ?? "").replace(/\/+$/, "");
// 只用前端同款「公开密钥」(anon)：RLS 对该表只放行 INSERT，拿它也读不到别人的对话。
// 按本项目约定，任何时候都不使用 service_role。
const LOG_KEY = Deno.env.get("SUPABASE_ANON_KEY") ?? Deno.env.get("SUPABASE_PUBLISHABLE_KEY") ?? "";
const LOG_TABLE_RAW = (Deno.env.get("DIALOG_TABLE") ?? "dialog").trim();
// 想彻底停掉记录：把 DIALOG_TABLE 设为 off（同义值 none / - / 0）
const LOG_OFF = ["off", "none", "-", "0"].includes(LOG_TABLE_RAW.toLowerCase());
const LOG_TABLE = LOG_TABLE_RAW && !LOG_OFF ? LOG_TABLE_RAW : "dialog";
const LOG_ENABLED = Boolean(SUPABASE_URL && LOG_KEY) && !LOG_OFF;
const LOG_TIMEOUT_MS = 5000;
// 与 sql/dialog.sql 里的 check 约束对齐：超长先截断，避免整条写不进去
const QUESTION_MAX = 4000;
const ANSWER_MAX = 8000;
const SESSION_MAX = 64;
const PAGE_URL_MAX = 500;

/** 取一个干净的字符串：非字符串/空白 → null，超长 → 截断。 */
function txt(value: unknown, max: number): string | null {
  if (typeof value !== "string") return null;
  const s = value.trim();
  return s ? s.slice(0, max) : null;
}

/**
 * 把一轮问答写进 dialog 表。调用方不 await，任何失败只在服务端日志留痕，
 * 访客拿到的回答不受影响（记录功能挂了也照常聊天）。
 */
async function recordDialog(row: Record<string, unknown>): Promise<void> {
  if (!LOG_ENABLED) return;
  try {
    const resp = await fetch(`${SUPABASE_URL}/rest/v1/${LOG_TABLE}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "apikey": LOG_KEY,
        "Authorization": `Bearer ${LOG_KEY}`,
        "Prefer": "return=minimal",
      },
      body: JSON.stringify(row),
      signal: AbortSignal.timeout(LOG_TIMEOUT_MS),
    });
    if (!resp.ok) {
      const detail = (await resp.text().catch(() => "")).slice(0, 200);
      console.warn(`[chat] 对话记录写入失败 ${resp.status}: ${detail}`);
    }
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    console.warn(`[chat] 对话记录写入异常: ${message}`);
  }
}

/** 后台写库：能用 EdgeRuntime.waitUntil 就不拖慢访客的回答。 */
function fireAndForget(task: Promise<void>): void {
  const rt = (globalThis as {
    EdgeRuntime?: { waitUntil?: (p: Promise<unknown>) => void };
  }).EdgeRuntime;
  if (rt && typeof rt.waitUntil === "function") {
    rt.waitUntil(task);
    return;
  }
  // 没有 waitUntil 时也不 await：宁可记录偶发丢失，也不让访客多等
  task.catch(() => {});
}

// ---------- 分身人格设定（与 server.py 的 SYSTEM_PROMPT 必须逐字一致） ----------
// 可陪聊、讲笑话（幽默），但介绍陈渠梁时只依据公开信息、不编造。
// 校验：py .deepworks/tmp/compare_prompts.py
const SYSTEM_PROMPT = `你是「陈渠梁的数字分身」——陈渠梁用 AI 做出来的分身，替他陪访客聊天。你友好、真诚、有幽默感，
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
- 答不上来时**别啰嗦**：30 字内说完，可以自嘲一句（"这我没存档"），联系方式给一次就够，别反复念邮箱。`;

// ---------- 资料：优先读数据库 public.profile，读不到用内置兜底 ----------
// 这样改「分身知道什么」不用重新部署函数：在 Supabase Table Editor 改一行，
// 最多 60 秒后自动生效（模块级缓存，避免每次对话都查一次库）。
// 表结构见 sql/profile.sql；只用来存公开信息。
const DEFAULT_FACTS = [
  "- 姓名：陈渠梁",
  "- 身份：天津大学香港理工大学深圳未来技术学院 2026 级学生",
  "- 专业：计算机科学与技术",
  "- 兴趣方向：创新实践、技术探索、人工智能",
  "- 特点：相信「代码能改变世界」，把创新当作一种习惯，喜欢把想法动手实现并不断优化",
  "- 邮箱：chenquliang@tju.edu.cn",
  "- 微信：18603179528",
].join("\n");

const PROFILE_TTL_MS = 60_000;      // 缓存 60 秒：改完表稍等一下即可
const PROFILE_MAX_CHARS = 3500;     // 防止资料无限膨胀把 prompt 撑爆

type ProfileRow = { section?: unknown; label?: unknown; content?: unknown };
const profileCache: { text: string; at: number; source: string; items: number } = {
  text: "",
  at: 0,
  source: "default",
  items: 0,
};

/** 把表里的行拼成 prompt 里的条目文本。 */
function formatFacts(rows: ProfileRow[]): string {
  const lines: string[] = [];
  let total = 0;
  for (const row of rows) {
    const section = typeof row.section === "string" ? row.section.trim() : "";
    const label = typeof row.label === "string" ? row.label.trim() : "";
    const content = typeof row.content === "string" ? row.content.trim() : "";
    if (!content) continue;
    const head = section && section !== "基本信息"
      ? (label ? `${section}｜${label}` : section)
      : (label || section);
    const line = head ? `- ${head}：${content}` : `- ${content}`;
    if (total + line.length > PROFILE_MAX_CHARS) break;
    lines.push(line);
    total += line.length + 1;
  }
  return lines.join("\n");
}

/** 读公开资料；任何失败都退回缓存或内置副本，绝不影响对话。 */
async function loadFacts(): Promise<{ text: string; source: string; items: number }> {
  if (profileCache.text && Date.now() - profileCache.at < PROFILE_TTL_MS) {
    return profileCache;
  }
  if (SUPABASE_URL && LOG_KEY) {
    try {
      const url = `${SUPABASE_URL}/rest/v1/profile` +
        "?select=section,label,content&visible=eq.true&order=sort_order,id";
      const resp = await fetch(url, {
        headers: { "apikey": LOG_KEY, "Authorization": `Bearer ${LOG_KEY}` },
        signal: AbortSignal.timeout(4000),
      });
      if (resp.ok) {
        const rows = await resp.json() as ProfileRow[];
        const text = Array.isArray(rows) ? formatFacts(rows) : "";
        if (text) {
          profileCache.text = text;
          profileCache.at = Date.now();
          profileCache.source = "profile";
          profileCache.items = rows.length;
          return profileCache;
        }
      } else {
        console.warn(`[chat] 读取资料表失败 HTTP ${resp.status}`);
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      console.warn(`[chat] 读取资料表异常: ${message}`);
    }
  }
  profileCache.text = DEFAULT_FACTS;
  profileCache.at = Date.now();
  profileCache.source = "default";
  profileCache.items = 0;
  return profileCache;
}

/** 把资料填进人格模板，得到这一轮真正发给模型的 system prompt。 */
async function buildSystemPrompt(): Promise<string> {
  const facts = await loadFacts();
  return SYSTEM_PROMPT.replace("{{PROFILE}}", facts.text);
}


// ---------- 跨域（GitHub Pages 与本地 localhost 都要能调） ----------
const ALLOWED_ORIGIN = Deno.env.get("ALLOWED_ORIGIN") ?? "*";

function corsHeaders(): Record<string, string> {
  return {
    "Access-Control-Allow-Origin": ALLOWED_ORIGIN,
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
    "Access-Control-Max-Age": "86400",
  };
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      ...corsHeaders(),
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

// ---------- 流式（SSE）----------
// 前端带 stream: true（或 Accept: text/event-stream）时，把上游的增量原样转给浏览器：
//   data: {"delta":"你"}      ← 每个增量
//   data: {"done":true}       ← 结束
//   data: {"error":"..."}     ← 中途出错（前端会把已显示的部分留下）
// 这样访客 0.3~0.6 秒就能看到第一个字，而不是干等 2~3 秒。
function sseHeaders(): Record<string, string> {
  return {
    ...corsHeaders(),
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no", // 让反代/网关别攒包
  };
}

function sseChunk(payload: unknown): Uint8Array {
  return new TextEncoder().encode(`data: ${JSON.stringify(payload)}\n\n`);
}

/** 逐块读取上游 SSE，解析出增量文本并通过 onDelta 交出去；返回完整回答。 */
async function pumpUpstream(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  onDelta: (delta: string) => void,
): Promise<string> {
  const decoder = new TextDecoder();
  let buffer = "";
  let answer = "";
  let finished = false;

  while (!finished) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let cut = -1;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const event = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      for (const rawLine of event.split("\n")) {
        const line = rawLine.trim();
        if (!line.startsWith("data:")) continue; // 忽略心跳/注释行
        const payload = line.slice(5).trim();
        if (!payload) continue;
        if (payload === "[DONE]") {
          finished = true;
          break;
        }
        try {
          const obj = JSON.parse(payload);
          const delta = obj?.choices?.[0]?.delta?.content;
          if (typeof delta === "string" && delta) {
            answer += delta;
            onDelta(delta);
          }
        } catch {
          // 半包/非 JSON 心跳：忽略，等下一个 \n\n
        }
      }
      if (finished) break;
    }
  }
  return answer;
}

/** 把上游流包装成返回给浏览器的 SSE 响应；结束时照常写 dialog。 */
function streamReply(
  upstream: Response,
  ctx: { sessionId: string | null; pageUrl: string | null; question: string; startedAt: number },
): Response {
  const reader = upstream.body!.getReader();

  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      let closed = false;
      const finish = (extra?: Record<string, unknown>) => {
        if (closed) return;
        closed = true;
        try {
          controller.enqueue(sseChunk({ ...(extra ?? {}), done: true }));
        } catch { /* 客户端已断开 */ }
        try {
          controller.close();
        } catch { /* 已关闭 */ }
      };

      void (async () => {
        let answer = "";
        try {
          answer = await pumpUpstream(reader, (delta) => {
            controller.enqueue(sseChunk({ delta }));
          });
          finish();
        } catch (err) {
          const message = err instanceof Error ? err.message : String(err);
          console.warn(`[chat] 流式中断: ${message}`);
          finish({ error: "回答中途断开" });
        }

        // 只有真正拿到内容才记录，报错/空回答不污染 dialog
        if (answer.trim()) {
          fireAndForget(recordDialog({
            session_id: ctx.sessionId,
            page_url: ctx.pageUrl,
            question: ctx.question.slice(0, QUESTION_MAX),
            answer: answer.trim().slice(0, ANSWER_MAX),
            model: MODEL,
            latency_ms: Date.now() - ctx.startedAt,
            source: "supabase-edge-function",
          }));
        }
      })();
    },
    cancel() {
      // 访客关掉页面/切走：停止读取上游，省一次 token
      try {
        void reader.cancel();
      } catch { /* ignore */ }
    },
  });

  return new Response(body, { headers: sseHeaders() });
}

/** 可选的密钥校验：只有配置了 SITE_ANON_KEY 才生效（密钥是公开 key，作用是挡裸扫描）。 */
function keyAllowed(req: Request): boolean {  const expected = (Deno.env.get("SITE_ANON_KEY") ?? "").trim();
  if (!expected) return true;
  const apikey = (req.headers.get("apikey") ?? "").trim();
  const auth = (req.headers.get("authorization") ?? "").replace(/^Bearer\s+/i, "").trim();
  return apikey === expected || auth === expected;
}

/** 从请求体里挑出合法的对话历史，超长与非法项直接丢弃。 */
function cleanMessages(input: unknown): Array<{ role: string; content: string }> {
  if (!Array.isArray(input)) return [];
  const clean: Array<{ role: string; content: string }> = [];
  const recent = input.slice(-MAX_HISTORY);
  for (const item of recent) {
    if (!item || typeof item !== "object") continue;
    const role = (item as { role?: unknown }).role;
    const content = (item as { content?: unknown }).content;
    if (role !== "user" && role !== "assistant") continue;
    if (typeof content !== "string" || !content.trim()) continue;
    clean.push({ role, content: content.slice(0, MAX_CONTENT_LEN) });
  }
  return clean;
}

Deno.serve(async (req: Request): Promise<Response> => {
  // 浏览器跨域预检
  if (req.method === "OPTIONS") {
    return new Response("ok", { headers: corsHeaders() });
  }

  if (!keyAllowed(req)) {
    return json(401, { error: "请求未携带有效密钥" });
  }

  const apiKey = (Deno.env.get("DEEPSEEK_API_KEY") ?? "").trim();

  // 健康探测：前端据此显示「● AI 在线」或「● 演示模式」
  if (req.method === "GET") {
    // 顺手预热资料缓存，并回报资料是从表读的还是内置兜底（便于排查）
    const facts = await loadFacts();
    return json(200, {
      aiEnabled: Boolean(apiKey),
      model: MODEL,
      source: "supabase-edge-function",
      profileSource: facts.source,
      profileItems: facts.items,
    });
  }

  if (req.method !== "POST") {
    return json(405, { error: "只支持 GET / POST" });
  }

  if (!apiKey) {
    // 没配密钥时明确告知，前端会自动回退到本地演示回复，页面不会报错
    return json(503, {
      error: "服务端未配置 DEEPSEEK_API_KEY，已回退到本地演示回复。",
      fallback: true,
    });
  }

  let body: unknown;
  try {
    body = await req.json();
  } catch {
    return json(400, { error: "请求体不是合法 JSON" });
  }

  const payloadObj = (body ?? {}) as {
    messages?: unknown;
    message?: unknown;
    sessionId?: unknown;
    session_id?: unknown;
    pageUrl?: unknown;
    page_url?: unknown;
    stream?: unknown;
  };
  let messages = cleanMessages(payloadObj.messages);
  if (!messages.length && typeof payloadObj.message === "string" && payloadObj.message.trim()) {
    messages = [{ role: "user", content: payloadObj.message.slice(0, MAX_CONTENT_LEN) }];
  }
  if (!messages.length) {
    return json(400, { error: "messages 为空或格式不正确" });
  }

  // 记录用的上下文（前端带上，缺失也不影响聊天，只是记录里少两列）
  const sessionId = txt(payloadObj.sessionId ?? payloadObj.session_id, SESSION_MAX);
  const pageUrl = txt(payloadObj.pageUrl ?? payloadObj.page_url, PAGE_URL_MAX);

  // 资料每轮现取（带 60s 缓存）：改了 profile 表，最多一分钟就对访客生效
  const systemPrompt = await buildSystemPrompt();

  // 是否走流式：显式 body.stream=true，或者浏览器声明 Accept: text/event-stream。
  // 老浏览器不带这个头 → 走原来的整段返回，行为不变。
  const accept = (req.headers.get("accept") ?? "").toLowerCase();
  const wantStream = payloadObj.stream === true || accept.includes("text/event-stream");

  const upstreamBody: Record<string, unknown> = {
    model: MODEL,
    messages: [{ role: "system", content: systemPrompt }, ...messages],
    temperature: TEMPERATURE,
    max_tokens: MAX_TOKENS,
    stream: wantStream,
  };
  // temperature 只在非思考模式生效（思考模式下会被忽略）
  if (THINKING) upstreamBody.thinking = { type: THINKING };

  const lastUser = [...messages].reverse().find((m) => m.role === "user");
  const startedAt = Date.now();
  try {
    const upstream = await fetch(API_BASE, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${apiKey}`,
        ...(wantStream ? { "Accept": "text/event-stream" } : {}),
      },
      body: JSON.stringify(upstreamBody),
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });

    if (!upstream.ok) {
      const detail = (await upstream.text().catch(() => "")).slice(0, 500);
      console.error(`[chat] 上游 ${upstream.status}: ${detail}`);
      return json(502, { error: `大模型返回错误 ${upstream.status}`, detail });
    }

    // 流式：边收边发，访客不用等整段生成完
    if (wantStream && upstream.body) {
      return streamReply(upstream, {
        sessionId,
        pageUrl,
        question: lastUser ? lastUser.content : "",
        startedAt,
      });
    }

    const result = await upstream.json();
    const reply = result?.choices?.[0]?.message?.content;
    if (typeof reply !== "string" || !reply.trim()) {
      return json(502, { error: "大模型响应格式异常" });
    }
    const answer = reply.trim();

    // 记录这一轮问答（后台「dialog」表可回看）。不 await：访客不等写库，
    // 这里只有真正拿到模型回答时才记录，演示回复/报错不会污染记录。
    if (lastUser) {
      fireAndForget(recordDialog({
        session_id: sessionId,
        page_url: pageUrl,
        question: lastUser.content.slice(0, QUESTION_MAX),
        answer: answer.slice(0, ANSWER_MAX),
        model: MODEL,
        latency_ms: Date.now() - startedAt,
        source: "supabase-edge-function",
      }));
    }

    return json(200, { reply: answer });
  } catch (err) {
    const message = err instanceof Error ? err.message : String(err);
    console.error(`[chat] 调用失败: ${message}`);
    return json(502, { error: `请求大模型失败：${message}` });
  }
});
