#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
调用「OpenAI 兼容」的免费 LLM API，为 config.json 中每个分类按「分类 × 日期」生成 6 宫格内容。

GitHub Models 已于 2026-07-30 退役。默认改用 OpenRouter（openrouter.ai，OpenAI 兼容、境外 Actions 调用稳定，
提供 google/gemma-4-31b-it:free 真实 :free 免费档）。真正调 API 的是 GitHub Actions 境外服务器，本地无需代理。
认证与端点通过环境变量注入（在 Actions 中以 Secret 提供，不写死在仓库里）：
  LLM_API_KEY  必填，API Key（在 openrouter.ai 获取；亦兼容其他 OpenAI 兼容端点）
  LLM_BASE_URL 选填，OpenAI 兼容的 chat/completions 基址，默认 OpenRouter
  LLM_MODEL    选填，模型名，默认 google/gemma-4-31b-it:free（OpenRouter 真实 :free 免费档）。
                注意：OpenRouter 上 google/gemini-2.5-flash 无 :free 档（按量计费），勿填带 :free 的 gemini-2.5-flash，会 404。
如需改用国内免代理平台（如硅基流动 SiliconFlow），覆盖 LLM_BASE_URL 与 LLM_MODEL 即可。

为规避免费档 RPM 限流，本脚本将分类「分批」调用：每批 1 个分类单独生成，
靠分类间间隔 + 模型池轮换 + 退避重试避开限流，最大化每日生成成功率（让 B 链路尽量不触发）。
- 结果写入 data/<catId>/<date>.json，并维护 data/<catId>/dates.json（供 App 回看历史）。
"""
import os
import sys
import json
import datetime
import urllib.request
import urllib.error
import time
import random

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
    cfg = json.load(f)

CATEGORIES = cfg.get("categories", [])
CELLS = cfg.get("cells", [])
# 轻角度品类库（含未单独开 tile 的器物，用于简报每日顺带，不生成独立数据文件）
ANGLE_POOL = {a["id"]: a for a in cfg.get("rotation", {}).get("angle_pool", [])}

# 目标日期：默认取系统当天；在「D-1 生成 / D 日发布」架构下由 Actions 显式传入明天的日期。
# 绝不能用 datetime.date.today() 顶替：Actions runner 走 UTC，UTC 18:00 触发时北京已是次日，
# today() 会整整差一天，导致内容被写成昨天的。
DATE = (os.environ.get("TARGET_DATE") or "").strip() or datetime.date.today().isoformat()

# 暂存模式：非空时输出到 /data 下的暂存目录（如 data/_pre/2026-09-09），
# 不碰正式 data/<cat>/、不碰 dates.json、不写 _rotation.json，由 publish.py 在次日搬运发布。
STAGE_DIR = (os.environ.get("STAGE_DIR") or "").strip()


def _base_dir():
    """内容根目录：暂存模式指向 data/<STAGE_DIR>，否则指向 data/。"""
    return os.path.join(ROOT, STAGE_DIR) if STAGE_DIR else os.path.join(ROOT, "data")


def _cat_file(cat_id):
    return os.path.join(_base_dir(), cat_id, DATE + ".json")


def _staged_ok(cat_id, n_meta):
    """目标日期的该文件是否已存在，且每个版块都有真实内容（非占位）。"""
    p = _cat_file(cat_id)
    if not os.path.exists(p):
        return False
    try:
        with open(p, encoding="utf-8") as f:
            j = json.load(f)
    except Exception:
        return False
    cs = j.get("cells") or []
    if len(cs) < n_meta:
        return False
    return all(str(c.get("body", "")).strip() and "暂未成功" not in str(c.get("body", ""))
               for c in cs)

PRIMARY_MODEL = os.environ.get("LLM_MODEL", "minimax/minimax-m3:free")

# OpenRouter 的免费模型会频繁上下架，硬编码列表必然过期（2026-08 实测：
# 原 8 个模型 7 个返回 404「unavailable for free」，1 个 429 限流，
# 导致整条日更链路长期静默走兜底、内容每天重复）。
# 因此改为：启动时实时拉取当前 :free 模型，按中文文案质量优选排序后逐个尝试。
OR_PREFERRED = [
    "minimax/minimax-m3:free",            # 中文表达最好，首选
    "minimax/minimax-m2.7:free",
    "z-ai/glm-5.2:free",
    "inclusionai/ling-3.0-flash-fin:free",
    "nvidia/nemotron-3-super-120b-a12b:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "dots-studio/dots-3-note-preview:free",
    "poolside/laguna-s-2.1:free",
    "poolside/laguna-xs-2.1:free",
    "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
]
OR_BLOCKED = [                             # 不适合创意文案（内容安全 / 纯代码）
    "nvidia/nemotron-3.5-content-safety:free",
    "cohere/north-mini-code:free",
]
OR_MAX_TRY = 16


def discover_free_models():
    """实时拉取 OpenRouter 当前免费模型；失败则回退静态优选列表。"""
    try:
        import urllib.request
        req = urllib.request.Request("https://openrouter.ai/api/v1/models",
                                     headers={"User-Agent": "daily-gen"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8"))
        live = [m.get("id", "") for m in data.get("data", [])]
        live = [i for i in live if i.endswith(":free") and i not in OR_BLOCKED]
        if not live:
            raise RuntimeError("无免费模型")
        ordered = [m for m in OR_PREFERRED if m in live]
        rest = [m for m in live if m not in ordered]
        allm = (ordered + rest)[:OR_MAX_TRY]
        print("[info] 实时发现免费模型 %d 个，本次尝试 %d 个" % (len(live), len(allm)), flush=True)
        return allm
    except Exception as e:
        print("[warn] 实时发现失败（%s），回退静态优选列表" % (e,), flush=True)
        return OR_PREFERRED[:OR_MAX_TRY]


MODELS = discover_free_models()
if PRIMARY_MODEL:
    if PRIMARY_MODEL in MODELS:
        MODELS.remove(PRIMARY_MODEL)
    MODELS.insert(0, PRIMARY_MODEL)
# 逐次退避基数（秒），叠加随机抖动避免多模型同时重试被集体限流
BACKOFF = [5, 12, 25, 45]
# —— 备用通道：GitHub Models（已退役，见下）——
# 注意：GitHub Models 已于 2026-07-30 退役，其 Azure Inference 端点
# (models.inference.ai.azure.com) 现已 DNS 不可达（[Errno -2]）。保留定义仅供将来
# 若 GitHub 提供新免费端点时快速恢复；当前调用一律跳过该通道，避免每次无谓 DNS 重试。
GH_TOKEN = os.environ.get("GH_MODELS_TOKEN", "") or os.environ.get("GITHUB_TOKEN", "")
GH_ENDPOINT = "https://models.inference.ai.azure.com/chat/completions"
GH_MODELS = [
    "openai/gpt-4.1-mini",
    "openai/gpt-4o-mini",
    "meta/Llama-3.3-70B-Instruct",
    "mistralai/Mistral-Nemo",
]
_BASE = os.environ.get("LLM_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
ENDPOINT = _BASE + "/chat/completions"
API_KEY = os.environ.get("LLM_API_KEY", "")

SYSTEM = (
    "你是一个中文内容生成器，服务于一个每日更新的多品类内容 App。"
    "只返回合法的、压缩过的 JSON（不要 markdown 代码块、不要任何解释文字）。"
    "写作须用简体中文；每个版块内容要点化、控制篇幅：金句类每条不超过 30 字；"
    "其余版块每条不超过 350 字；整体 JSON 总字数不超过 3800 字。"
    "【差异化硬约束】严禁套用通用模板；每个分类的内容必须基于其自身 theme 与 strategy 具体化，"
    "不同分类之间不得出现雷同的句式、数据、选题或策略。金句要贴合该品类的器物/文化意象，"
    "不可把同一组金句复制给多个分类；趋势要有该品类的真实电商体感（品类词、价位带、平台差异）。"
)

BATCH_SIZE = 1  # 每分类单独生成：避免免费模型在批量时掏空前几个分类的 body；靠分类间间隔+重试避开限流


def fill(tpl, cat):
    return (tpl.replace("{theme}", cat.get("theme", cat.get("label", "")))
               .replace("{strategy}", cat.get("strategy", cat.get("label", ""))))


def load_feed():
    feed_path = os.path.join(ROOT, "data", "feed", DATE + ".txt")
    if os.path.exists(feed_path):
        try:
            txt = open(feed_path, encoding="utf-8").read()
            return txt[:4000] + ("\n...(素材过长已截断)" if len(txt) > 4000 else "")
        except Exception:
            return None
    return None


def build_batch(cats, extra=""):
    """为一批分类构建单次请求的 prompt，要求返回 {catId: {cells:[...]}}。"""
    blocks = []
    for cat in cats:
        cells = cat.get("cells") or CELLS
        lines = ["%s｜%s：%s" % (c["id"], c["title"], fill(c.get("prompt", ""), cat)) for c in cells]
        blocks.append(
            "【分类 %s】\n标签：%s\n主题：%s\n策略：%s\n需生成的版块：\n%s"
            % (cat["id"], cat.get("label", ""), cat.get("theme", ""),
               cat.get("strategy", ""), "\n".join("%d. %s" % (i + 1, p) for i, p in enumerate(lines)))
        )
    head = (
        "请为以下 %d 个分类分别生成今日（%s）内容。每个分类必须严格基于其自身的 theme 与 strategy 写作，"
        "禁止跨分类雷同或套用通用模板。\n\n%s\n\n"
        % (len(cats), DATE, "\n\n".join(blocks))
    )
    if any(c["id"] == "brief" for c in cats):
        feed = load_feed()
        if feed:
            head += (
                "【重要】以下是脚本抓取的今日真实热点素材（含来源），请严格基于这些真实素材撰写"
                "「拍卖行资讯 / 财经新闻 / 热点新闻 / 文创电商趋势」等模块，不得凭空编造数据或新闻；【铁律】任何具体数字（价格/指数/成交额/股价/百分比）、具体机构名、具体新闻事件，必须能在下方素材原文中找到对应依据；找不到的一律改写为定性描述，严禁编造任何具体数值；"
                "素材未覆盖的模块（金句、种草文案、标题、策略等）可正常发挥。\n真实素材如下：\n%s\n\n"
                % feed
            )
    head += (
        '只返回一个 JSON 对象，结构严格为 {"<分类id>": {"cells":[{"id":string,"title":string,"body":string}...]}}，'
        "每个分类的 cells 顺序与上面版块一致，id 与上面保持一致。不要任何解释文字、不要 markdown 代码块。"
    )
    if extra:
        head += "\n\n【脚本注入·今日主推约束（仅对简报生效，模型必须严格遵守）】\n%s\n" % extra
    return head


def extract_json(text):
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.startswith("json"):
            text = text[4:]
    return json.loads(text.strip())


def _call_once(endpoint, key, model, user, timeout=90):
    """单次调用，返回 (ok, result)；result 为解析后的 JSON 或错误描述字符串"""
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": user},
    ]
    payload = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.7,
        "max_tokens": 6000,
    }).encode("utf-8")
    req = urllib.request.Request(
        endpoint, data=payload,
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/znryddx/my-content-app",
            "X-Title": "my-content-app",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return True, extract_json(data["choices"][0]["message"]["content"])
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        return False, ("HTTP%d:%s" % (e.code, detail))
    except Exception as e:
        return False, str(e)


def call_model(user):
    """依次尝试模型通道，任一成功即返回。当前仅 OpenRouter 免费档可用。"""
    providers = []
    if API_KEY:
        providers.append(("OpenRouter", ENDPOINT, API_KEY, MODELS))
    # GitHub Models 已于 2026-07-30 退役、端点 DNS 不可达，临时禁用该通道避免无效重试
    # if GH_TOKEN:
    #     providers.append(("GitHubModels", GH_ENDPOINT, GH_TOKEN, GH_MODELS))
    if not providers:
        raise RuntimeError("缺少 LLM_API_KEY 环境变量（请在 Actions Secrets 中配置 OpenRouter Key）")

    last = None
    for pname, endpoint, key, models in providers:
        print("[info] 尝试通道: %s（%d 个模型）" % (pname, len(models)), flush=True)
        for model in models:
            for attempt in range(4):
                ok, res = _call_once(endpoint, key, model, user)
                if ok:
                    print("[ok] %s 命中模型 %s" % (pname, model), flush=True)
                    return res
                # 密钥类致命错误：直接放弃该通道
                if isinstance(res, str) and (res.startswith("HTTP401") or res.startswith("HTTP403")):
                    print("[warn] %s 密钥不可用（%s），切换通道" % (pname, res[:120]), flush=True)
                    last = res
                    break
                if isinstance(res, str) and res.startswith("HTTP404"):
                    print("[warn] %s 模型 %s 不存在，换下一个" % (pname, model), flush=True)
                    last = res
                    break
                wait = BACKOFF[min(attempt, len(BACKOFF) - 1)]
                wait = int(wait + random.uniform(0, wait * 0.4))
                print("[warn] %s %s 第%d次失败：%ds后重试 %s"
                      % (pname, model, attempt + 1, wait, str(res)[:120]), flush=True)
                last = res
                if attempt < 2:
                    time.sleep(wait)
        print("[warn] 通道 %s 全部失败，尝试下一个通道" % pname, flush=True)
    raise RuntimeError("所有通道均失败（多为排队/限流），最后错误: %s" % (str(last)[:300],))


def fallback(cat):
    cells = cat.get("cells") or CELLS
    return [{"id": c["id"], "title": c["title"],
             "body": "（今日自动生成暂未成功，将在下次定时任务重试）"} for c in cells]


def write_cat(cat, cells_map):
    cat_id = cat["id"]
    cells_meta = cat.get("cells") or CELLS
    folder = os.path.join(_base_dir(), cat_id)
    os.makedirs(folder, exist_ok=True)
    gen = cells_map.get(cat_id, {}).get("cells", []) if isinstance(cells_map, dict) else []
    # 兜底安全网：模型整体返回空时，用占位文案而非空 body（空 body 会被 App 误判成"生成中"）
    if not gen:
        gen = fallback(cat)
    by_id = {c.get("id"): c for c in gen}
    ordered = []
    for meta in cells_meta:
        c = by_id.get(meta["id"]) or {"id": meta["id"], "title": meta["title"], "body": ""}
        body = str(c.get("body", "")).strip()
        # 空 body 也用占位，避免 App 显示"生成中…"兜底
        if not body:
            body = "（今日自动生成暂未成功，将在下次定时任务重试）"
        ordered.append({"id": meta["id"], "title": meta["title"], "body": body})
    content = {"date": DATE, "category": cat.get("label", ""), "cells": ordered}

    with open(os.path.join(folder, DATE + ".json"), "w", encoding="utf-8") as f:
        json.dump(content, f, ensure_ascii=False, indent=2)

    real = sum(1 for c in ordered if str(c.get("body", "")).strip() and "暂未成功" not in c["body"])
    total = len(ordered)

    # 暂存模式：dates.json 与正式目录留到 publish 阶段同步，避免 App 提前把未发布内容当成已上线
    if STAGE_DIR:
        print("Staged %s/%s/%s.json  (%d/%d 真实, %d 占位)"
              % (STAGE_DIR, cat_id, DATE, real, total, total - real), flush=True)
        return

    dates_path = os.path.join(folder, "dates.json")
    dates = []
    if os.path.exists(dates_path):
        try:
            dates = json.load(open(dates_path, encoding="utf-8"))
        except Exception:
            dates = []
    if DATE not in dates:
        dates.append(DATE)
    dates.sort()
    with open(dates_path, "w", encoding="utf-8") as f:
        json.dump(dates, f, ensure_ascii=False, indent=2)
    print("Wrote data/%s/%s.json  (%d/%d 真实, %d 占位)"
          % (cat_id, DATE, real, total, total - real), flush=True)


def _cat_has_content(res, cat_id, n_meta):
    """判断模型返回中该分类是否每个版块都有非空 body。"""
    if not isinstance(res, dict):
        return False
    gen = res.get(cat_id, {}).get("cells", []) if cat_id in res else res.get("cells", [])
    if not gen or len(gen) < n_meta:
        return False
    return all(str(c.get("body", "")).strip() for c in gen)


def call_batch(batch, extra=""):
    # 每批仅一个分类（BATCH_SIZE=1）：聚焦单分类，避免免费模型在批量时掏空前几个分类
    cat = batch[0]
    cells_meta = cat.get("cells") or CELLS
    n = len(cells_meta)
    result = None
    for attempt in range(4):  # 单分类整体最多 4 轮（每轮内部已轮换 8 个模型 × 3 次）
        try:
            res = call_model(build_batch([cat], extra if cat["id"] == "brief" else ""))
        except Exception as e:
            print("[error] 生成失败：%s" % e, flush=True)
            res = {}
        # 兼容模型偶尔返回单分类旧格式 {"cells":[...]}
        if isinstance(res, dict) and "cells" in res and cat["id"] not in res:
            res = {cat["id"]: res}
        if _cat_has_content(res, cat["id"], n):
            result = res
            break
        print("[warn] 第 %d 次：分类 %s 存在空 body 或结构不全，重试" % (attempt + 1, cat["id"]), flush=True)
        if attempt < 3:
            time.sleep(12)
    if result is None:
        # 非破坏性：若当日该分类已有真实内容（如人工补种），不覆盖为占位
        existing = _cat_file(cat["id"])
        # 暂存模式：正式路径若已有真实内容（如人工补种），同样不覆盖为占位
        if STAGE_DIR:
            live = os.path.join(ROOT, "data", cat["id"], DATE + ".json")
            if os.path.exists(live):
                existing = live
        if os.path.exists(existing):
            try:
                ej = json.load(open(existing, encoding="utf-8"))
                if all(str(c.get("body", "")).strip() and "暂未成功" not in str(c.get("body", ""))
                       for c in ej.get("cells", [])):
                    print("[skip] 分类 %s 已有真实内容，跳过占位覆盖" % cat["id"], flush=True)
                    return True
            except Exception:
                pass
        print("[error] 分类 %s 多次为空，写兜底占位（本次视为生成失败）" % cat["id"], flush=True)
        write_cat(cat, {cat["id"]: {"cells": fallback(cat)}})
        return False
    write_cat(cat, result)
    return True


def chunked(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def load_rotation():
    p = os.path.join(ROOT, cfg.get("rotation", {}).get("state_file", "data/_rotation.json"))
    if os.path.exists(p):
        try:
            d = json.load(open(p, encoding="utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {"history": [], "today_main": None, "today_angles": []}


def save_rotation(state):
    p = os.path.join(ROOT, cfg.get("rotation", {}).get("state_file", "data/_rotation.json"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def cat_label(cid):
    for c in CATEGORIES:
        if c["id"] == cid:
            return c.get("label", cid)
    if cid in ANGLE_POOL:
        return ANGLE_POOL[cid].get("label", cid)
    return cid


def cat_theme(cid):
    for c in CATEGORIES:
        if c["id"] == cid:
            return c.get("theme", c.get("label", cid))
    if cid in ANGLE_POOL:
        return ANGLE_POOL[cid].get("label", cid)
    return cid


def nearest_festival(date_str):
    """近似计算今日/临近节庆（农历节日用公历近似日，仅作内容驱动，非精确历法）。"""
    try:
        y, m, d = (int(x) for x in date_str.split("-"))
    except Exception:
        return None
    fests = [
        (1, 1, "元旦"), (1, 15, "年货节"), (1, 29, "春节"), (2, 12, "元宵"),
        (2, 14, "情人节"), (3, 8, "妇女节"), (4, 5, "清明"), (5, 1, "劳动节"),
        (5, 10, "端午"), (5, 10, "母亲节(近似)"), (6, 1, "儿童节"),
        (6, 10, "父亲节(近似)"), (8, 19, "七夕"), (9, 10, "教师节"),
        (9, 27, "中秋"), (10, 1, "国庆"), (10, 21, "重阳"), (11, 11, "双11"),
        (12, 21, "冬至"), (12, 25, "圣诞"),
    ]
    days = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    cur = days[m - 1] + d

    def doy(mo, da):
        return days[mo - 1] + da
    best, best_diff = None, 999
    for fmo, fda, name in fests:
        fd = doy(fmo, fda)
        diff = abs(cur - fd)
        diff = min(diff, 365 - diff)
        if diff < best_diff:
            best_diff, best = diff, name
    return best if best_diff <= 6 else None


def pick_main(pool, history, avoid):
    recent = set(history[-avoid:]) if avoid and avoid > 0 else set()
    cands = [c for c in pool if c not in recent] or list(pool)
    def lu(c):
        return history[::-1].index(c) if c in history else 10 ** 9
    cands.sort(key=lu, reverse=True)
    return cands[0]


def pick_angles(pool, main, history, n):
    others = [c for c in pool if c != main]
    recent = set(history[-3:]) - {main}
    cands = [c for c in others if c not in recent] or others
    rnd = random.Random(DATE)
    rnd.shuffle(cands)
    return cands[:n]


def main():
    if not CATEGORIES:
        print("config.json 中没有 categories")
        return
    if not API_KEY:
        print("[fatal] 未设置 LLM_API_KEY，无法生成。请在仓库 Settings → Secrets → Actions 添加 LLM_API_KEY。")
        sys.exit(1)

    # ---- 轮换决策：每日 1 主推 + 顺带 3 轻角度 ----
    rot = cfg.get("rotation", {})
    pool = rot.get("main_pool") or [c["id"] for c in CATEGORIES if c["id"] not in rot.get("always_daily", [])]
    always = rot.get("always_daily", [])
    avoid = int(rot.get("avoid_repeat_days", 7) or 7)
    n_angles = int(rot.get("brief_light_angles", 3) or 3)

    state = load_rotation()
    history = state.get("history", []) or []
    main_cat = pick_main(pool, history, avoid)
    # 轻角度从完整品类库（含未开 tile 的器物）抽取，保证简报每天带出多品类角度
    angle_ids = [a["id"] for a in (rot.get("angle_pool") or [])] or list(pool)
    angles = pick_angles(angle_ids, main_cat, history, n_angles)
    if STAGE_DIR:
        # 暂存模式：只把本次决策写入暂存区 _meta.json，绝不触碰 _rotation.json。
        # 轮换推进推迟到 publish 阶段（一天仅一次），根除「触发几次就推进几次」的错乱。
        stage_root = os.path.join(ROOT, STAGE_DIR)
        os.makedirs(stage_root, exist_ok=True)
        with open(os.path.join(stage_root, "_meta.json"), "w", encoding="utf-8") as f:
            json.dump({"target_date": DATE, "main_cat": main_cat, "angles": angles,
                       "history_before": history[-max(avoid, 14):]},
                      f, ensure_ascii=False, indent=2)
        print("[stage] 轮换决策已写入 %s/_meta.json（未触碰 _rotation.json）" % STAGE_DIR, flush=True)
    else:
        history.append(main_cat)
        state["history"] = history[-max(avoid, 14):]
        state["today_main"] = main_cat
        state["today_angles"] = angles
        state["date"] = DATE
        save_rotation(state)

    # 香品二级细分：今日定一个 subtype 注入 theme/strategy（确定性，按日期）
    inc_sub = None
    if "incense" in (always + [main_cat]):
        subs = next((c.get("subtypes", []) for c in CATEGORIES if c["id"] == "incense"), []) or []
        if subs:
            seed = sum(int(ch) for ch in DATE if ch.isdigit())
            inc_sub = subs[seed % len(subs)]

    mt = cat_theme(main_cat).replace("{subtype}", inc_sub or "香品")
    fest = nearest_festival(DATE)
    fest_line = ("今日/临近节庆：%s。\n" % fest) if fest else "今日/临近节庆：无重大节庆（平常日）。\n"
    rotation_ctx = (
        "今日主推品类：%s（主题：%s）。\n"
        "简报需顺带轻角度的品类（各给一句轻量角度/钩子即可，不必展开）：%s。\n"
        "%s"
        "主推与顺带品类由脚本固定，严禁自选其他品类作为主推；主推品类已确保与近 %d 天不重复。"
        % (cat_label(main_cat), mt, "、".join(cat_label(a) for a in angles), fest_line, avoid)
    )

    # 待生成集合：默认全量生成所有品类（全8日更）；若显式设置 ROTATION_MODE=1 则退回「1 主推 + 常驻」轮换模式。
    # 依据：OpenRouter 免费档每模型每天 ~20 次；全部 11 品类 ≈ 11 次调用，仍在额度内（历史"额度耗尽"是反复手动重跑所致）。
    if os.environ.get("ROTATION_MODE") == "1":
        to_gen_ids = set(always) | {main_cat}
    else:
        to_gen_ids = {c["id"] for c in CATEGORIES}
    to_gen = [c for c in CATEGORIES if c["id"] in to_gen_ids]
    print("今日主推：%s%s | 顺带：%s | 常驻：%s"
          % (cat_label(main_cat), ("·" + inc_sub) if inc_sub else "",
             "、".join(cat_label(a) for a in angles),
             "、".join(cat_label(x) for x in always)))
    print("本次生成 %d 个分类：%s" % (len(to_gen), ",".join(c["id"] for c in to_gen)))

    # 幂等：本次目标的内容已生成齐全则直接跳过，避免每次错峰触发都重复消耗免费额度。
    # 这是「同一 workflow 每天触发 N 次」仍能保持一天一份内容的关键。
    if all(_staged_ok(c["id"], len(c.get("cells") or CELLS)) for c in to_gen):
        print("[skip] %s 的内容已全部存在且为真实内容，跳过本次生成（幂等）" % DATE, flush=True)
        return

    failed = []
    for i, cat in enumerate(to_gen):
        c = dict(cat)
        if c["id"] == "incense" and inc_sub:
            c["theme"] = (c.get("theme") or "").replace("{subtype}", inc_sub)
            c["strategy"] = (c.get("strategy") or "").replace("{subtype}", inc_sub)
        print("--- %d/%d：%s ---" % (i + 1, len(to_gen), c["id"]), flush=True)
        ok = call_batch([c], rotation_ctx)
        if not ok:
            failed.append(c["id"])
        if i < len(to_gen) - 1:
            time.sleep(35)  # 分类间间隔，进一步避开免费档 RPM
    print("All done.")
    if failed:
        # 有分类仅产出占位/无真实内容：以非零码退出，使 Actions 流水线标记失败并触发告警，
        # 杜绝「假成功 → 静默断更」。需人工或兜底链路介入后重新生成当日内容。
        print("[fatal] 以下分类生成失败（仅占位/无真实内容）：%s。流水线将标记为失败。" % ", ".join(failed))
        sys.exit(1)


if __name__ == "__main__":
    main()
