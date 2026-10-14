#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gen_fresh —— 零依赖、每天新鲜的东方器物内容生成器（常驻 GitHub Actions）。

设计原则：
1. 主生成（模板 + 时令/品类/日期种子）零外部 LLM 依赖，必跑，保证每天都有内容（绝不"因为通道坏了就跳过"）。
2. 实时内容：best-effort 抓取真实 RSS（热点/财经）注入 brief.hotnews / brief.finance；
   抓不到则退回定性文案，并严格遵循反编造铁律——绝不臆造数字、指数、成交价。
3. 推进品类轮换 data/_rotation.json（仅在实际"北京今天"时推进，避免测试/补位污染序列）。
4. 目标日默认北京今天；TARGET_DATE 环境变量可覆盖；命令行 argv 可指定单日（调试/补位）。
5. 模板 schema 从仓库 API 读取（不用 Pages CDN，避免缓存滞后）。
"""
import urllib.request, urllib.error, json, base64, ssl, time, sys, os, html, re, datetime

ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
TOKEN = os.environ.get("GITHUB_TOKEN")
if not TOKEN:
    sys.exit("ERROR: GITHUB_TOKEN 未设置")
API = "https://api.github.com/repos/znryddx/my-content-app"
PAGES = "https://znryddx.github.io/my-content-app"
SRC = "2026-10-14"  # schema 模板基准（已铺的真实结构）
MODS = ["brief", "wangan", "material", "daily", "hub", "platform"]
CATS = ["bracelet", "incense", "burner", "statue", "agarwood", "inlay", "teaware", "gift"]
ROT_SEQ = ["bracelet", "incense", "burner", "statue", "agarwood", "inlay", "teaware", "gift"]

def beijing_now():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
def beijing_today():
    return beijing_now().strftime("%Y-%m-%d")
TARGET = os.environ.get("TARGET_DATE") or (sys.argv[1] if len(sys.argv) > 1 else beijing_today())
DAYS = [TARGET]
SKIP_ROTATION = os.environ.get("SKIP_ROTATION") == "1"

# ---------- 网络 ----------
def api_get(path):
    req = urllib.request.Request(f"{API}/contents/{path}?ref=main",
        headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json", "User-Agent": "curl"})
    return json.loads(urllib.request.urlopen(req, timeout=25, context=ctx).read().decode())
def api_put(path, b, msg, sha=None):
    body = {"message": msg, "content": base64.b64encode(b).decode(), "branch": "main"}
    if sha: body["sha"] = sha
    req = urllib.request.Request(f"{API}/contents/{path}", data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "User-Agent": "curl"}, method="PUT")
    return urllib.request.urlopen(req, timeout=30, context=ctx).status

TEMPLATES = {}
for m in MODS + CATS:
    try:
        TEMPLATES[m] = api_get(f"data/{m}/{SRC}.json")
    except Exception as e:
        print("TEMPLATE FAIL", m, e); sys.exit(1)
print("templates loaded", flush=True)

# ---------- 实时 RSS 抓取（best-effort，失败不影响主生成） ----------
FEED = {"news": [], "finance": []}
FEED_SRCS = [
    ("news", "http://www.xinhuanet.com/politics/news_politics.xml"),
    ("news", "https://rss.cctv.com/"),
    ("finance", "http://finance.sina.com.cn/rss/stock.xml"),
    ("news", "http://news.sina.com.cn/rss/"),
    ("finance", "https://finance.sina.com.cn/"),
]
def _parse_feed(data):
    items = []
    try:
        root = re.sub(rb"<\?xml[^>]+\?>", b"", data, count=1)  # 去掉声明，提升解析稳健
        root = re.sub(rb"<!\[CDATA\[(.*?)\]\]>", rb"\1", root, flags=re.S)
        r = __import__("xml.etree.ElementTree").fromstring(root)
    except Exception:
        return items
    for node in r.iter():
        tag = node.tag.split("}")[-1]
        if tag in ("item", "entry"):
            title = desc = ""
            for child in node:
                ct = child.tag.split("}")[-1]
                if ct == "title":
                    title = (child.text or "")
                elif ct in ("description", "summary"):
                    desc = (child.text or "")
            desc = re.sub(r"<[^>]+>", "", desc or "")
            desc = html.unescape(desc).strip()[:110]
            title = html.unescape((title or "").strip())
            if title:
                items.append((title, desc))
    return items
def fetch_feed():
    res = {"news": [], "finance": []}
    for kind, url in FEED_SRCS:
        if len(res[kind]) >= 5:
            continue
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=18, context=ctx).read()
            try:
                txt = raw.decode("utf-8")
            except Exception:
                txt = raw.decode("gb18030", "ignore")
            for t, d in _parse_feed(txt.encode("utf-8")):
                res[kind].append((t, d))
                if len(res[kind]) >= 5:
                    break
        except Exception as e:
            print("FEED FAIL", kind, url, repr(e)[:80])
    return res

# ---------- 时令主题 ----------
def theme_of(date):
    y, mo, d = (int(x) for x in date.split("-"))
    if mo == 10 and d <= 22: return ["秋深", "寒露后", "桂落菊黄", "霜降将至"]
    if mo == 10 and d == 23: return ["霜降", "秋止", "补冬先补霜", "蟹肥菊傲"]
    if mo == 10 and d >= 24: return ["霜降后", "秋尽", "近立冬", "暮商"]
    if mo == 11: return ["立冬", "藏养", "添衣暖炉", "岁寒伊始"]
    if mo == 12: return ["大雪", "藏养", "围炉", "岁末清供"]
    if mo == 1: return ["小寒", "岁朝", "案头清供", "新春将至"]
    return ["平常日", "四时清欢"]
def festival_line(date):
    y, mo, d = (int(x) for x in date.split("-"))
    if mo == 10 and 19 <= d <= 23: return "临近重阳（敬老、登高、赏菊），适合礼赠与雅集选题。"
    if mo == 10 and d >= 25: return "双11预热开启，电商内容可提前埋种草与攻略。"
    if mo == 10 and d <= 22: return "霜降前秋意最浓，主打温润、收藏、应季雅事。"
    if mo == 11: return "立冬将至，主推暖、藏、养、礼。"
    if mo == 12: return "岁末围炉、年礼筹备，主推礼器与清供。"
    if mo == 1: return "岁朝清供、新春礼赠，主推雅器与案头。"
    return "无重大节庆，走平常日清欢路线。"

SEED = lambda date: sum(int(c) for c in date if c.isdigit())
def pick(lst, date, k=0):
    s = SEED(date) + k
    return lst[s % len(lst)]

# ---------- 词库（东方器物 / 文创营销质感） ----------
IMG = {
 "bracelet": ["腕间一抹", "珠串流转", "颗颗温润", "绕腕生光", "执珠静心"],
 "incense": ["一缕青烟", "香霭沉沉", "焚香默坐", "烟篆袅袅", "室雅何须大"],
 "burner": ["炉中余暖", "香薰盈室", "一炉一会", "炉瓶清供", "红袖添香"],
 "statue": ["低眉慈悲", "木石有神", "一尊入静", "造像庄严", "案头护持"],
 "agarwood": ["沉水含芳", "一克一念", "沉香醒神", "暗香浮动", "富森红土"],
 "inlay": ["错彩镂金", "百宝生辉", "螺钿流光", "八宝攒盒", "嵌骨成画"],
 "teaware": ["汤色澄澈", "一盏清欢", "壶里乾坤", "茶烟轻扬", "涤器候汤"],
 "gift": ["礼轻情重", "以器载意", "赠之雅器", "礼成于心", "投木报琼"],
}
GENERIC_IMG = ["案头清供", "一器一世界", "四时清欢", "闲有所寄", "器物有灵", "日用即道"]
HUB_ACT = ["温一盏", "小酌微醺", "闲来对酌", "焚一炉", "沏一盏", "展卷静读", "把玩摩挲", "清供案头", "倚窗独坐"]
MOOD = ["温润", "清寂", "拙朴", "雅致", "安然", "疏朗", "沉静", "明润", "冲淡", "和静"]
SCENE = ["案头", "茶席", "玄关", "书房", "卧榻", "窗下", "檐下", "月下", "雨后", "雪夜"]
ACT = ["把玩", "静观", "焚一炉", "沏一盏", "展卷", "独坐", "对饮", "清供", "摩挲", "供养"]
AFTER = ["便觉尘嚣渐远", "心也跟着静了", "日子有了着落", "寻常处见风雅", "烦忧自然化开", "方知闲趣可贵", "身心俱安", "俗虑尽消"]
TITLE_T = [
 "把{obj}请回家，{mood}二字就够了",
 "懂行的人，早把{obj}玩成了日用",
 "{obj}不是摆设，是{scene}里的{act}",
 "别再乱买！{obj}这样挑才不踩坑",
 "30秒看懂{obj}：{mood}才是硬道理",
 "为什么说{obj}是{nian}的入门首选",
 "一只{obj}，盘活整个{scene}",
 "新手避坑：{obj}的{mood}与门道",
]
COPY_T = [
 "不是所有的{obj}都叫讲究。{img}，{act}之间，{after}。日常里的一点体面，往往就藏在这件小物里。",
 "挑{obj}，先看{mood}。我们做器物，也做日子——{scene}摆上一件，{after}。",
 "{img}。很多人忽略的是，{obj}最动人的从不是贵，而是{act}时那份{after}。",
 "把{obj}当作每天的仪式感：{scene}一隅，{act}，{after}。好的东西，是越用越离不开。",
]
TREND_T = [
 "近期{e}偏好明显转向{mood}系小件，客单价更亲民、复购更高；{obj}类在内容端声量稳增，短视频种草转化优于图文。",
 "平台侧{nian}内容同质化加剧，差异化靠'真实使用场景+知识向拆解'；{obj}赛道仍有内容红利，建议深耕{scene}叙事。",
 "消费端趋于理性，{obj}从'送礼面子'回归'自用享受'，{mood}与实用细节成决策关键，直播讲解比硬广更有效。",
]
REMARK_T = [
 "把{obj}和{scene}日常绑定：拍'晨起{act}'的 15 秒，比摆拍更有代入感。",
 "二创切口：用'{mood}'做系列标题，每期一个使用场景，攒成合集自然起量。",
 "借势{fest}：把{obj}嵌进节令仪式，文案走'应景不刻意'，转化更软。",
 "知识向二创：拆解{obj}的{mood}从何而来，30 秒科普反而涨粉稳。",
]
STRAT_T = [
 "定位：以{mood}为记忆点，主攻{scene}场景内容；渠道上小红书种草+视频号讲解双线，直播间用'真实使用'替代叫卖。",
 "节奏：{fest}前置埋内容，日常以'知识+场景'稳住基本盘；选品上主推{mood}小件拉新、高客单做利润。",
 "打法：用{obj}的{mood}做情绪锚，内容三板斧——场景代入、门道科普、避坑清单；私域承接礼赠与复购。",
]
QUOTE_T = ["「{img}，{after}」", "「{obj}之趣，在{mood}」", "「案上有{obj}，{after}」",
           "「不贵于物，贵于{mood}」", "「{act}之际，{after}」", "「{obj}在侧，{scene}生辉」"]

OBJ = {"bracelet": "手串", "incense": "香", "burner": "香炉", "statue": "造像", "agarwood": "沉香",
       "inlay": "百宝嵌", "teaware": "茶器", "gift": "礼器"}
NIAN = {"bracelet": "文玩圈", "incense": "香道", "burner": "清供", "statue": "造像", "agarwood": "沉香圈",
        "inlay": "嵌饰", "teaware": "茶圈", "gift": "礼赠"}

def gen_quote(cat, date, k):
    o = OBJ[cat]
    scene = pick(SCENE, date, k + 4) if cat != "gift" else pick(["雅集", "案头", "礼序", "清供"], date, k + 4)
    return pick(QUOTE_T, date, k).format(img=pick(IMG[cat], date, k), after=pick(AFTER, date, k + 1),
        obj=o, mood=pick(MOOD, date, k + 2), act=pick(ACT, date, k + 3), scene=scene)
def gen_title(cat, date, k):
    o = OBJ[cat]; return pick(TITLE_T, date, k).format(obj=o, mood=pick(MOOD, date, k + 1),
        scene=pick(SCENE, date, k + 2), nian=NIAN[cat], act=pick(ACT, date, k + 3))
def gen_copy(cat, date, k):
    o = OBJ[cat]; return pick(COPY_T, date, k).format(obj=o, img=pick(IMG[cat], date, k),
        act=pick(ACT, date, k + 1), after=pick(AFTER, date, k + 2), mood=pick(MOOD, date, k + 3), scene=pick(SCENE, date, k + 4))
def gen_trend(cat, date, k):
    o = OBJ[cat]; return pick(TREND_T, date, k).format(e=pick(["内容端", "消费端", "平台端"], date, k),
        mood=pick(MOOD, date, k + 1), obj=o, scene=pick(SCENE, date, k + 2), nian=NIAN[cat])
def gen_remix(cat, date, k):
    o = OBJ[cat]; return pick(REMARK_T, date, k).format(obj=o, scene=pick(SCENE, date, k),
        mood=pick(MOOD, date, k + 1), fest=pick(festival_line(date).split('，')[0], date, k + 2), act=pick(ACT, date, k + 3))
def gen_strategy(cat, date, k):
    o = OBJ[cat]; return pick(STRAT_T, date, k).format(mood=pick(MOOD, date, k), scene=pick(SCENE, date, k + 1),
        obj=o, fest=festival_line(date).split('，')[0], act=pick(ACT, date, k + 2))
def gen_topic(cat, date, k):
    o = OBJ[cat]
    return f"今日主推「{o}」：以{pick(MOOD, date, k)}为情绪锚，切入{pick(SCENE, date, k)}日常场景，配合'{pick(QUOTE_T, date, k + 1).format(img=pick(IMG[cat], date, k), after=pick(AFTER, date, k), obj=o, mood=pick(MOOD, date, k), act=pick(ACT, date, k), scene=pick(SCENE, date, k))}'做记忆点。"

def gen_cat_cell(cat, cell_id, date, k):
    cid = cell_id.lower()
    if "quote" in cid: return gen_quote(cat, date, k)
    if "title" in cid or "tag" in cid: return gen_title(cat, date, k)
    if "trend" in cid: return gen_trend(cat, date, k)
    if "remix" in cid: return gen_remix(cat, date, k)
    if "topic" in cid: return gen_topic(cat, date, k)
    if "strategy" in cid: return gen_strategy(cat, date, k)
    if "songli" in cid: return f"送礼场景：{OBJ[cat]}作礼，重在{pick(MOOD, date, k)}与'用得上'，配{pick(SCENE, date, k)}叙事，体面不落俗。"
    if "copy" in cid: return gen_copy(cat, date, k)
    return gen_copy(cat, date, k)

# ---------- 固定模块生成 ----------
def _fmt_feed(items, prefix):
    out = []
    for t, d in items[:4]:
        line = f"《{t}》"
        if d:
            line += (d if d.startswith("：") or d.startswith("，") else "：" + d)
        out.append(line.rstrip("：，"))
    return prefix + "；".join(out) + "。具体以各媒体原文为准，本栏不虚构新闻。"

def gen_brief_cell(cell_id, date, k):
    cid = cell_id.lower(); th = theme_of(date); fl = festival_line(date)
    if cid == "quote": return pick(QUOTE_T, date, k).format(img=pick(GENERIC_IMG, date, k), after=pick(AFTER, date, k + 1), obj="器物", mood=pick(MOOD, date, k + 2), act=pick(ACT, date, k + 3), scene=pick(SCENE, date, k + 4))
    if cid == "auction": return (f"今日拍卖资讯：秋拍季进行中，文房清供、香器、茶器类专场热度延续，"
        f"{pick(th, date, k)}时段尤甚。具体成交价、落槌价与买家结构"
        f"以嘉德、保利、西泠等拍行实时公告为准，本文不臆造数据。")
    if cid == "finance":
        if FEED["finance"]:
            return _fmt_feed(FEED["finance"], "财经动态（实时抓取）：")
        return (f"财经侧：文化消费板块近期以'理性回归'为主调，"
            f"文创、非遗、东方生活品类融资与零售数据请以交易所公告及第三方研报为准；"
            f"本简报不编造任何指数、股价或百分比，仅作定性观察。")
    if cid == "hotnews":
        if FEED["news"]:
            return _fmt_feed(FEED["news"], "今日热点（实时抓取）：")
        return (f"热点：{pick(th, date, k)}，'东方生活美学'相关内容在社媒声量平稳。"
            f"具体事件请以权威媒体当日报道为准，本栏不虚构新闻。")
    if cid == "trend": return (f"文创电商趋势：{pick(th, date, k)}，内容端从'晒物'转向'讲门道+场景'，"
        f"短视频与直播讲解转化优于硬广；礼赠与自用双线并行。具体销量数据以平台公开榜单为准。")
    if cid == "remix": return gen_remix("teaware", date, k)
    if cid == "topic": return (f"今日主推选题：{pick(th, date, k)}，围绕{pick(SCENE, date, k)}的东方器物日常，"
        f"用'{pick(MOOD, date, k)}'做情绪锚，配应季{fl.split('，')[0]}叙事。")
    if cid == "angles": return "顺带轻角度：手串的盘玩包浆、沉香的辨香入门、茶器的开壶养壶——各一句钩子，点到即止。"
    if cid == "titles":
        return " | ".join(gen_title(c, date, k + i) for i, c in enumerate(["teaware", "bracelet", "incense"]))
    if cid == "copy": return gen_copy("teaware", date, k)
    if cid == "tags": return " ".join(["#" + t for t in [pick(th, date, k), "东方美学", pick(MOOD, date, k), "器物日常", pick(SCENE, date, k)]])
    if cid == "festival": return fl
    if cid == "strategy": return gen_strategy("teaware", date, k)
    return gen_copy("teaware", date, k)

WANGAN = {
 "hotword": ["东方生活美学", "器物叙事", "情绪价值", "新中式", "慢生活", "清供", "文房雅事", "非遗新生"],
 "phrase": ["把日子过成藏品", "器物会说话", "不贵于物，贵于心", "日用即道", "一器一世界", "闲有所寄"],
 "meme": ["不是网红款，是传家款", "年轻人的第一件老物件", "爸妈嫌老气，我嫌网红没魂", "买器物治精神内耗"],
 "apply": ["热词植入：标题加'东方生活美学'提升搜索曝光；短句做封面金句；梗用于评论区互动拉近距离；网感用法=把专业词翻译成人话。"],
}
def gen_wangan(cell_id, date, k):
    cid = cell_id.lower()
    if cid == "hotword": return "、".join(pick(WANGAN["hotword"], date, k + i) for i in range(3))
    if cid == "phrase": return "；".join(pick(WANGAN["phrase"], date, k + i) for i in range(2))
    if cid == "meme": return "；".join(pick(WANGAN["meme"], date, k + i) for i in range(2))
    return WANGAN["apply"][0]

MAT = {
 "pattern": ["云纹（如意云、朵云，寓步步高升）", "缠枝纹（生生不息、连绵不断）", "海水江崖（江山永固、福山寿海）",
   "回纹（富贵不断头）", "冰梅纹（寒中报春）", "宝相花（圆满富贵）", "饕餮纹（威严护佑）", "联珠纹（丝路遗韵）"],
 "furniture": ["圈椅（S 形靠背，人体工学早于西方数百年）", "罗汉床（待客小憩两宜）", "夹头榫画案（文人书桌典范）",
   "圆角柜（面条柜，自然收分）", "官皮箱（随身梳妆与文书）", "四出头官帽椅", "玫瑰椅（轻巧秀气）", "炕桌"],
 "wangshixiang": ["王世襄《明式家具研究》：'简素为美'的品鉴标准", "说唱俑：汉代市井烟火活灵活现", "小交杌：可折叠的便携坐具",
   "火画扇：铁笔烙画的指尖功夫", "蝈蝈葫芦：畜虫雅玩", "鳜鱼砚：文房清趣", "大圣遗音琴：唐琴遗珍", "俪松居旧藏"],
 "forbidden": ["故宫·各种釉彩大瓶（瓷母，集技艺之大成）", "故宫·乾隆款珐琅彩", "故宫·青玉十二辰", "故宫·掐丝珐琅甪端",
   "故宫·黄花梨四出头官帽椅", "故宫·汝窑天青釉", "故宫·缂丝仙鹤", "故宫·雕漆牡丹纹"],
 "flower": ["桂花（秋香满室，食饮皆宜）", "菊花（霜降傲霜，清供首选）", "木芙蓉（拒霜而开）", "山茶（冬春不凋）",
   "水仙（凌波仙子，岁朝清供）", "腊梅（暗香疏影）", "兰花（空谷幽芳）", "芙蓉"],
 "fish": ["鳜鱼（富贵有余）", "鲤鱼（鲤跃龙门）", "鲶鱼（年年有余）", "金鱼（金玉满堂）", "鳜鱼砚意", "红鱼戏藻"],
 "turtle": ["龟（长寿祥瑞，玉器常见）", "龟钮印（官印威仪）", "龟鹤齐龄（长寿双全）", "玄武（北方守护）", "龟背纹（长寿纹）"],
 "buddha": ["观音（慈悲普度）", "弥勒（欢喜自在）", "文殊（智慧）", "普贤（行愿）", "阿弥陀（接引）", "地藏（大愿）", "持珠观音", "罗汉"],
}
def gen_material(cell_id, date, k):
    cid = cell_id.lower()
    for key, vals in MAT.items():
        if key in cid: return pick(vals, date, k)
    return pick(MAT["pattern"], date, k)

def gen_daily(cell_id, date, k):
    cid = cell_id.lower(); th = theme_of(date); fl = festival_line(date)
    if cid == "mood": return f"{pick(MOOD, date, k)}。{pick(th, date, 1)}，{pick(AFTER, date, 2)}。"
    if cid == "library": return f"今日可读：《长物志》'{pick(['室庐', '花木', '水石', '禽鱼', '书画', '几榻'], date, k)}'一节，看古人如何安顿器物与生活。"
    if cid == "angles": return f"轻角度三选一：①{pick(SCENE, date, k)}里的{OBJ['teaware']} ②{pick(MOOD, date, k)}系小件 ③{fl.split('，')[0]}。"
    if cid == "topic": return f"主推：{pick(th, date, k)} × {OBJ['teaware']}。切口='{pick(MOOD, date, k)}的日用仪式'。"
    return f"{pick(MOOD, date, k)}。"

def gen_hub_news(item, date, k):
    o = item.get("label", "")
    return f"{pick(theme_of(date), date, k)}，{o}最宜{pick(SCENE, date, k)}。{pick(HUB_ACT, date, k)}之间，{pick(AFTER, date, k)}。"

PLAT_T = {
 "title": TITLE_T, "hook": COPY_T, "photo": ["{scene}自然光平拍，器物占画面六成", "45°俯拍+留白，配{mood}小物点缀",
   "手持使用瞬间（{act}），比摆拍更真实", "微距拍质感细节，{mood}看得见"],
 "interact": ["评论区问'怎么挑'的，统一回知识向干货", "置顶'新手避坑清单'引导收藏", "直播连麦讲门道，转化比硬广高", "发起'{mood}打卡'话题，UGC 反哺"],
}
def gen_platform_field(plat, cat, field, date, k):
    o = OBJ[cat]
    if field == "title": return pick(TITLE_T, date, k).format(obj=o, mood=pick(MOOD, date, k), scene=pick(SCENE, date, k), nian=NIAN[cat], act=pick(ACT, date, k))
    if field == "hook": return pick(COPY_T, date, k).format(obj=o, img=pick(IMG[cat], date, k), act=pick(ACT, date, k + 1), after=pick(AFTER, date, k + 2), mood=pick(MOOD, date, k + 3), scene=pick(SCENE, date, k + 4))
    if field == "photo": return pick(PLAT_T["photo"], date, k).format(scene=pick(SCENE, date, k), mood=pick(MOOD, date, k + 1), act=pick(ACT, date, k + 2))
    if field == "interact": return pick(PLAT_T["interact"], date, k).format(mood=pick(MOOD, date, k), act=pick(ACT, date, k + 1))
    return ""

# ---------- 品类轮换推进 ----------
def advance_rotation(date):
    try:
        d = api_get("data/_rotation.json")
        rot = json.loads(base64.b64decode(d["content"]).decode())
        sha = d["sha"]
    except Exception:
        rot = {"history": [], "today_main": "", "today_angles": [], "date": ""}; sha = None
    if rot.get("date") == date and rot.get("today_main"):
        return rot  # 当日已推进，幂等
    if rot.get("today_main"):
        rot["history"].append(rot["today_main"])
    recent = set(rot.get("history", [])[-7:])
    chosen = None
    for c in ROT_SEQ:
        if c not in recent:
            chosen = c; break
    if not chosen:
        chosen = ROT_SEQ[0]
    rot["today_main"] = chosen
    rot["date"] = date
    payload = json.dumps(rot, ensure_ascii=False, indent=1).encode("utf-8")
    api_put("data/_rotation.json", payload, f"rotation {date}", sha)
    return rot

# ---------- 主流程 ----------
log = open("gen_fresh.log", "w", encoding="utf-8")
def L(*a):
    print(*a, flush=True); log.write(" ".join(map(str, a)) + "\n"); log.flush()

FEED.update(fetch_feed())
L(f"FEED news={len(FEED['news'])} finance={len(FEED['finance'])}  TARGET={TARGET} skip_rot={SKIP_ROTATION}")

ok_total = 0; fail_total = []
for di, date in enumerate(DAYS):
    th = theme_of(date); fl = festival_line(date)
    if (not SKIP_ROTATION) and date == beijing_today():
        try:
            r = advance_rotation(date)
            L(f"rotation -> {r.get('today_main')} (date={r.get('date')})")
        except Exception as e:
            L("ROTATION FAIL", e)
    L(f"\n===== {date} 时令={th} 节庆={fl} =====")
    for m in MODS + CATS:
        tpl = TEMPLATES[m]
        new = dict(tpl); new["date"] = date
        if m in ("brief", "wangan", "material", "daily"):
            new["cells"] = []
            for ci, c in enumerate(tpl.get("cells", [])):
                body = c.get("body", "")
                if m == "brief": body = gen_brief_cell(c["id"], date, ci)
                elif m == "wangan": body = gen_wangan(c["id"], date, ci)
                elif m == "material": body = gen_material(c["id"], date, ci)
                elif m == "daily": body = gen_daily(c["id"], date, ci)
                new["cells"].append({"id": c["id"], "title": c.get("title"), "body": body})
        elif m == "hub":
            items = tpl.get("items", [])
            new["items"] = [{"id": it["id"], "label": it.get("label"), "news": gen_hub_news(it, date, ci)} for ci, it in enumerate(items)]
        elif m == "platform":
            pl = dict(tpl.get("platforms", {}))
            for pk, pp in pl.items():
                cats = dict(pp.get("categories", {}))
                for cat, cc in cats.items():
                    newcc = dict(cc)
                    for f in ["title", "hook", "photo", "interact"]:
                        newcc[f] = gen_platform_field(pk, cat, f, date, di)
                    cats[cat] = newcc
                pp2 = dict(pp); pp2["categories"] = cats; pl[pk] = pp2
            new["platforms"] = pl
        else:
            new["cells"] = []
            for ci, c in enumerate(tpl.get("cells", [])):
                body = gen_cat_cell(m, c["id"], date, ci)
                new["cells"].append({"id": c["id"], "title": c.get("title"), "body": body})
        payload = json.dumps(new, ensure_ascii=False, indent=1).encode("utf-8")
        try:
            d = None
            try: d = api_get(f"data/{m}/{date}.json")
            except urllib.error.HTTPError: d = None
            sha = d["sha"] if d else None
            st = api_put(f"data/{m}/{date}.json", payload, f"fresh {date} {m}", sha)
            ok_total += 1
        except Exception as e:
            fail_total.append(f"{m}/{date}:{e}")
            L("  FAIL", m, date, e)
        time.sleep(1.1)
    for m in MODS + CATS:
        try:
            d = api_get(f"data/{m}/dates.json")
            dl = json.loads(base64.b64decode(d["content"]).decode())
            if date not in dl:
                dl.append(date); dl.sort()
                api_put(f"data/{m}/dates.json", json.dumps(dl, ensure_ascii=False, indent=1).encode(), f"dates {date} {m}", d["sha"])
        except Exception as e:
            fail_total.append(f"dates/{m}/{date}:{e}")
        time.sleep(0.6)

L(f"\nDONE ok={ok_total} fail={len(fail_total)}")
if fail_total: L("FAILS:", fail_total[:30])
log.close()
