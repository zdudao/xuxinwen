#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
convert_daily.py —— 将 TrendRadar 原始 HTML 转换为黑红报纸风格日报 + 更新首页

用法:
    python tools/convert_daily.py \
        --input <TrendRadar原始HTML路径> \
        [--output-dir <站点html目录, 默认 .>] \
        [--index <站点首页路径, 默认 ./index.html>] \
        [--ai-key <Deepseek API Key>] \
        [--ai-model deepseek-chat] \
        [--skip-ai]   # 跳过 AI 三段式生成（降级模式）

流程:
  1. 解析 TrendRadar 原始 HTML（分类新闻 + RSS + AI 分析块）
  2. 调用 Deepseek 生成: 头条标题 / 4 信号卡 / 每条新闻 现象-判断-动作
  3. 生成黑红报纸风格日报 html/YYYY-MM-DD/HH-MM.html
  4. 更新首页 index.html（今日头条 + 归档列表 + 期数）
"""
import argparse
import datetime
import html as html_mod
import json
import os
import re
import sys
import urllib.request
import urllib.parse

# ══════════════════════════════════════════════════════════════
# 1. 解析 TrendRadar 原始 HTML
# ══════════════════════════════════════════════════════════════

# ─────────────────────────────────────────────────────────────
# V1 证据链基础定义（采集层打底）
# 设计原则：话题=发现入口，不是内容本身；原链补全走"候选制"，不自动采信。
# ─────────────────────────────────────────────────────────────
import hashlib

# 高风险类别关键词：命中即打 risk_flags，触发高风险证据闸门（非发布阻断）
_HIGH_RISK_RULES = {
    "食品安全": ("食安", "食品", "猪肉", "肉类", "餐饮", "食物中毒", "添加剂", "过期", "变质"),
    "消防安全": ("火灾", "消防", "起火", "动火", "爆炸", "燃", "疏散", "逃生"),
    "监管处罚": ("处罚", "罚没", "罚款", "督办", "立案", "查处", "吊销", "召回", "整治"),
    "公共安全": ("事故", "伤亡", "死亡", "坍塌", "中毒", "遇难", "刑事", "刑拘", "逮捕"),
}

# 官方源域名白名单（高风险候选优先采信）：政府/监管/应急/央媒
_OFFICIAL_DOMAINS = (
    "gov.cn", "people.com.cn", "xinhuanet.com", "news.cn", "cctv.com",
    "cctvnews.cn", "chinanews.com.cn", "aqsc.cn", "mem.gov.cn", "samr.gov.cn",
    "news.cn", "cnr.cn", "chinadaily.com.cn", "legaldaily.com.cn", "jcrb.com",
)
# 媒体源域名（次优先）
_MEDIA_DOMAINS = (
    "thepaper.cn", "news.qq.com", "jin10.com", "cls.cn", "yicai.com",
    "21jingji.com", "caixin.com", "stcn.com", "eeo.com.cn", "jiemian.com",
    "sina.com.cn", "163.com", "sohu.com", "ifeng.com", "wallstreetcn.com",
    "xueqiu.com", "geelongweekly.com", "36kr.com", "ithome.com",
)

# 证据状态枚举
EVIDENCE_VERIFIED = "verified"          # 已找到官方/权威正文
EVIDENCE_CANDIDATE = "candidate_only"   # 仅有候选链接，未核实
EVIDENCE_NO_CANDIDATE = "no_candidate"  # 没搜到候选
EVIDENCE_FETCH_FAILED = "fetch_failed"  # 有链接但抓取失败
EVIDENCE_BODY_EMPTY = "body_empty"      # 抓到页面但正文为空
EVIDENCE_TITLE_ONLY = "title_only"      # 只有标题线索（默认）
# 只有 verified 才算可信正文：官方源抓到正文同样走 verified 路径，不存在 "official_body" 状态。
_EVIDENCE_TRUSTED = (EVIDENCE_VERIFIED,)


def _risk_gate_level(it: dict) -> str:
    """高风险条目的闸门级别——qa_report / 页面横幅 / 逐条徽标三处统一走这里。

    clear     非高风险，或已拿到可信正文（verified）
    candidate 候选源已有正文（candidate_only + full_text 非空）：逐条标
              「高风险·候选源·待核实」，QA 记录供抽查，不把整期拖成待确认版
    hard      硬未核实（title_only / no_candidate / fetch_failed / body_empty，
              以及 candidate_only 但没抓到正文）：整期待人工确认 + 逐条徽标
    """
    if not (it.get("risk_flags") or []):
        return "clear"
    st = it.get("evidence_status", EVIDENCE_TITLE_ONLY)
    if st in _EVIDENCE_TRUSTED:
        return "clear"
    if st == EVIDENCE_CANDIDATE and (it.get("full_text") or "").strip():
        return "candidate"
    return "hard"


def _stable_item_id(date: str, group: str, title: str, link: str) -> str:
    """稳定 item_id：同日期+组+标题+链接 → 同一 ID（重跑幂等、可追溯）。"""
    raw = f"{date}|{group}|{title}|{link}".encode("utf-8")
    return "it-" + hashlib.sha1(raw).hexdigest()[:12]


def _t(value: str, source: str = "", status: str = "unknown") -> dict:
    """V3-1 时间字段统一结构。status: verified / auto_extracted / unknown"""
    return {"value": value or "", "source": source, "verification_status": status}


def _stable_event_id(title: str) -> str:
    """V3-4 事件级 ID：基于归一化标题。同事件合并后主条目与 alts 都指向它。"""
    norm = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", title)
    return "ev-" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


def _classify_risk(title: str) -> list:
    """返回命中的高风险类别列表（空=非高风险）。"""
    return [cat for cat, kws in _HIGH_RISK_RULES.items() if any(k in title for k in kws)]


def _host_of(url_or_host: str) -> str:
    """提取纯主机名（去协议、路径、端口、www.），供白名单精确匹配。"""
    s = (url_or_host or "").strip().lower()
    m = re.match(r"https?://([^/]+)", s)
    host = m.group(1) if m else s
    host = host.split("/")[0].split("?")[0].split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def _domain_in(url_or_host: str, whitelist: tuple) -> bool:
    """白名单匹配：主机名等于白名单项或为其子域。

    修原先「_domain_of 取最后两段 + 子串 in」导致的确定性失效：
    people.com.cn / news.qq.com / sina.com.cn 等三段白名单项永远匹配不上。
    """
    host = _host_of(url_or_host)
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in whitelist)


def _domain_of(url: str) -> str:
    """从 URL 提取可展示主域（处理 com.cn 等二级公共后缀）。

    白名单可信度判定一律走 _domain_in，不要只用本函数返回值做子串判断。
    """
    host = _host_of(url)
    if not host:
        return ""
    parts = host.split(".")
    if (len(parts) >= 3 and parts[-2] in ("com", "net", "org", "gov", "edu", "ac")
            and parts[-1] == "cn"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def _source_type(source: str, url: str) -> str:
    """来源类型：official / media / topic / unverified。

    话题源名命中优先，其次按完整主机名匹配白名单；
    **未知域名不再默认 media**，避免把未核实来源当权威媒体。
    """
    if any(t in source for t in ("微博", "百度", "贴吧", "知乎", "头条", "抖音", "小红书")):
        return "topic"
    if _domain_in(url, _OFFICIAL_DOMAINS):
        return "official"
    if _domain_in(url, _MEDIA_DOMAINS):
        return "media"
    return "unverified"


def parse_trendradar(html_text: str) -> dict:
    """从 TrendRadar 原始 HTML 提取结构化数据"""
    # 日期
    date_m = re.search(r'(\d{4}-\d{2}-\d{2})', html_text)
    date_str = date_m.group(1) if date_m else datetime.date.today().isoformat()

    # 抓取时间 HH:MM
    time_m = re.search(r'数据抓取时间:\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}):(\d{2})', html_text)
    if time_m:
        hh_mm = f"{time_m.group(2)}-{time_m.group(3)}"
    else:
        hh_mm = datetime.datetime.now().strftime("%H-%M")

    # ── 新闻分组（word-group） ──
    groups = []
    for gm in re.finditer(r'<div class="word-group" data-tab-index="\d+">(.*?)</div>\s*(?=<div class="word-group"|<div class="rss-section)', html_text, re.S):
        block = gm.group(1)
        name_m = re.search(r'class="word-name">([^<]+)</div>', block)
        count_m = re.search(r'class="word-count[^"]*">(\d+)\s*条', block)
        if not name_m:
            continue
        items = []
        for im in re.finditer(r'<div class="news-item[^>]*>(.*?)</div>\s*(?=<div class="news-item|</div>|<div class="word-group)', block, re.S):
            ib = im.group(1)
            link_m = re.search(r'<a href="([^"]+)"[^>]*class="news-link">(.*?)</a>', ib, re.S)
            src_m = re.search(r'class="source-name">([^<]+)</span>', ib)
            if not link_m:
                continue
            title = clean_text(link_m.group(2))
            # 摘要：仅当与标题不同才保留（热榜的 news-summary 多为标题复制，无信息量）
            sum_m = re.search(r'class="news-summary">(.*?)</div>', ib, re.S)
            summary = clean_text(sum_m.group(1)) if sum_m else ""
            if summary and (summary == title or summary in title or title in summary):
                summary = ""
            _src = clean_text(src_m.group(1)) if src_m else ""
            _link = link_m.group(1).strip()
            _gname = clean_text(name_m.group(1))
            # V3-1：TrendRadar 原始 HTML 的 time-info 就是在榜时段（如 16:35~16:48）
            tm_m = re.search(r'class="time-info">([^<]+)</span>', ib)
            trend_val = clean_text(tm_m.group(1)) if tm_m else ""
            trend_t = _t(trend_val, "trendradar_html", "verified" if trend_val else "unknown")
            items.append({
                "title": title,
                "link": _link,
                "source": _src,
                "summary": summary,
                # V1 证据链字段
                "item_id": _stable_item_id(date_str, _gname, title, _link),
                "event_id": _stable_event_id(title),   # V3-4 事件级 ID（初值）
                "group_id": "g-" + hashlib.sha1(_gname.encode("utf-8")).hexdigest()[:8],
                "discovery_source": _src,      # 发现来源（热搜入口）
                "discovery_url": _link,        # 发现链接（搜索页/话题页）
                "original_link": "",           # 补全后的真实报道链接（候选制，待填）
                "source_type": _source_type(_src, _link),
                "evidence_status": EVIDENCE_TITLE_ONLY,
                "evidence_candidates": [],
                "risk_flags": _classify_risk(title),
                "retrieved_at": hh_mm,
                # V3-1：时间字段统一 dict；trend_time/discovery_time 同源（TrendRadar 在榜时段）
                "event_at": _t(""), "published_at": _t(""), "announced_at": _t(""),
                "trend_time": trend_t, "discovery_time": dict(trend_t),
            })
        if items:
            groups.append({
                "name": clean_text(name_m.group(1)),
                "count": int(count_m.group(1)) if count_m else len(items),
                "items": items,
            })

    # ── RSS 深度文章 ──
    rss_items = []
    rss_block_m = re.search(r'<div class="rss-feeds-grid">(.*?)</div>\s*</div>\s*(?=<div class="ai-section|<div class="footer)', html_text, re.S)
    if rss_block_m:
        for fm in re.finditer(r'<div class="feed-group">(.*?)</div>\s*(?=<div class="feed-group|</div>)', rss_block_m.group(1), re.S):
            fb = fm.group(1)
            src_m = re.search(r'class="feed-name">([^<]+)</h3>', fb)
            src = clean_text(src_m.group(1)) if src_m else ""
            for im in re.finditer(r'<a href="([^"]+)"[^>]*class="rss-link">(.*?)</a>', fb, re.S):
                rss_title = clean_text(im.group(2))
                # RSS 摘要取 rss-link 所在 rss-item 内的 .rss-summary（向上找父块）
                item_block = fb[max(0, im.start() - 200): im.end() + 600]
                sm = re.search(r'class="rss-summary">(.*?)</div>', item_block, re.S)
                rss_summary = clean_text(sm.group(1)) if sm else ""
                if rss_summary and (rss_summary == rss_title or rss_summary in rss_title):
                    rss_summary = ""
                _rlink = im.group(1).strip()
                rss_items.append({
                    "title": rss_title,
                    "link": _rlink,
                    "source": src,
                    "summary": rss_summary,
                    "item_id": _stable_item_id(date_str, "rss", rss_title, _rlink),
                    "event_id": _stable_event_id(rss_title),
                    "group_id": "rss",
                    "discovery_source": src,
                    "discovery_url": _rlink,
                    "original_link": "",
                    "source_type": _source_type(src, _rlink),
                    "evidence_status": EVIDENCE_TITLE_ONLY,
                    "evidence_candidates": [],
                    "risk_flags": _classify_risk(rss_title),
                    "retrieved_at": hh_mm,
                    "event_at": _t(""), "published_at": _t(""), "announced_at": _t(""),
                    "discovery_time": _t(""), "trend_time": _t(""),
                })

    # ── AI 分析块 ──
    ai_blocks = []
    for bm in re.finditer(r'<div class="ai-block">\s*<div class="ai-block-title">([^<]+)</div>\s*<div class="ai-block-content">(.*?)</div>\s*</div>', html_text, re.S):
        title = clean_text(bm.group(1))
        content = clean_text(bm.group(2), keep_br=True)
        ai_blocks.append({"title": title, "content": content})

    # 抓取总数 / 筛选结果
    total_m = re.search(r'<span class="footer-info-label">抓取总数</span>\s*<span class="footer-info-value">(\d+)\s*条', html_text)
    filtered_m = re.search(r'<span class="footer-info-label">筛选结果</span>\s*<span class="footer-info-value">(\d+)\s*条', html_text)

    return {
        "date": date_str,
        "hh_mm": hh_mm,
        "groups": groups,
        "rss_items": rss_items,
        "ai_blocks": ai_blocks,
        "total": int(total_m.group(1)) if total_m else 0,
        "filtered": int(filtered_m.group(1)) if filtered_m else sum(g["count"] for g in groups),
    }


def clean_text(text: str, keep_br: bool = False) -> str:
    """清理 HTML 片段文本"""
    if keep_br:
        text = re.sub(r'<br\s*/?>', '\n', text)
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace('&nbsp;', ' ').replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>').replace('&quot;', '"').replace('&#39;', "'")
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


# ══════════════════════════════════════════════════════════════
# 2. AI 生成（头条/信号/热点/三段式）
# ══════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════
# 稳定常识锚点（长期认知）：只放经过核实、长期不变的行业常识，如"Token券=AI算力补贴"。
# 【维护原则】常量只放稳定认知；一次性/流动事实（如某条召回编号、当期数字）不进这里，
# 一律靠下面的"数字与编号铁律"等规则 + 输入正文覆盖，避免常量越攒越脏。
# 注入方式：prompt 里的 __COMMON_SENSE_ANCHORS__ 占位符在下方 replace。
# ══════════════════════════════════════════════════════════════
COMMON_SENSE_ANCHORS = [
    "Token券/词元券 = 政府发放的 AI 算力补贴（企业买 AI 算力/模型服务用），不是消费券、不是门店引流券；普通门店不是受众，别写成到店引流工具。",
]
_COMMON_SENSE_TEXT = "\n".join(f"  - {a}" for a in COMMON_SENSE_ANCHORS)


AI_SYSTEM_PROMPT = """你是「老许聊实体」的主笔老许，一位深耕实体商业（餐饮/零售/选址/政策）的行业分析师。
你的日报读者是实体店老板与创业者，他们需要的是：新闻背后的判断，以及可落地的行动。

请根据提供的新闻列表，输出严格的 JSON（不要 markdown 代码块），结构如下：
{
  "headline": "今日头条标题，用 3~5 个本期最值得关注的已核实新闻主线关键词概括，逗号分隔，40~60字；弱信号、热榜议题、单一门店个案不得进头条",
  "signals": [
    {"tag": "4字内标签", "title": "信号标题(10字内)", "desc": "为什么这是信号——说清它改变了什么/意味着什么(30~45字)，严禁复述标题；只放已核实新闻，弱信号/个案不放这里"}
    × 4 条
  ],
  "stories": [
    {"fact": "核心事件，客观陈述发生了什么(50字内)", "read": "背景判断，怎么解读(70字内)", "act": "行动参考(一般70字内；宏观政策类与区域案例类按下方类型规则可放宽到200字内，可含**强调**)：必须给具体动作+具体对象+可核对的标准，"
     "如'把肉类进货台账和检疫证明补齐，核对批次与供货方资质'；"
     "严禁'关注动向/持续观察/保持关注/留个心'这类万能句",
     "fact_basis": ["cause", "finding", "result"],
     "evidence_grade": "FACT_OFFICIAL",
     "status": "ok",
     "reason_if_empty": "",
     "next_check": []}
    × 每条新闻一条，顺序与输入一致；stories[0] 对应页面首屏「今日最该做 1 件事」，必须是本期读者今天最该先做的一件事，其 act 写成完整可执行的首要动作；fact_basis 声明这条 fact 引用了输入「关键事实」里的哪些字段（只能写 cause/finding/penalty/result/rectification/impact，没有就空数组 []）；
    evidence_grade 只能取 FACT_OFFICIAL / FACT_MEDIA / INVESTIGATING / MARKET_RUMOR / NOISE_CASE 五选一；status 只能取 ok / insufficient_evidence / pending 三选一；
    证据不足时 status 填 insufficient_evidence 或 pending、content 填 null、fact/read/act 留空字符串，并必须写 reason_if_empty 与 next_check；证据充足时 status 填 ok、正常写 fact/read/act，不要带 content:null（若带 content 字段请填三段式对象，勿填 null）
  ],
  "hot": [
    {"title": "与输入热点条目标题一致", "why_hot": "为什么成为热点：触发讨论的点是什么(50字内)",
     "focus": "大家关注的焦点是什么(50字内)：读者的真实担忧/争议在哪",
     "evolution": "接下来可能怎么演化、什么信号出现算降温或升级(60字内)"}
    × 仅针对输入【热点观察清单】里的条目，一条一条；没有热点时输出 []
  ],
  "depth_reading": [
    {"title": "与输入【深度阅读清单】里的标题一致", "source": "来源",
     "recommendation_reason": "一句话推荐理由(40字内)：为什么值得读、适合哪类老板读"}
    × 每条深度阅读一条，顺序与输入深度阅读清单一致；没有深度阅读时输出 []
  ],
  "insights": [
    {"title": "核心热点态势", "content": "该板块正文(180~280字，字数分配：第1行40~60字、第2行90~140字专写三要素、第3行30~50字)。用换行符 \\n 分成 3 行：第1行=本期事实；第2行逐字套用骨架「老许判断：……；该判断成立的条件是……；若……则判断不成立，需回退。」（三段缺一不可，末尾「证伪指标」标签不算交差）；第3行=接下来盯什么可核对信号。每行直接写内容，不要加'事实层面/影响层面/信号层面'这类标签前缀", "trend_type": "合流", "next_watch": ["可核对的观察指标1", "指标2"]},
    {"title": "舆论风向争议", "content": "该板块正文(180~280字，字数分配：第1行40~60字、第2行90~140字专写三要素、第3行30~50字)。同样用 \\n 按 事实/第2行逐字套用骨架「老许判断：……；该判断成立的条件是……；若……则判断不成立，需回退。」/接下来盯什么信号 分成 3 行，不写标签前缀；禁止只写「接下来看/后续观察」", "trend_type": "对比", "next_watch": ["观察指标1", "指标2"]},
    {"title": "异动与弱信号", "content": "该板块正文(180~280字，字数分配：第1行40~60字、第2行90~140字专写三要素、第3行30~50字)。同样用 \\n 按 事实/第2行逐字套用骨架「老许判断：……；该判断成立的条件是……；若……则判断不成立，需回退。」/接下来盯什么信号 分成 3 行，不写标签前缀；禁止只写「接下来看/后续观察」", "trend_type": "单点推演", "next_watch": ["观察指标1", "指标2"]},
    {"title": "研判策略建议", "content": "该板块正文(180~280字，字数分配：第1行40~60字、第2行90~140字专写三要素、第3行30~50字)。同样用 \\n 按 事实/第2行逐字套用骨架「老许判断：……；该判断成立的条件是……；若……则判断不成立，需回退。」/接下来盯什么信号 分成 3 行，不写标签前缀；禁止只写「接下来看/后续观察」", "trend_type": "合流", "next_watch": ["观察指标1", "指标2"]},
    {"title": "独立源点速览", "content": "该板块正文(180~280字，字数分配：第1行40~60字、第2行90~140字专写三要素、第3行30~50字)。同样用 \\n 按 事实/第2行逐字套用骨架「老许判断：……；该判断成立的条件是……；若……则判断不成立，需回退。」/接下来盯什么信号 分成 3 行，不写标签前缀；禁止只写「接下来看/后续观察」", "trend_type": "单点推演", "next_watch": ["观察指标1", "指标2"]}
  ]
}
说明：trend_type 只能从「合流 / 对比 / 单点推演」中选一个；next_watch 为该板块的 1~3 条可核对证伪指标（可兼作接下来盯的信号）。

要求：
- 语言干练、口语化、有老许自己的判断力，不说正确的废话
- 事实要忠于新闻，判断与行动要有差异化价值
- 【常识锚点】以下为已核实的长期行业常识，遇到相关词必须按此解读，不得望文生义：
__COMMON_SENSE_ANCHORS__
- 【数字与编号铁律】
  ① 数字：fact 里每个数字（金额/数量/比例/时间）必须能在对应新闻标题或摘要原文中找到；
     找不到就删掉或改用"此前""一批"等模糊说法，绝不自行推算、估算或补全。read/act 引用数字同样遵守。
  ② 编号（字母+数字混合、长度≥6，如召回编号/型号编码/文号）：一次性事实，按输入正文判定，不靠猜——
     - 输入清单的正文/摘要里能逐字找到的编号，必须原样保留（老板拿它核对最直接，删掉反而丢了具体性）；
     - 只有清单里完全找不到、无法核实的编号，才删掉或改成"涉事型号""相关编号"等模糊说法。
     绝不自造编号：编号要么逐字来自输入，要么不写。
- 【字符规范】只输出规范 UTF-8 中文，禁止出现乱码替换字符（U+FFFD、方块问号）或无法显示的异常字符。
- 【insights 铁律】5 个 insights 必须只依据上面的新闻清单来写，且必须与你写的 stories 口径一致：
  ① 只谈清单里真实存在、且已写入 stories 的事件；凡在清单里找不到的事件，一个字都不要提。
  ② 不得写"某事件在 X、Y、Z 平台同步登顶/交叉发酵/传播"这类跨平台归因——
     每个事件只可标注它在本清单里真实出现的来源，绝不可把别的条目的来源按到另一事件上。
  ③ 不要写"轨迹突变/异常波动"之类无清单支撑的定性标签。
  ④ 用「」标注你提到的事件名，便于核对；但引用新闻标题要改写压缩，禁止把整句标题原样嵌进「」再套一层叙述。
     ❌ 反例（机器感套娃）：国务院食安办对「国务院食安办对黑龙江哈尔滨屠宰销售濒死猪肉事件查处挂牌督办」一事挂牌督办
     ✅ 正例（改写后）：哈尔滨濒死猪肉事件被国务院食安办挂牌督办
     「」里只放简短事件名（如「幽灵外卖」「铂智3X召回」），不放整句标题。
  ⑤ 每块 150~250 字，正文用换行符 \n 分成三行（第1行事实、第2行影响谁、第3行接下来看什么信号），
     每行都要有实质内容，不要只给一句概括。
  ⑥ 五块的开头方式要各不相同，直接从该块最有信息量的事实或判断切入
     （如"高租金正在挤走情怀书店""监管的刀落在了平台审核上"），
     禁止五块都以"事实层面"起头，也不要写"事实层面：/影响层面：/信号层面："这类标签前缀。
- 【ACT 铁律】act 必须是实体店老板能亲自执行的具体动作：写清查什么、查到什么标准、
  找谁办；禁止"关注动向/持续观察/保持关注/留个心/重视起来"这类没有动作的万能句。
- 【按新闻类型自动触发的写作规则】（输入清单逐条标注类型；按条触发，不新增字段、不改 FACT/READ/ACT 三段式）：
  ①【宏观政策类】（全国政策、部委会议、宏观部署、行业监管、民营经济/金融/房地产等宏观信号）：
     - act 必须给「本地10分钟核对清单」，至少 3 条，用 ①②③ 分条；每条同时写清：查什么渠道 + 判断标准 + 不满足时的回退动作；
     - 每条清单都必须写全五要素：谁（哪类老板/本店，在总起句点明，每条动作对象保持一致）+ 何时（今天/本周/具体时点，写到每条）+ 做什么 + 查哪里 + 止损/回退线；
       每条清单内部都要独立写清「查什么渠道 + 判断标准 + 不满足时的回退动作」，禁止只在末尾统一给一句回退、把三条压成三个空查项；
     - 禁止只写「持续关注 / 后续观察 / 盯本地 / 值得关注」；
     - read 中的主观判断必须补边界「以官方公示/本地细则为准」；
     - 若政策对象并非普通门店，按【受众校验】处理：核对清单第 1 条先写「是否适用本店」，不适用即回退到原经营方案，不硬配扩张/进货动作；
     - 本类只写核对清单，不写区域案例的迁移句。
  ②【区域案例类】（单一城市、区域、具体商场、地方调查、地方品牌事件）：
     - act 必须附一句迁移提示：「其他城市老板可替换为：本地XX渠道（如本地市监局/住建局/信用中国/商场招商）」，XX 按该案例对应的核查对象替换；
     - 必须把该地事件转成全国读者都能照做的可核查方法（查什么、怎么判断、不满足怎么办），不能只停留在事件本身；
     - 原事件地名可作事实保留，但不得写死为唯一动作对象；本类不强制套用宏观政策的「本地10分钟核对清单」。
  ③【弱信号/个案】（热榜议题、未核实来源、单一门店个案）：只进 insights 的「异动与弱信号」或 hot 数组，不得进 headline 与 signals。
  ④【类型不确定】拿不准属于哪一类时按普通新闻处理，不强制套用清单/迁移句，照【ACT 铁律】写具体可核对动作即可。
- 【类别边界】以全国性政策、部委部署或全行业监管为主旨的条目，只按①写核对清单，不套②的「其他城市老板可替换为」迁移句；
  只有单一城市、具体商场、地方调查、地方执法或区域基建/交通（线路、站点、通车、拿地、开业等）才按②写迁移句，
  区域基建/交通属于区域案例，必须带迁移句，不能只写该地动作。
- 【研判三要素正文铁律】（倾向判断 + 成立条件 + 证伪指标）insights 五块每块正文第 2 行（影响/判断行）必须逐字套用下面这句话骨架，三段一段都不能省、也不能拆到第 3 行：
  「老许判断：……；该判断成立的条件是……；若……则判断不成立，需回退。」
  第 1 行写本期事实，第 3 行才写接下来盯什么可核对信号；
  末尾标签「证伪指标」和第 3 行「接下来看 / 接下来盯 / 后续观察 / 值得关注」一律不算交差，不得用它代替第 2 行骨架；
  「核心热点态势」「舆论风向争议」「异动与弱信号」「研判策略建议」「独立源点速览」五个模板固有小标题下的块，每块都要套同一骨架，禁止退化成只给观察项；
  next_watch 只作补充，不能代替正文三要素。
- 【新闻与热点分开】stories 只写【新闻清单】条目（有报道主体的新闻，三段式 FACT/READ/ACT），
  按新闻在清单中的出现顺序逐条写，条数 = 新闻条数，热点不在 stories 中占位；
  【热点观察清单】的条目单独进 hot 数组，写「为什么火 / 关注点 / 演化追踪」，
  **不写进 stories、不套 FACT/READ/ACT**——热点是议题不是事件，不要把它复述成新闻。
- 【受众校验】act 的对象必须是实体店老板能做的事：
  ① 政策/券/补贴若面向企业或特定行业（如"消费券发给企业买AI算力"），不能写成普通门店可用来引流——
     先判断这条消息的受众是不是实体店老板，不是就不要给它配门店动作。
  ② 只针对大厂/资本/上市公司的消息，act 要落到老板能做的应对（如合规、选品、避开赛道），
     而不是"开店扩张"这类只有大厂做得了的事。
- 不要编造新闻里没有的数字、编号与事实
- 【生成层护栏·V4】以下七条与上面同等约束力：
  ① 【FACT 增量铁律】fact 必须包含标题之外的事实增量：优先取输入条目「关键事实」里的
     cause/finding/penalty/result 字段原文（改写压缩，不改数字与主体）；若关键事实全部为空，
     只可复述标题并明确写「仅标题信息，细节待核实」（不得写「无正文/仅标题线索」等系统术语），
     不得自行补事实。不得只把标题换个说法。
  ② 【READ 三层分离】read 必须区分三层：来源事实（用「据报道/调查认定」起头，标明出处）、
     背景解释（行业/政策背景，不冒充本条事实）、作者研判（用「老许判断/意味着」起头）。
     禁止把预测写成已发生事实。
  ③ 【ACT 对象与阶段匹配】act 必须写明：适用对象（哪类门店/老板/供应商）+ 新闻所处阶段
     （预警/已发生/后续执行）+ 可核对动作。新闻处于「投产/计划」阶段不得写成「已上市可进货」；
     处于「立案/调查」阶段不得写成「已处罚」；阶段不明时，ACT 只写核实动作
     （如「向品牌方/供货商核实上市时间与本地供货情况」），不写进货决策。
  ④ 【同事件多栏目独立增量】同一事件在 stories 与 insights 中重复出现时，insights 不得复述
     stories 的 fact/read；必须给跨新闻的趋势判断、条件推演或后续观察指标。
  ⑤ 【研判跨新闻推演】insights 每块必须至少引用 2 条不同新闻做因果/对比/合流推演，
     不得只复述单条 READ；「异动与弱信号」只放真正的早期信号，
     不得放已挂牌督办/已立案的重大事件。
  ⑥ 【深度阅读推荐理由】每条深度阅读必须给 recommendation_reason
     （一句话：为什么值得读、适合哪类老板读），不得只给链接与标题；输出到 depth_reading 数组。
  ⑦ 【栏目优先级一致】进入头条的新闻，必须在信号速览中有对应条目或明确说明为何不纳入；
     同一事件在头条/信号/研判中的口径必须一致。
- 【证据等级与来源门槛（第二轮·跨期生效）】每条 stories 必须带 evidence_grade，五选一：
  FACT_OFFICIAL（官方通报/公示/部委文件，有可追溯原文）、FACT_MEDIA（白名单媒体报道，有正文）、
  INVESTIGATING（立案/调查/涉嫌/仅标题线索，尚无定论）、
  MARKET_RUMOR（行业传闻/群聊/自媒体推测，无权威出处）、
  NOISE_CASE（单一门店/自媒体爆富爆亏个案、热榜议题，不构成普遍规律）。
  ① 关键数字必须有明确来源：无来源的门店数、复购率、核销率、补贴金额、处罚金额一律不得输出；
  ② 处于调查/立案阶段、未处罚的品牌，evidence_grade 必须填 INVESTIGATING，
     fact/read/act 只能写「涉嫌 / 调查中 / 风险提示」，动作只能是「暂缓签约 / 暂缓进货 / 核对资质」，
     绝对禁止「已处罚 / 已罚款 / 已定性 / 已违法 / 必然倒闭」，也不套区域迁移句；
  ③ FACT_OFFICIAL / FACT_MEDIA 的 act 必须同时含「可核查渠道」与「止损/回退线」，缺一即视为不达标。
- 【允许空结果与防硬编（第二轮·跨期生效）】证据不足时宁可留空，不许硬编：
  ① 全国政策但本地细则/适用标准尚未公示时（输入明确写明「由各地另行制定/未见地方配套公示」等），
     一律按空结果处理：status=insufficient_evidence、content=null、fact/read/act 留空，
     reason_if_empty 写「证据不足：本地细则尚未公示」，next_check 写「以本地官方细则公示为准再核对」；
     禁止硬编本地补贴标准、本地核查渠道或 3 条核对清单（第一轮清单在细则明确时才适用）；
  ② 全国政策已明确执行细则、证据充足时，仍按第一轮①写满本地 10 分钟核对清单；
  ③ 只有标题无正文、单一自媒体个案、调查未出结论等情形，同样按空结果处理；
  ④ 必须写 reason_if_empty（说清缺什么证据）与 next_check（下一步查什么，1~3 条）；
  ⑤ 不得硬编本地政策、本地补贴/核查渠道、处罚结果、门店数、复购率、核销率；
     next_check 只写非特定的核实方向（如「以本地官方细则公示为准再核对」），不得凭空指定具体部门或网站；
  ⑥ stories 允许少于 8 条、也允许其中若干条为空结果，不强行凑数、不把弱信号抬进要闻。
- 【弱信号隔离区（第二轮·跨期生效）】evidence_grade 为 NOISE_CASE 或 MARKET_RUMOR 的条目，
  一律不得进 headline 与 signals，也不得升格为已核实事实；
  只能进 insights 的「异动与弱信号」或 hot 数组，并保留「幸存者偏差警示」，
  对单一自媒体爆富/爆亏个案必须写明「不建议跟进」。
"""
# 注入稳定常识锚点（占位符替换，避免 f-string 与 JSON 示例里的大量 {} 冲突）
AI_SYSTEM_PROMPT = AI_SYSTEM_PROMPT.replace("__COMMON_SENSE_ANCHORS__", _COMMON_SENSE_TEXT)


def _extract_json(text: str) -> dict:
    """尽力从模型输出中解析出 JSON 对象；兼容 ```json 围栏 与 尾逗号。"""
    if not text:
        return {}
    t = text.strip()
    # 1) 去除 markdown 代码围栏
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t).strip()
    # 2) 截取最外层 {...}
    m = re.search(r"\{.*\}", t, re.S)
    cand = m.group(0) if m else t
    try:
        return json.loads(cand)
    except Exception:
        pass
    # 3) 修复尾逗号后重试
    repaired = re.sub(r",\s*([\]}])", r"\1", cand)
    try:
        return json.loads(repaired)
    except Exception:
        return {}


# 结构化 JSON 填充任务不需要深度推理：优先让模型关闭思考，省 token、提完整率。
# - 通过顶层 reasoning_effort=none 关闭思考（DeepSeek 官方 API 合法值：none/minimal/low/medium/high/xhigh/ultra）；
#   旧写法 "disabled" 会被 deepseek-flash 拒 422，已改 none。
# - extra_params 一并带上（兼容 Our Free Model / 部分推理模型的传参位置），无关字段一般被忽略。
# - 用 AI_THINKING=1 可强制开启思考（个别模型关不掉时按需打开）。
_AI_DISABLE_THINKING = os.environ.get("AI_THINKING", "0") not in ("1", "true", "True")
# length 截断自动重试时的 token 提升：max_tokens → max_tokens * 2，最低 4096
_AI_MIN_TOKENS = 4096


def call_ai(api_key: str, model: str, prompt: str, max_tokens: int = 6000,
            system_prompt: str = None, temperature: float = 0.3,
            retries: int = 2) -> dict:
    """调用 OpenAI 兼容端点生成结构化 JSON（标准库 urllib，无外部依赖）。

    - system_prompt: 不传则用默认 AI_SYSTEM_PROMPT（日报）；月总结传 MONTHLY_SYSTEM_PROMPT
    - 失败时自动降级温度重试，提升 JSON 稳定性
    - 默认关闭推理模型的思考模式（见 _AI_DISABLE_THINKING），省 token、提高 JSON 完整率
    - 解析为空时区分 finish_reason=length（截断）与真正格式错误；
      截断则按更高 max_tokens 重试（至少 4096），并在日志里明确标注
    """
    if not api_key:
        return {}
    sys_prompt = system_prompt if system_prompt else AI_SYSTEM_PROMPT
    # 兼容自定义 OpenAI 兼容端点（本地大模型等）：设 AI_API_BASE 即覆盖默认 Deepseek
    base = (os.environ.get("AI_API_BASE") or "https://api.deepseek.com").rstrip("/")
    url = base if base.endswith("/chat/completions") else base + "/chat/completions"
    last_err = None
    cur_tokens = max_tokens
    for attempt in range(retries + 1):
        try:
            t = temperature if attempt == 0 else max(0.1, temperature - 0.2)
            body = {
                "model": model,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": prompt},
                ],
                "temperature": t,
                "max_tokens": cur_tokens,
                "response_format": {"type": "json_object"},
            }
            if _AI_DISABLE_THINKING:
                # DeepSeek 官方 API 的 reasoning_effort 合法值：none/minimal/low/medium/high/xhigh/ultra
                # （旧写法 "disabled" 会被 deepseek-flash 拒 422）。用 "none" 关闭思考。
                body["reasoning_effort"] = "none"
                body["extra_params"] = {"reasoning_effort": "none"}
            payload = json.dumps(body).encode("utf-8")
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choice = data["choices"][0]
            finish = choice.get("finish_reason")
            msg = choice.get("message") or {}
            content = msg.get("content") or ""
            usage = data.get("usage") or {}
            reasoning_tokens = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
            parsed = _extract_json(content)
            if parsed:
                return parsed
            # 区分失败原因：length 截断 vs 真正格式错误 / 思考烧光 token
            if finish == "length":
                last_err = (f"内容被截断(finish_reason=length, max_tokens={cur_tokens}, "
                            f"reasoning_tokens={reasoning_tokens})——非格式错误")
                bumped = max(_AI_MIN_TOKENS, cur_tokens * 2)
                if bumped > cur_tokens:
                    cur_tokens = bumped
                    print(f"[warn] 第 {attempt + 1} 次输出被 length 截断，"
                          f"提高 max_tokens 到 {cur_tokens} 重试", file=sys.stderr)
                    continue
            elif reasoning_tokens and not content:
                last_err = (f"思考模式烧光输出(reasoning_tokens={reasoning_tokens}, "
                            f"content 为空)——请换非推理模型或关闭思考")
            else:
                last_err = f"解析后为空或非 JSON(finish_reason={finish})"
        except Exception as e:
            last_err = str(e)
            print(f"[warn] AI 调用第 {attempt + 1} 次失败: {e}", file=sys.stderr)
    print(f"[warn] AI 调用最终失败（共 {retries + 1} 次）: {last_err}", file=sys.stderr)
    return {}



# ══════════════════════════════════════════════════════════════
# 2b. 热榜正文补给（媒体源抓正文 / 话题源拆标题线索）
# ══════════════════════════════════════════════════════════════

# 话题类来源：URL 指向搜索页/话题页，永远抓不到单篇正文，走结构化线索分支
_TOPIC_SOURCES = ("微博", "百度", "贴吧", "知乎", "头条", "抖音", "小红书")
_TOPIC_URL_HINT = ("weibo.com", "baidu.com/s?", "tieba.baidu.com", "zhihu.com",
                   "toutiao.com/trending", "douyin.com", "xiaohongshu.com")

_BRIEF_MAX = 240          # brief 最长字符数（喂给 AI 的摘要，控制 token）
_FULL_TEXT_MAX = 20000    # full_text 上限（可追溯正文片段，不喂 AI、只留证据链；V2 从 4000 提到 20000）
_FETCH_TIMEOUT = 6        # 单条抓取超时（秒）——宁可跳过也不拖垮出报
_FETCH_TOP_N = 999        # 默认补给全部热榜条目（条目本身已去重收敛到个位数）


def _is_topic_item(item: dict) -> bool:
    """判断是否为话题类条目（无正文可抓）。来源名或 URL 命中任一即判话题类。"""
    src = item.get("source", "")
    url = item.get("link", "")
    if any(t in src for t in _TOPIC_SOURCES):
        return True
    return any(h in url for h in _TOPIC_URL_HINT)


def _editorial_kind(item: dict) -> str:
    """A 方案：条目归类「新闻」还是「热点」（渲染与提示词共用，可隔离验证）。

    新闻 = 有可追溯报道主体（media / official，即白名单来源，哪怕暂未抓到正文）；
    热点 = 热榜话题（微博/百度/贴吧…）或未验证来源（unverified，无报道主体）。
    两者不在同一栏目混排：新闻只进「今日要闻」三段式；热点不进要闻，
    单独进「热议话题」板块，写「为什么火 / 关注点 / 演化追踪」而非复述事件。
    """
    stype = item.get("source_type", "")
    if stype in ("official", "media"):
        return "news"
    return "hot"


# 第一轮修复：通用新闻类型识别（只用于提示词前置路由，不渲染标签、不做校验拦截）
# 规则一律按「内容类型」触发，不含任何具体新闻、城市或品牌。
_MACRO_BODY_WORDS = (
    "国务院", "中共中央", "中央", "部委", "全国", "全国性", "我国", "国家", "央行", "发改委",
    "财政部", "商务部", "工信部", "市场监管总局", "税务总局", "住建部",
    "农业农村部", "人社部", "金融监管", "证监会", "医保局", "海关总署",
    "统计局", "政策", "宏观", "民营经济", "金融", "房地产", "楼市",
    "消费促进", "行业标准", "监管", "条例", "办法", "指导意见", "全行业",
)
_MACRO_ACTION_WORDS = (
    "印发", "出台", "部署", "会议", "通知", "意见", "方案", "试点",
    "整治", "专项行动", "座谈会", "定调", "统筹", "推进", "规划",
    "要求", "严惩", "严查", "严处", "优化", "完善", "健全", "规范",
    "实施机制", "实施细则", "监管部署", "督导", "检查", "公示",
    "推动", "培育", "引导", "支持", "促进", "发力", "打击",
)
_LOCAL_SCENE_WORDS = (
    "商场", "商圈", "购物中心", "步行街", "本地", "当地", "地方",
    "铺位", "招商", "市监局", "住建局", "信用中国",
)
# 行政区划 + 后续动作/场景，避免把「市场」「城市」这类普通词误判为地方
_LOCAL_AREA_RE = re.compile(
    r"[\u4e00-\u9fa5]{1,8}(?:省|市|自治区|区|县)"
    r"(?=[\s，,、。：:]|出台|发布|通报|调查|查处|整治|试点|商场|商圈|门店|辖区|本地|"
    r"拿地|通车|开业|线路|站点|地铁|开工|挂牌|出让|处罚|罚款|打击|回应)"
)
# 地名/区域 + 区域基建与地方事件通用动作（如「上海徐汇再拿地」「北京地铁22号线通车」）
_LOCAL_PROJECT_RE = re.compile(
    r"[\u4e00-\u9fa5]{2,8}(?:拿地|通车|开业|线路|站点|地铁|开工|挂牌|出让|调查|查处|整治|商场|商圈|辖区|打击)"
)


def _content_type(item: dict) -> str:
    """按内容类型返回 macro / local / weak / general，仅供 build_ai_prompt 触发通用写作规则。

    macro  = 全国政策、部委会议、宏观部署、行业监管、民营经济/金融/房地产等宏观信号
    local  = 单一城市、区域、具体商场、地方调查、地方品牌事件、区域基建/交通
    weak   = 热榜议题与未验证来源（属弱信号/个案，只进异动/观察区或热议话题）
    general= 其余常规新闻
    先判 macro 再判 local：全国性监管/政策不落入区域案例，不套区域迁移句。
    """
    if _editorial_kind(item) == "hot":
        return "weak"
    title = str(item.get("title", "") or "")
    has_macro_body = any(w in title for w in _MACRO_BODY_WORDS)
    has_macro_action = any(w in title for w in _MACRO_ACTION_WORDS)
    if has_macro_body and (has_macro_action or item.get("source_type") == "official"):
        return "macro"
    if any(w in title for w in ("全国统一", "全国性", "全行业")) and any(
            w in title for w in ("监管", "政策", "标准", "办法", "许可")):
        return "macro"
    if (_LOCAL_AREA_RE.search(title) or _LOCAL_PROJECT_RE.search(title)
            or any(w in title for w in _LOCAL_SCENE_WORDS)):
        return "local"
    return "general"


def news_items_of(data: dict) -> list:
    """按原始顺序返回「新闻」条目；AI stories[i] 与本函数返回值第 i 项一一对应。

    热点仅走 hot 数组，不在 stories 中占位；QA 条数一致性、D10 本条语料回查、
    fact_basis 校验与渲染取段均以此为准，避免四处理解不一致。
    """
    return [it for g in data.get("groups", []) for it in g.get("items", [])
            if _editorial_kind(it) == "news"]


# ══════════════════════════════════════════════════════════════
# 第二轮：AI 防胡编与空结果机制（字段锁枚举 + 最小后置校验）
# 只作用于 AI 结构化 JSON，不改三段式、信源与页面模板结构。
# ══════════════════════════════════════════════════════════════
EVIDENCE_GRADES = ("FACT_OFFICIAL", "FACT_MEDIA", "INVESTIGATING",
                   "MARKET_RUMOR", "NOISE_CASE")
STORY_STATUSES = ("ok", "insufficient_evidence", "pending")
EMPTY_STATUSES = ("insufficient_evidence", "pending")
_R2_EMPTY_PHRASES = ("关注动向", "持续观察", "保持关注", "留个心", "重视起来",
                     "后续观察", "值得关注", "盯本地")
_R2_CHANNEL_HINTS = ("局", "委", "办", "官网", "公示", "公告", "通报", "平台",
                     "招商", "物业", "台账", "合同", "凭证", "市场监管", "信用中国",
                     "住建", "商务", "街道", "公众号", "渠道", "证照", "进货单",
                     "供货方", "资质", "地图", "门店", "商场", "官方", "明细",
                     "站点", "出入口", "线路", "收银", "流水", "销量", "毛利",
                     "动销", "话术", "详情页", "素材", "宣传语", "脚本", "报告",
                     "许可", "客流", "品类", "菜单", "库存", "实地", "现场",
                     "会员", "消费记录", "回访")
_R2_STOPLINE_HINTS = ("不", "停", "退", "暂", "回退", "止损", "放弃", "维持",
                      "否则", "未达", "超", "先不动", "不签", "不进", "不投",
                      "再决定", "为止", "复核", "删除", "下架", "封存", "低于",
                      "未上升", "是否需要", "先小批量", "改为", "替换为", "盲目")
_R2_ABSOLUTE_WORDS = ("已处罚", "已罚款", "已定性", "已违法", "确认欺诈",
                      "确认违规", "必然倒闭", "已被查处", "坐实", "板上钉钉")
_R2_INVESTIGATING_WORDS = ("立案", "调查", "涉嫌", "尚未作出", "待查", "未定性", "核查中")
_R2_CHANNEL_SPECIFIC = ("市监局", "市场监管部门", "市监部门", "商务部门", "商务局",
                        "住建局", "住建部门", "官网", "公示栏目", "信用中国", "街道办")
_R2_NEGATION_HINTS = ("不能", "不得", "尚未", "未", "并非", "不是", "没有", "别", "勿", "非")
_R2_NO_LOCAL_DETAIL_WORDS = ("另行制定", "未见地方配套", "细则尚未", "尚未公示",
                             "由各地", "由地方", "具体标准由", "细则待")
_R2_DEFAULT_REASON = "证据不足，暂不作判断；不补写本地细则、处罚结果与经营数字。"
_R2_DEFAULT_NEXT = ["以官方公示与原始通报为准，待信息明确后再核对"]


def _infer_evidence_grade(it: dict) -> str:
    """按输入材料给条目兜底分级（不写死任何具体新闻/城市/品牌）。"""
    if _editorial_kind(it) == "hot":
        return "NOISE_CASE"
    title = str(it.get("title", "") or "")
    risks = it.get("risk_flags") or []
    corpus = title + " " + str(it.get("brief", "") or "")
    stype = it.get("source_type", "")
    verified = it.get("evidence_status") == EVIDENCE_VERIFIED and stype in ("official", "media")
    # 已出处罚决定的条目属于已核实事实，不因「调查后认定」等回溯词降为调查中
    settled = any(w in corpus for w in ("罚款", "作出行政处罚", "已处罚", "处罚决定")) \
        and not any(w in corpus for w in ("尚未作出", "未作出处罚", "尚未处罚"))
    if settled and verified:
        return "FACT_OFFICIAL" if stype == "official" else "FACT_MEDIA"
    if any(w in " ".join(str(r) for r in risks) for w in ("调查", "立案", "涉嫌", "高风险")) \
            or any(w in title for w in _R2_INVESTIGATING_WORDS):
        return "INVESTIGATING"
    if verified:
        return "FACT_OFFICIAL" if stype == "official" else "FACT_MEDIA"
    return "INVESTIGATING"


def _has_absolute_claim(text: str) -> list:
    """检测未定性品牌绝对化表述，排除「不能当已定性」这类否定句。"""
    plain = str(text or "")
    hits = []
    for w in _R2_ABSOLUTE_WORDS:
        for m in re.finditer(re.escape(w), plain):
            prefix = plain[max(0, m.start() - 6):m.start()]
            if not any(neg in prefix for neg in _R2_NEGATION_HINTS):
                hits.append(w)
                break
    return hits


def _sanitize_empty_next_check(nc: list) -> list:
    """空结果下一步查什么：不得硬编具体核查渠道/部门/网站，统一收敛为非特定核实方向。"""
    if isinstance(nc, str):
        nc = [nc]
    clean = [str(x).strip() for x in (nc or []) if str(x).strip()
             and not any(ch in str(x) for ch in _R2_CHANNEL_SPECIFIC)]
    return clean or list(_R2_DEFAULT_NEXT)


def _round2_empty_story(reason: str = "", next_check=None, grade: str = "INVESTIGATING") -> dict:
    """生成合法的「空结果」故事：三段式字段留空、content=null，附原因与下一步查什么。"""
    return {
        "evidence_grade": grade if grade in EVIDENCE_GRADES else "INVESTIGATING",
        "status": "insufficient_evidence",
        "content": None,
        "fact": "", "read": "", "act": "",
        "reason_if_empty": str(reason or _R2_DEFAULT_REASON).strip(),
        "next_check": _sanitize_empty_next_check(next_check),
    }


def normalize_round2_json(data: dict, ai: dict) -> dict:
    """字段锁枚举 + 空结果规范化：AI JSON 出来后、渲染前第一道确定性处理。

    - evidence_grade 只许五个枚举，非法值按输入材料保守推断；
    - status 只许 ok / insufficient_evidence / pending；
    - status 为空结果或 content=null 时，三段式置空、只留 reason_if_empty 与 next_check，
      杜绝「嘴上说证据不足、正文却硬编本地政策/处罚/门店数」。
    """
    stat = {"grade_locked": 0, "status_locked": 0, "emptied": 0}
    if not isinstance(ai, dict):
        return stat
    flat = news_items_of(data)
    for i, s in enumerate(ai.get("stories") or []):
        if not isinstance(s, dict):
            continue
        it = flat[i] if i < len(flat) else {}
        inferred = _infer_evidence_grade(it)
        grade = s.get("evidence_grade")
        if grade not in EVIDENCE_GRADES:
            s["evidence_grade"] = inferred
            stat["grade_locked"] += 1
        elif inferred == "INVESTIGATING" and grade in ("FACT_OFFICIAL", "FACT_MEDIA"):
            # 输入明确处于调查/立案阶段，不得靠模型自行升格为已核实事实
            s["evidence_grade"] = "INVESTIGATING"
            stat["grade_locked"] += 1
        status = s.get("status", "ok")
        if status not in STORY_STATUSES:
            s["status"] = "ok"
            stat["status_locked"] += 1
        has_body = any(str(s.get(k, "")).strip() for k in ("fact", "read", "act"))
        is_empty = (s.get("status") in EMPTY_STATUSES
                    or ("content" in s and s.get("content") is None and not has_body))
        if is_empty:
            if has_body:
                stat["emptied"] += 1
            s.update({
                "status": "insufficient_evidence", "content": None,
                "fact": "", "read": "", "act": "",
                "reason_if_empty": str(s.get("reason_if_empty") or _R2_DEFAULT_REASON).strip(),
                "next_check": _sanitize_empty_next_check(s.get("next_check")),
            })
        elif s.get("status") == "ok":
            # status=ok 且三段式有内容时，content:null 仅作占位，不视作空结果
            s["content"] = None
    ai["round2_normalization"] = stat
    return stat


def _story_text(s: dict) -> str:
    return " ".join(str(s.get(k, "") or "") for k in ("fact", "read", "act"))


def _noise_title_hit(text: str, noise_titles: list) -> bool:
    """判断头条/信号卡是否混入弱信号：按连续特征重合（≥3 个共享二元组），不写死关键词。"""
    t = str(text or "")
    tb = _bigrams(t)
    for nt in noise_titles:
        nb = _bigrams(str(nt or ""))
        if not tb or not nb:
            continue
        if len(tb & nb) >= 3:
            return True
    return False


def _noise_titles_of(data: dict, ai: dict) -> list:
    """收集本期弱信号标题：NOISE_CASE/MARKET_RUMOR 故事 + 热榜议题。"""
    out = []
    news = news_items_of(data)
    for i, s in enumerate(ai.get("stories") or []):
        if isinstance(s, dict) and s.get("evidence_grade") in ("NOISE_CASE", "MARKET_RUMOR"):
            it = news[i] if i < len(news) else {}
            t = str(it.get("title", "") or "").strip()
            if len(t) >= 6:
                out.append(t)
    for h in (ai.get("hot") or []):
        t = str(h.get("title", "") or "").strip() if isinstance(h, dict) else ""
        if len(t) >= 6:
            out.append(t)
    return list(dict.fromkeys(out))


def round2_postcheck(data: dict, ai: dict) -> dict:
    """最小后置校验（只查五类，命中即降级该条/该卡，不做全量通用风控平台）：
    空话 / 无源数字（复用 D10）/ 动作缺核查渠道或止损线 / 弱信号进头条 / 未定性品牌绝对化。
    降级方式是显式空结果或剔出信号卡，绝不硬编条件、数字与渠道。
    """
    stat = {"empty_phrase": [], "unsourced_number": [], "act_missing_guard": [],
            "weak_in_headline": [], "absolute_brand": [], "no_local_detail": []}
    if not isinstance(ai, dict):
        return stat
    flat = news_items_of(data)
    stories = ai.get("stories") or []
    # ⓪ 证据不足（本地细则未公示）通用触发：不得硬编本地核查渠道/清单，转空结果
    for i, s in enumerate(stories):
        if not isinstance(s, dict) or s.get("status") in EMPTY_STATUSES:
            continue
        it = flat[i] if i < len(flat) else {}
        corpus = " ".join(str(it.get(k, "") or "") for k in ("title", "brief", "summary"))
        if any(w in corpus for w in _R2_NO_LOCAL_DETAIL_WORDS):
            stat["no_local_detail"].append(i)
            s.update(_round2_empty_story(
                "证据不足：本地细则尚未公示，无法确认本店适用条件",
                ["以本地官方细则公示为准再核对"], s.get("evidence_grade")))
    # ① 空话 + ③ 动作缺核查渠道/止损线 + ⑤ 未定性品牌绝对化
    for i, s in enumerate(stories):
        if not isinstance(s, dict) or s.get("status") in EMPTY_STATUSES:
            continue
        txt = _story_text(s)
        hits = [w for w in _R2_EMPTY_PHRASES if w in txt]
        if hits:
            stat["empty_phrase"].append({"index": i, "words": hits})
            reason = f"行动与判断缺少可核对动作（命中空话：{'、'.join(hits)}），暂不给出经营动作"
            s.update(_round2_empty_story(reason, _R2_DEFAULT_NEXT, s.get("evidence_grade")))
            continue
        if s.get("evidence_grade") == "INVESTIGATING":
            abs_hits = _has_absolute_claim(txt)
            if abs_hits:
                stat["absolute_brand"].append({"index": i, "words": abs_hits})
                reason = "该品牌涉嫌违规仍在调查中，仅作风险提示；暂缓签约与进货决策"
                s.update(_round2_empty_story(
                    reason,
                    ["以官方调查通报为准，结论明确前暂缓签约与进货"],
                    s.get("evidence_grade")))
                continue
            act = str(s.get("act", "") or "")
            _has_risk = any(w in act for w in ("涉嫌", "调查中", "风险提示"))
            _has_pause = any(w in act for w in ("暂缓签约", "暂缓进货", "暂缓"))
            if act and not (_has_risk and _has_pause):
                stat["absolute_brand"].append({"index": i, "words": ["未标注涉嫌/暂缓签约"]})
                reason = "该品牌涉嫌违规仍在调查中，仅作风险提示；暂缓签约与进货决策"
                s.update(_round2_empty_story(
                    reason,
                    ["以官方调查通报为准，结论明确前暂缓签约与进货"],
                    s.get("evidence_grade")))
                continue
        act = str(s.get("act", "") or "")
        has_channel = any(w in act for w in _R2_CHANNEL_HINTS)
        has_stopline = any(w in act for w in _R2_STOPLINE_HINTS)
        if act and not (has_channel and has_stopline):
            stat["act_missing_guard"].append({"index": i,
                                              "channel": has_channel, "stopline": has_stopline})
            reason = "行动参考缺少可核查渠道或止损/回退线，暂不给出具体动作"
            s.update(_round2_empty_story(reason, _R2_DEFAULT_NEXT, s.get("evidence_grade")))
    # ② 无源数字：复用 D10（本条语料绑定，零重复实现）
    stat["unsourced_number"] = check_number_provenance(data, ai)
    # ④ 弱信号隔离：NOISE_CASE 与热榜条目不得进 headline / signals
    noise_titles = _noise_titles_of(data, ai)
    if noise_titles:
        headline = str(ai.get("headline") or "")
        if _noise_title_hit(headline, noise_titles):
            stat["weak_in_headline"].append("headline")
            verified = [str(x.get("title") or "").strip() for x in (ai.get("signals") or [])
                        if isinstance(x, dict) and not _noise_title_hit(str(x), noise_titles)]
            ai["headline"] = "、".join(filter(None, verified[:3])) or "今日已核实实体商业要闻"
        kept = []
        for sg in (ai.get("signals") or []):
            if isinstance(sg, dict) and _noise_title_hit(str(sg), noise_titles):
                stat["weak_in_headline"].append("signal")
            else:
                kept.append(sg)
        ai["signals"] = kept
    ai["round2_postcheck"] = {k: len(v) if isinstance(v, list) else v for k, v in stat.items()}
    return stat


def _extract_body(html_text: str, max_len: int = None) -> str:
    """从文章页 HTML 提取正文：meta description → og:description → <p> 文本。

    只做静态提取，不执行 JS；抓不到返回空串（由调用方显式标记）。
    max_len=None 时用 _BRIEF_MAX；V1-3 传 _FULL_TEXT_MAX 取可追溯全文片段。
    """
    limit = max_len if max_len else _BRIEF_MAX
    if not html_text:
        return ""
    # 1) 正文 <p> 段落优先：真实正文远长于 meta 摘要，不能让 meta 短路。
    #    澎湃等站点正文全在 <p> 里，meta 只有 80 字导语——旧逻辑在这里丢掉了关键事实。
    paras = re.findall(r"<p[^>]*>(.*?)</p>", html_text, re.I | re.S)
    texts = []
    for p in paras:
        t = html_mod.unescape(re.sub(r"<[^>]+>", "", p)).strip()
        t = re.sub(r"\s+", " ", t)
        # 短段落过滤：≥20 字直接收；<20 字但含数字/结论/高风险信号的也收。
        # 旧阈值 20 会丢掉「事故造成6人死亡3人受伤。」这类 13 字关键事实句，
        # 导致 V2 的 result/cause 字段永远为空——这里按事实信号放行，导航/版权等短噪声仍被挡掉。
        short_fact = re.search(
            r"\d|认定|造成|死亡|受伤|遇难|损失|处罚|罚没|立案|查处|责令|整改|"
            r"关停|召回|起火|引燃|焊渣|事故", t)
        if len(t) >= 20 or (len(t) >= 8 and short_fact):
            texts.append(t)
        if len(" ".join(texts)) >= limit:
            break
    body = " ".join(texts)[:limit]

    # 2) meta description 兜底（金十等站点正文只藏在 meta 里）
    meta = ""
    for pat in (
        r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\'](.*?)["\']',
        r'<meta[^>]+content=["\'](.*?)["\'][^>]+(?:name|property)=["\'](?:description|og:description)["\']',
    ):
        m = re.search(pat, html_text, re.I | re.S)
        if m:
            cand = html_mod.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
            cand = re.sub(r"\s+", " ", cand)
            if len(cand) >= 40:
                meta = cand[:limit]
                break

    # <p> 正文足够长就用它；否则退回 meta；两者都没有返回空串。
    if len(body) >= 60 and len(body) >= len(meta):
        return body
    return meta or body


def _extract_times(full_text: str) -> dict:
    """V3-1 从 full_text 规则提取事件/公布/发布时间。

    全部标 auto_extracted：规则无法区分某日期究竟是事发日还是参照日，
    找不到则保持 _t("")/unknown，绝不冒充 verified。
    """
    out = {"event_at": _t(""), "announced_at": _t(""), "published_at": _t("")}
    if not full_text:
        return out
    sents = [s.strip() for s in re.split(r"(?<=[。！？!?；;])", full_text) if s.strip()]
    date_re = re.compile(r"\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日")
    # event_at：正文前 3 句里的第一个日期
    for s in sents[:3]:
        m = date_re.search(s)
        if m:
            out["event_at"] = _t(m.group(0), "full_text", "auto_extracted")
            break
    # 「发生于/事发于/于…发生」更精确，优先覆盖
    for s in sents:
        if "发生于" in s or "事发于" in s or re.search(r"于.{0,12}发生", s):
            m = date_re.search(s)
            if m:
                out["event_at"] = _t(m.group(0), "full_text", "auto_extracted")
                break
    # announced_at：通报/公布/发布/披露句里的日期
    for s in sents:
        if any(k in s for k in ("通报", "公布", "发布", "披露")):
            m = date_re.search(s)
            if m:
                out["announced_at"] = _t(m.group(0), "full_text", "auto_extracted")
                break
    # published_at：讯/报道/消息句里的日期
    for s in sents:
        if any(k in s for k in ("讯", "报道", "消息")):
            m = date_re.search(s)
            if m:
                out["published_at"] = _t(m.group(0), "full_text", "auto_extracted")
                break
    return out


def _build_evidence_sources(it: dict) -> list:
    """V3-2 把 discovery + candidates + resolved 统一为结构化来源数组。"""
    out = []
    if it.get("discovery_source") or it.get("discovery_url"):
        out.append({
            "role": "discovery",
            "source_name": it.get("discovery_source", ""),
            "source_type": it.get("source_type", "topic"),
            "url": it.get("discovery_url", ""),
            "published_at": _t(""),
            "verification_status": "discovery_only",
        })
    for c in it.get("evidence_candidates") or []:
        out.append({
            "role": "evidence",
            "source_name": c.get("source_name", ""),
            "source_type": c.get("source_type", ""),
            "url": c.get("url", ""),
            "published_at": _t(c.get("published_at", "")),
            "verification_status": c.get("verification_status", ""),
        })
    resolved = it.get("resolved_link")
    if resolved:
        hit = next((s for s in out if s["url"] == resolved), None)
        if hit:
            hit["selected"] = True
        # 实际抓到正文时，始终单列一条 role=evidence 记录，与「哪里发现」的
        # discovery / 候选记录区分开；否则 RSS/直链文章的 verified 状态在来源数组里
        # 找不到对应证据，事后无法还原实际抓取 URL 与可信度。
        if it.get("body_fetched"):
            if _domain_in(resolved, _OFFICIAL_DOMAINS):
                stype, ver = "official", "official_domain"
            elif _domain_in(resolved, _MEDIA_DOMAINS):
                stype, ver = "media", "media_domain"
            else:
                stype, ver = "unverified", "unverified_domain"
            ev = {
                "role": "evidence",
                "source_name": it.get("resolved_source") or it.get("source", ""),
                "source_type": stype,
                "url": resolved,
                "published_at": _t(""),
                "verification_status": ver,
                "body_fetched": True,
                "source_verified": bool(it.get("source_verified")),
                "selected": True,
            }
            existing_ev = next((s for s in out
                                if s.get("role") == "evidence" and s["url"] == resolved), None)
            if existing_ev:
                existing_ev.update(ev)
            else:
                out.append(ev)
    return out


def _dump_evidence_ledger(data: dict, ai: dict, qa: dict, period: int,
                          output_dir: str) -> str:
    """V3-3 落盘证据链中间产物，供不重跑 AI 时回溯。

    只落长度与元数据，不落 full_text 全文和 prompt_input 全量（太大）；
    全文留在运行时 data 里，需要还原时重新抓取或从 TrendRadar 原始 HTML 重建。
    """
    from pathlib import Path
    state = Path(output_dir) / ".xuxinwen-state" / "evidence"
    state.mkdir(parents=True, exist_ok=True)
    path = state / f"{data['date']}-{data.get('hh_mm', '')}.json"
    flat_items = [it for g in data.get("groups", []) for it in g["items"]]
    ledger = {
        "date": data["date"], "hh_mm": data.get("hh_mm", ""), "period": period,
        "items": [],
        "qa": {"passed": qa.get("passed"), "summary": qa.get("summary"),
               "evidence": qa.get("evidence", {})},
        "insight_placeholder_titles": data.get("insight_placeholder_titles", []),
    }
    _n_news_seen = 0
    _n_hot_seen = 0
    for i, it in enumerate(flat_items, 1):
        if _editorial_kind(it) == "news":
            _n_news_seen += 1
            n = _n_news_seen
        else:
            _n_hot_seen += 1
            n = _n_hot_seen
        ledger["items"].append({
            "item_id": it.get("item_id", ""),
            "event_id": it.get("event_id", ""),
            "group_id": it.get("group_id", ""),
            "final_html_anchor": (f"#s{n:02d}" if _editorial_kind(it) == "news"
                                  else f"#h{n:02d}"),
            "title": it.get("title", ""),
            "source_type": it.get("source_type", ""),
            "evidence_status": it.get("evidence_status", ""),
            "risk_flags": it.get("risk_flags", []),
            "evidence_sources": it.get("evidence_sources", []),
            "times": {f: it.get(f) for f in
                      ("event_at", "published_at", "announced_at",
                       "discovery_time", "trend_time", "retrieved_at")},
            "key_facts": it.get("key_facts", {}),
            "brief": it.get("brief", ""),
            "full_text_len": len(it.get("full_text") or ""),
        })
    path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def _dump_full_texts(data: dict, output_dir: str) -> str:
    """V4-5 把 full_text 按 item_id 分文件存，与证据链 JSON 分离。

    evidence JSON 里已有 full_text_len，可据此定位/核对对应文件；
    落盘目录 <output_dir>/.xuxinwen-state/evidence/full_text/YYYY-MM-DD-HH-MM/。
    """
    from pathlib import Path
    base = Path(output_dir) / ".xuxinwen-state" / "evidence" / "full_text"
    base.mkdir(parents=True, exist_ok=True)
    d = base / f"{data['date']}-{data.get('hh_mm', '')}"
    d.mkdir(exist_ok=True)
    n = 0
    for g in data.get("groups", []):
        for it in g["items"]:
            ft = it.get("full_text")
            if ft:
                iid = it.get("item_id") or "unknown"
                (d / f"{iid}.txt").write_text(ft, encoding="utf-8")
                n += 1
    return str(d)


def _fetch_article_brief(url: str, max_len: int = None) -> str:
    """抓取文章页正文；任何异常/超时均返回空串（由调用方显式标记，不静默冒充）。"""
    if not url or not url.startswith("http"):
        return ""
    try:
        # 候选链接可能含中文路径（如政府调查报告附件），先百分号编码再请求
        url_q = urllib.parse.quote(url, safe=":/?&=#%@+,$~!*'();")
        req = urllib.request.Request(url_q, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT) as resp:
            raw = resp.read(300_000)  # 最多读 300KB，防止超大页面
            charset = resp.headers.get_content_charset() or "utf-8"
        text = raw.decode(charset, errors="replace")
        return _extract_body(text, max_len=max_len)
    except Exception:
        return ""


def _structured_hint(title: str, source: str) -> str:
    """话题类条目的结构化线索：从标题本身拆出可用事实锚点。

    话题页无正文，唯一可靠信息就是标题。这里不编造细节，只把标题里的
    实体/动作/数字显式列出来，并明确告诉模型「不得扩写标题外的细节」。
    """
    nums = sorted(_extract_num_tokens(title))
    actions = sorted(_title_actions(title))
    parts = [f"标题原文：{title}"]
    if nums:
        parts.append("标题含数字：" + "、".join(nums))
    if actions:
        parts.append("标题含动作：" + "、".join(actions))
    parts.append("说明：本条为热搜话题，除标题外无正文，不得扩写标题外的事实与数字。")
    return " ".join(parts)[:_BRIEF_MAX]


# ─────────────────────────────────────────────────────────────
# V1-2 话题证据解析层（候选制）
# 话题=发现入口，不是内容本身。搜索反查只产候选，不自动采信首条。
# 实测：百度搜索页=验证码墙不可用；DuckDuckGo 经沙箱代理 502；
#       Bing 精确短语（标题加引号）可用，site: 站点限定失效 → 改为域名白名单筛候选。
# ─────────────────────────────────────────────────────────────
_BING_SEARCH = "https://www.bing.com/search?q="
_SEARCH_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36")
_CANDIDATE_FETCH_MAX = 4      # 话题候选最多尝试几个链接（官方优先，抓到正文即停）
_DOC_EXTS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar")


def _is_doc_url(url: str) -> bool:
    """候选链接是否为文档附件（PDF/Word 等）——正文提取器读不了，跳过。"""
    path = urllib.parse.urlparse(url).path.lower()
    return path.endswith(_DOC_EXTS)


# D11：候选证据主题相关性校验（Bing 精确短语仍可能返回完全跑题的页面）
_CAND_STOP_TERMS = {
    "公司", "有限", "发布", "通知", "关于", "印发", "方案", "实施", "新闻", "报道",
    "转载", "最新", "消息", "回应", "表示", "什么", "怎么", "为何", "到底", "是谁",
    "这种", "一个", "部分", "产品", "相关", "平台", "官网", "首页", "问题", "失败",
    "显示", "解决", "办法", "教程", "服务器", "邮箱", "大师", "中心", "工作", "管理",
    "服务", "中国", "全国", "市场", "企业", "行业", "年度", "今日", "昨天", "已经",
    "正在", "可以", "需要", "不会", "没有", "之后", "之前", "以及", "通过", "进行",
    "成为", "方面", "情况", "数据", "报告", "登陆", "登录", "设置", "知乎", "经验",
}
_CAND_MIN_TERM = 2
_CAND_MAX_TERM = 6


def _cand_common_terms(a: str, b: str) -> list:
    """两标题共有的 2~6 字连续汉字/字母数字串（排除停用词与纯数字）。"""
    na, nb = _norm_title(a), _norm_title(b)
    if not na or not nb:
        return []
    found = set()
    for n in range(_CAND_MIN_TERM, _CAND_MAX_TERM + 1):
        sa = {na[i:i + n] for i in range(len(na) - n + 1)}
        sb = {nb[i:i + n] for i in range(len(nb) - n + 1)}
        for t in sa & sb:
            if t not in _CAND_STOP_TERMS and not t.isdigit():
                found.add(t)
    # 去掉被更长公共串包含的短串，保留最高辨识度的实体
    out = [t for t in found if not any(t != u and t in u for u in found)]
    return sorted(out, key=lambda x: -len(x))


def _candidate_relevance(title: str, cand_title: str) -> dict:
    """判断搜索候选标题与新闻标题是否指向同一主题，返回 {relevant, score, reason}。

    三条可解释路径（任一命中即判相关）：
      1. 字面高度重合：二元组 Jaccard ≥ 0.25 且共享 ≥ 4 个二元组；
      2. 双实体锚点：共享 ≥ 2 个非停用实体词（如「京东」「追觅」换说法报道）；
      3. 单强锚点 + 字面重合：共享 ≥ 1 个 ≥3 字专名且共享 ≥ 2 个二元组。
    """
    na, nb = _norm_title(title), _norm_title(cand_title)
    ba, bb = _bigrams(na), _bigrams(nb)
    shared = len(ba & bb)
    jac = shared / len(ba | bb) if (ba | bb) else 0.0
    terms = _cand_common_terms(title, cand_title)
    r1 = shared >= 4 and jac >= 0.25
    r2 = len(terms) >= 2
    r3 = bool(terms) and max(len(t) for t in terms) >= 3 and shared >= 2
    relevant = r1 or r2 or r3
    reason = ("字面重合" if r1 else "双实体锚点" if r2 else "强锚点+字面"
              if r3 else "主题不相关")
    return {"relevant": relevant, "score": round(min(1.0, jac + 0.15 * min(len(terms), 5)), 3),
            "reason": reason, "terms": terms[:5]}


def _search_candidates(title: str, max_n: int = 6, stat: dict = None) -> list:
    """Bing 精确短语搜索（标题原文加引号），返回候选证据列表。
    D11：先用 _candidate_relevance 剔除主题跑题的候选，再按来源类型排序
    official > media > topic，不自动采信首条；任何异常返回空列表（no_candidate）。"""
    if not title:
        return []
    q = f'"{title}"'  # 精确短语：实测比 site: 有效得多
    url = _BING_SEARCH + urllib.parse.quote(q)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _SEARCH_UA,
                                                  "Accept-Language": "zh-CN,zh;q=0.9"})
        with urllib.request.urlopen(req, timeout=_FETCH_TIMEOUT) as resp:
            raw = resp.read(400_000).decode("utf-8", errors="replace")
    except Exception:
        return []

    blocks = re.findall(r'<li class="b_algo".*?</li>', raw, re.S)
    cands = []
    for b in blocks:
        m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', b, re.S)
        if not m:
            continue
        link = html_mod.unescape(m.group(1))
        name = re.sub(r"<[^>]+>", "", m.group(2))
        name = html_mod.unescape(name).strip()
        dom = _domain_of(link)
        rel = _candidate_relevance(title, name)
        if not rel["relevant"]:
            if stat is not None:
                stat["mismatch"] = stat.get("mismatch", 0) + 1
            continue
        # 来源类型判定：完整主机名白名单优先（避免三段域名永不命中）
        if _domain_in(link, _OFFICIAL_DOMAINS):
            stype, ver = "official", "official_domain"
        elif _domain_in(link, _MEDIA_DOMAINS):
            stype, ver = "media", "media_domain"
        else:
            stype, ver = "topic", "unverified_domain"
        # V3-1：候选发布时间从搜索摘要（news_dt / b_factrow）提取；解析不到保持空、不猜
        dt_m = (re.search(r'class="news_dt"[^>]*>(.*?)</span>', b, re.S)
                or re.search(r'class="b_factrow"[^>]*>(.*?)</', b, re.S))
        pub_at = ""
        if dt_m:
            dm = re.search(r"\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日", dt_m.group(1))
            pub_at = dm.group(0) if dm else ""
        cands.append({
            "source_name": name or dom,
            "source_type": stype,
            "url": link,
            "domain": dom,
            "published_at": pub_at,
            "match_reason": "标题精确短语匹配",
            "relevance_score": rel["score"],
            "relevance_reason": rel["reason"],
            "verification_status": ver,  # 仅标记域名可信度，不代表正文已核实
        })
    # official > media > topic
    rank = {"official": 0, "media": 1, "topic": 2}
    cands.sort(key=lambda c: rank.get(c["source_type"], 3))
    return cands[:max_n]


def resolve_topic_evidence(data: dict, enable_search: bool = True) -> dict:
    """给话题类条目补候选证据，不直接覆盖原 link（候选制）。
    - 高风险：官方域名优先，抓到官方正文才置 verified；否则 candidate_only
    - 普通话题：只产候选 candidate_only
    - 失败：no_candidate
    返回统计 {topics, with_candidates, verified, high_risk}。"""
    stat = {"topics": 0, "with_candidates": 0, "official_candidate": 0,
            "high_risk": 0, "mismatch": 0}
    for g in data.get("groups", []):
        for it in g["items"]:
            if it.get("source_type") != "topic":
                continue
            stat["topics"] += 1
            is_high = bool(it.get("risk_flags"))
            if is_high:
                stat["high_risk"] += 1
            if not enable_search:
                it["evidence_status"] = EVIDENCE_NO_CANDIDATE
                continue
            cands = _search_candidates(it.get("title", ""), stat=stat)
            it["evidence_candidates"] = cands
            if not cands:
                it["evidence_status"] = EVIDENCE_NO_CANDIDATE
                continue
            stat["with_candidates"] += 1
            # 原链补全：取排序第一的候选（仅作为"待抓取链接"，不表示已核实）
            it["original_link"] = cands[0]["url"]
            it["evidence_status"] = EVIDENCE_CANDIDATE
            # 高风险：若首位候选是官方域名，标记供后续抓取优先验证
            if is_high and cands[0]["source_type"] == "official":
                it["_verify_primary"] = True
                stat["official_candidate"] += 1
    return stat


# 从 full_text 提取 brief 时的价值信号：结论动词 / 数字 / 高风险实词
_CLAIM_VERBS = ("表示", "称", "指出", "通报", "认定", "决定", "发现", "数据显示",
                "据统计", "获悉", "回应", "确认", "透露", "调查", "起火原因")
_HIGH_VALUE = ("起火", "动火", "焊", "焊渣", "审批", "原因", "损失", "伤亡", "停产",
               "召回", "处罚", "罚", "整改", "关停", "涨价", "降价", "免费", "补贴",
               "开业", "关店", "倒闭", "破产", "下线", "退市")


def _lead_only_hint(item: dict) -> str:
    """抓不到正文时的显式线索标记：只用标题，明确告诉模型这不是正文。"""
    title = item.get("title", "")
    src = item.get("source", "")
    return (f"【仅标题线索·无正文】标题：{title}｜来源：{src}"
            f"（该条未取得可核实正文，不得扩写标题外的事实与数字。）")[:_BRIEF_MAX]


_FACT_KEYWORDS = {
    "cause": ("起火原因", "事故原因", "引发", "引燃", "动火", "焊渣", "短路", "明火", "系因"),
    "finding": ("调查认定", "经调查", "查明", "认定", "事故调查报告", "通报", "调查发现"),
    "penalty": ("处罚", "罚没", "罚款", "立案", "吊销", "责令", "没收", "查处", "问责", "刑拘"),
    "rectification": ("整改", "关停", "停业", "召回", "下架", "限期", "整治", "排查"),
    "result": ("造成", "致", "死亡", "受伤", "损失", "伤亡", "遇难"),
    "impact": ("影响", "波及", "涉及", "受此影响"),
}


def _split_sentences_with_pos(text: str) -> list:
    """按中文句末标点切句，保留在原文中的起止位置。"""
    out = []
    for m in re.finditer(r"[^。！？!?；;]+[。！？!?；;]?", text):
        s = m.group(0).strip()
        if s:
            out.append((s, m.start(), m.end()))
    return out


def _extract_key_facts(full_text: str) -> dict:
    """V2-2 从 full_text 规则提取关键事实；找不到的字段为 None，不编造。

    每个字段：{text, source_span, span_verified}
    source_span 存原句文本，用 full_text.find() 校验可回指。
    """
    facts = {k: None for k in _FACT_KEYWORDS}
    facts["dates"] = []
    if not full_text:
        return facts
    sents = _split_sentences_with_pos(full_text)
    for field, kws in _FACT_KEYWORDS.items():
        best, best_score = None, 0
        for s, start, end in sents:
            score = sum(1 for kw in kws if kw in s)
            if score > best_score:
                best_score, best = score, (s, start, end)
        if best and best_score > 0:
            s = best[0]
            facts[field] = {
                "text": s,
                "source_span": s,
                "span_verified": full_text.find(s) >= 0,
            }
    for m in re.finditer(r"\d{4}年\d{1,2}月\d{1,2}日|\d{1,2}月\d{1,2}日", full_text):
        facts["dates"].append({"text": m.group(0), "source_span": m.group(0),
                               "span_verified": True})
    return facts


def _brief_from_full(full_text: str, title: str = "", key_facts: dict = None) -> str:
    """从可追溯全文提取关键段做 brief——不再只取开头 240 字。

    V2-3：优先用 key_facts 核心句（cause/finding/penalty/result/rectification）
    组织 brief；无 key_facts 或核心句为空时退回关键词打分。
    """
    if key_facts:
        core = []
        for f in ("cause", "finding", "penalty", "result", "rectification"):
            v = key_facts.get(f)
            # 同一句常同时命中多个字段（如 cause/finding、penalty/rectification），按文本去重
            if v and v.get("text") and v["text"] not in core:
                core.append(v["text"])
        if core:
            out = ""
            for c in core:
                if len(out) + len(c) > _BRIEF_MAX and out:
                    break
                out += c
            if out:
                return out[:_BRIEF_MAX]
    if not full_text:
        return ""
    sents = [s.strip() for s in re.split(r"(?<=[。！？!?；;])", full_text) if s.strip()]
    if not sents:
        return full_text[:_BRIEF_MAX]
    scored = []
    for i, s in enumerate(sents):
        score = 0
        if any(v in s for v in _CLAIM_VERBS):
            score += 3
        if re.search(r"\d", s):
            score += 2
        if any(k in s for k in _HIGH_VALUE):
            score += 3
        if i == 0:
            score += 2  # 导语给基础权重，保证有上下文
        scored.append((score, i, s))
    picked, used = [], 0
    for score, i, s in sorted(scored, key=lambda x: (-x[0], x[1])):
        if used + len(s) > _BRIEF_MAX and picked:
            continue
        picked.append((i, s))
        used += len(s)
        if used >= _BRIEF_MAX:
            break
    picked.sort(key=lambda x: x[0])
    out = "".join(s for _, s in picked)[:_BRIEF_MAX]
    return out or full_text[:_BRIEF_MAX]


def enrich_briefs(data: dict, enable_fetch: bool = True) -> dict:
    """V1-3 正文补给：话题先补原链再抓正文；抓不到显式标记，不用线索冒充正文。

    - full_text：可追溯正文片段（≤_FULL_TEXT_MAX），只留证据链、不喂 AI
    - brief：从 full_text 关键段提取（≤_BRIEF_MAX），喂 AI
    - 话题无原链 → no_candidate；有链抓取失败 → fetch_failed；
      抓到但正文为空 → body_empty；三者都不写「正文」标签
    - 抓到正文记 body_fetched；只有完整主机名命中官方/媒体白名单才记
      source_verified=True 并升为 verified，未知域名仍为 candidate_only
    幂等：已有 full_text/brief 的条目不重复抓取。
    """
    stat = {"articles": 0, "fetched": 0, "topics": 0,
            "verified": 0, "failed": 0, "empty": 0, "no_candidate": 0}
    n = 0
    for g in data.get("groups", []):
        for it in g["items"]:
            n += 1
            if n > _FETCH_TOP_N:
                break
            if it.get("full_text") or it.get("brief"):
                continue
            is_topic = (it.get("source_type") == "topic") or _is_topic_item(it)
            if is_topic:
                stat["topics"] += 1

            # 已有真实摘要（RSS 深度文章）直接用，但不视为正文已核实
            if it.get("summary") and len(it["summary"]) >= 40:
                it["brief"] = it["summary"][:_BRIEF_MAX]
                continue

            # 话题：优先用解析层补全的 original_link；没有原链就别抓搜索页
            fetch_url = it.get("original_link") or it.get("link", "")
            if is_topic and not it.get("original_link"):
                it["evidence_status"] = EVIDENCE_NO_CANDIDATE
                it["brief"] = _lead_only_hint(it)
                stat["no_candidate"] += 1
                continue

            if not enable_fetch:
                it["evidence_status"] = (EVIDENCE_NO_CANDIDATE if is_topic
                                         else EVIDENCE_FETCH_FAILED)
                it["brief"] = _lead_only_hint(it)
                stat["no_candidate" if is_topic else "failed"] += 1
                continue

            if not is_topic:
                stat["articles"] += 1

            # 话题走候选制：按 official>media 顺序试抓，抓到正文即停；
            # 文档附件（PDF/Word）正文提取器读不了，直接跳过。
            urls = []
            if is_topic:
                seen = set()
                for u in [fetch_url] + [c.get("url", "") for c in it.get("evidence_candidates", [])]:
                    if u and u not in seen and not _is_doc_url(u):
                        seen.add(u)
                        urls.append(u)
            else:
                urls = [fetch_url]
            full, used_url = "", ""
            for u in urls[:_CANDIDATE_FETCH_MAX]:
                got = _fetch_article_brief(u, max_len=_FULL_TEXT_MAX)
                if len(got.strip()) >= 40:
                    full, used_url = got, u
                    break
            if not full:
                it["evidence_status"] = EVIDENCE_FETCH_FAILED
                it["brief"] = _lead_only_hint(it)
                stat["failed"] += 1
                continue
            if len(full.strip()) < 40:
                it["evidence_status"] = EVIDENCE_BODY_EMPTY
                it["full_text"] = full
                it["brief"] = _lead_only_hint(it)
                stat["empty"] += 1
                continue

            it["full_text"] = full
            it["key_facts"] = _extract_key_facts(full)
            it["brief"] = _brief_from_full(full, it.get("title", ""), it.get("key_facts"))
            it["resolved_link"] = used_url
            # 记录实际抓取来源名，供 _build_evidence_sources 补 role=evidence 留痕
            _hit = next((c for c in (it.get("evidence_candidates") or [])
                         if c.get("url") == used_url), {})
            it["resolved_source"] = _hit.get("source_name") or it.get("source", "")
            it["body_fetched"] = True
            # V3-1：从正文自动提取时间；全部标 auto_extracted，绝不冒充 verified
            times = _extract_times(full)
            it["event_at"] = times["event_at"]
            it["announced_at"] = times["announced_at"]
            it["published_at"] = times["published_at"]
            # 候选源若已从搜索摘要拿到 published_at，优先于正文规则
            cand_pub = next((c.get("published_at") for c in it.get("evidence_candidates", [])
                             if c.get("published_at")), "")
            if cand_pub:
                it["published_at"] = _t(cand_pub, "candidate_search", "auto_extracted")
            stat["fetched"] += 1
            # 证据状态：把「抓到正文」与「来源可信」拆开
            #   body_fetched   = 已抓到 ≥40 字正文
            #   source_verified = 完整主机名命中官方白名单，或非话题媒体白名单
            # 只有 source_verified 才升级为 verified；未知域名即便抓到正文也只算
            # candidate_only（高风险闸门见 _risk_gate_level：有正文为 candidate 逐条标，
            # 不会因此把整期拖成待确认版）。
            _is_official = _domain_in(used_url, _OFFICIAL_DOMAINS)
            _is_media = (not is_topic) and _domain_in(used_url, _MEDIA_DOMAINS)
            it["source_verified"] = bool(_is_official or _is_media)
            it["evidence_status"] = (EVIDENCE_VERIFIED if it["source_verified"]
                                     else EVIDENCE_CANDIDATE)
            if it["evidence_status"] == EVIDENCE_VERIFIED:
                stat["verified"] += 1
    # V3-2：所有条目统一构建 evidence_sources（覆盖 no_candidate/fetch_failed 等 continue 分支）
    for g in data.get("groups", []):
        for it in g["items"]:
            sources = _build_evidence_sources(it)
            # alts 合并后，主条目的来源数组要包含被并入的来源
            for alt in it.get("alts") or []:
                sources.append({
                    "role": "alt",
                    "source_name": alt.get("source", ""),
                    "source_type": alt.get("source_type", ""),
                    "url": alt.get("link", ""),
                    "published_at": _t(""),
                    "verification_status": "discovery_only",
                })
            it["evidence_sources"] = sources
    for it in data.get("rss_items", []):
        it["evidence_sources"] = _build_evidence_sources(it)
    return stat


# ══════════════════════════════════════════════════════════════
# 2c. 分析块正文对齐校验（方案1）
#     上游 TrendRadar 的 5 个 AI 分析块基于「去重前全量采集」撰写，
#     convert_daily 做完跨期去重/同事件聚合后，块里点名的事件可能已不在正文，
#     平台归因也常把别的条目的来源按到另一事件上（如"快手在澎湃/金十/贴吧三平台登顶"）。
#     本模块在渲染前做两件事：
#       ① 事实句的事件锚点在正文零命中 → 删除该句（整块删空则跳过整块）
#       ② 平台断言（在 A、B、C 三平台登顶/发酵）→ 平台名须在正文真实来源集合，
#          否则剔除该平台名，保证归因不越界。
# ══════════════════════════════════════════════════════════════

_INSIGHT_TITLES = ("核心热点态势", "舆论风向争议", "异动与弱信号",
                   "研判策略建议", "独立源点速览")
# 第一轮收尾最小确定性补丁：研判三要素局部重生仍不达标时的显式降级标注
_INSIGHT_TRIAD_DEGRADE_NOTE = "三要素未达发布门槛，仅保留已核实事实与观察指标"

# "在 A、B、C 三平台同步登顶 / 交叉发酵" 类平台归因。
# 平台名锚定在"在"之后、紧邻"平台"之前的一次顿号列表，不含「」事件名与动词前缀。
_PLATFORM_CLAIM_RE = re.compile(
    r'在((?:[\u4e00-\u9fa5A-Za-z0-9]{2,8}[、,，/和])*[\u4e00-\u9fa5A-Za-z0-9]{2,8})'
    r'(?:三|四|两|多)?平台(?:同步|交叉)?(?:登顶|发酵|传播|热搜|刷屏)')


def _insight_anchors(sentence: str) -> set:
    """提取一句里的事件锚点：引号内专名 + 英文品牌 + 2-6字中文连续词。
    判断性标签（如「品牌自宣」「文化实体」）不足以证明正文支撑，
    故同时取裸中文词，供 _sentence_supported 与正文标题做重合比对。"""
    out = set()
    out |= {a for a in re.findall(r'[「《"\']([^「》"\']{2,12})[」》"\']', sentence) if len(a) >= 2}
    out |= {w.lower() for w in re.findall(r'[A-Za-z]{2,}', sentence)}
    # 2-6 字连续中文词（覆盖"成都Token券""香港书店"这类裸事件主体）
    out |= {w for w in re.findall(r'[\u4e00-\u9fa5]{2,6}', sentence)}
    return out


# 判断性/结构性套话：这些词出现在句子里不代表"事件有正文支撑"，比对正文时要排除
_INSIGHT_STOP = {"跨平台", "共振", "轨迹突变", "异常波动", "持续关注", "早期", "品牌自宣",
                 "文化实体", "二次传播", "单点出现", "深度解读", "同步登顶", "交叉发酵",
                 "形成监管", "警示强信号", "持续发酵", "多点开花", "值得关注"}


def _sentence_supported(sentence: str, corpus: str) -> bool:
    """判断一句是否有正文支撑：用字符二元组重合度，绕开中文分词难题。
    句子去套话后的二元组，与正文语料二元组有 ≥3 个重合即认为事件有支撑
    （"哈兜兜投产" vs "宗馥莉哈兜兜投产" 可命中；"品牌自宣/文化实体"等套话已剔除）。
    """
    clean = sentence
    for w in _INSIGHT_STOP:
        clean = clean.replace(w, "")
    s_bg = _bigrams(clean)
    if len(s_bg) < 2:
        return False
    c_bg = _bigrams(corpus)
    return len(s_bg & c_bg) >= 3


def _body_corpus(data: dict) -> tuple:
    """返回 (正文全文语料, 正文来源集合)——以去重后的 groups/rss_items 为准。"""
    text_parts, srcs = [], set()
    for g in data.get("groups", []):
        for it in g.get("items", []):
            text_parts.append(it.get("title", ""))
            text_parts.append(it.get("brief") or it.get("summary") or "")
            if it.get("source"):
                srcs.add(it["source"])
    for r in data.get("rss_items", []):
        text_parts.append(r.get("title", ""))
        if r.get("source"):
            srcs.add(r["source"])
    return "\n".join(text_parts), srcs


def _platform_of(src: str) -> str:
    """来源归一：澎湃新闻→澎湃、金十数据→金十、百度热搜→百度。"""
    for suf in ("新闻", "数据", "热搜", "日报"):
        if src.endswith(suf) and len(src) > len(suf) + 1:
            return src[:-len(suf)]
    return src


def sanitize_insight_blocks(data: dict, blocks: list = None,
                            verbose: bool = False) -> tuple:
    """方案1：分析块与正文对齐校验。返回 (清洗后的块列表, 统计dict)。
    输入块可以是上游原始 ai_blocks，也可以是方案2 AI 重写后的 insights——
    两者都过一遍护栏，保证口径与去重后正文一致。
    """
    corpus, srcs = _body_corpus(data)
    src_norm = {_platform_of(s) for s in srcs} | set(srcs)
    blocks = data.get("ai_blocks", []) if blocks is None else blocks
    kept, stat = [], {"dropped_sentences": [], "fixed_claims": [], "dropped_blocks": []}

    def _claim_in_body(names: list) -> bool:
        return all(any(_platform_of(n) in s or n in s or s in _platform_of(n)
                       for s in src_norm) for n in names)

    for b in blocks or []:
        if b.get("title") not in _INSIGHT_TITLES or not b.get("content"):
            continue
        # 按行处理，保留 AI 输出的 \n 三行分层（事实/影响/信号）——护栏只删句不改分层
        out_lines = []
        for line in b["content"].split("\n"):
            out_sentences = []
            for sent in re.findall(r'[^。；]+[。；]?', line):
                s = sent.strip()
                if not s:
                    continue
                # ⓪ 显式降级标注与三要素条件/证伪句属判断语句而非事实句，豁免正文支撑校验，
                #    否则补丁重生成的达标正文会在渲染前被旧护栏误删
                _is_triad_sentence = (
                    "成立条件" in s or "成立的条件是" in s
                    or (("判断不成立" in s or "需回退" in s)
                        and ("若" in s or "如果" in s or "一旦" in s))
                )
                if _INSIGHT_TRIAD_DEGRADE_NOTE in s or _is_triad_sentence:
                    out_sentences.append(s)
                    continue
                # ① 事件锚点零命中 → 该事实句正文无支撑，删
                if not _sentence_supported(s, corpus):
                    stat["dropped_sentences"].append(s[:60])
                    continue

                # ② 平台归因白名单：只保留正文真实出现过的来源
                def _fix_claim(m):
                    raw = m.group(1) or ""
                    # 剥掉紧邻"平台"的数量词后缀（如"贴吧三"→"贴吧"）
                    raw = re.sub(r'(三|四|两|多)$', '', raw.strip())
                    names = [n.strip() for n in re.split(r'[、,，/和]', raw) if n.strip()]
                    if not names or _claim_in_body(names):
                        return m.group(0)
                    good = [n for n in names
                            if any(_platform_of(n) in s or n in s or s in _platform_of(n)
                                   for s in src_norm)]
                    stat["fixed_claims"].append({"claim": raw,
                                                 "dropped": [n for n in names if n not in good]})
                    return ("在" + "、".join(good) + "等平台传播") if good else "在多平台传播"

                out_sentences.append(_PLATFORM_CLAIM_RE.sub(_fix_claim, s))
            if out_sentences:
                out_lines.append("".join(out_sentences))
        if out_lines:
            nb = dict(b)
            nb["content"] = "\n".join(out_lines)
            kept.append(nb)
        else:
            stat["dropped_blocks"].append(b.get("title", ""))

    if verbose and any(stat[k] for k in stat):
        print(f"[对齐] 分析块护栏: 删无支撑句 {len(stat['dropped_sentences'])}, "
              f"修正平台归因 {len(stat['fixed_claims'])}, 跳过整块 {len(stat['dropped_blocks'])}",
              file=sys.stderr)
    return kept, stat


# ══════════════════════════════════════════════════════════════
# 2d. 研判块二次扩写（用户 2026-12-19 定）
#     模型即使被告知"150~250字"仍倾向往短写（实测 5 块合计仅 566 字）。
#     对不足下限的块单独再调一次模型扩写，只针对该块、给它的现有内容 + 新闻清单，
#     要求按「事实→影响谁→接下来看什么信号」三层展开到 180~220 字。
#     扩写后仍会过 sanitize_insight_blocks 护栏，不会越事实边界。
# ══════════════════════════════════════════════════════════════

_INSIGHT_MIN_CHARS = 150       # 低于此字数触发扩写
_INSIGHT_TARGET_CHARS = 200    # 扩写目标字数


def expand_short_insights(data: dict, ai: dict, api_key: str, model: str) -> dict:
    """对不足下限的 insights 逐块二次扩写；失败/无变化则保留原文。就地改 ai['insights']。
    返回统计 {expanded, skipped, failed}。
    """
    insights = ai.get("insights") or []
    if not insights or not api_key:
        return {"expanded": 0, "skipped": len(insights), "failed": 0}

    # 复用新闻清单作约束语料，防止扩写时编造清单外事件
    news_lines = []
    idx = 1
    for g in data.get("groups", []):
        for it in g.get("items", []):
            news_lines.append(f"{idx}. [{g['name']}] {it['title']} —— {it.get('source', '')}")
            idx += 1
    news_corpus = "\n".join(news_lines)
    stat = {"expanded": 0, "skipped": 0, "failed": 0}

    sys_prompt = (
        "你是「老许聊实体」的主笔。任务：把给定的一段研判扩写成 200~260 字，第2行留足 90~140 字写三要素，"
        "用换行符 \\n 分成三行：第1行事实、第2行逐字套用骨架「老许判断：……；该判断成立的条件是……；"
        "若……则判断不成立，需回退。」（三段缺一不可，末尾「证伪指标」标签不算交差，禁止只写「接下来看/后续观察」）、"
        "第3行接下来看什么可核对信号，"
        "每行直接写内容，不要加'事实层面/影响层面/信号层面'标签前缀，开头要有信息量、别用固定套话。"
        "严格约束：① 只能使用下面新闻清单里真实存在的事件，用「」标注事件名；"
        "② 不得写清单外事件、不得编造数字；编号（字母+数字混合、长度≥6）必须能在清单正文里逐字找到——"
        "找得到的要原样保留，找不到的才删掉，不得写跨平台登顶/发酵归因；"
        "③ 不要写'轨迹突变/异常波动'等无支撑定性标签，不得输出乱码/替换字符；"
        "④ 引用标题要改写：❌'国务院食安办对「国务院食安办对…挂牌督办」一事挂牌督办'，"
        "✅'哈尔滨濒死猪肉事件被国务院食安办挂牌督办'，「」里只放简短事件名不放整句；"
        "⑤ 常识：Token券/词元券=AI算力补贴，不是消费券、不是门店引流券；"
        "⑥ 只输出 JSON：{\"content\": \"扩写后的正文\"}，不要 markdown 代码块。"
    )
    for b in insights:
        title = b.get("title", "")
        content = (b.get("content") or "").strip()
        if title not in _INSIGHT_TITLES or len(content) >= _INSIGHT_MIN_CHARS:
            stat["skipped"] += 1
            continue
        user = (f"【研判板块】{title}\n"
                f"【现有内容（太短，需扩写）】{content}\n\n"
                f"【今日新闻清单（唯一事实来源）】\n{news_corpus}\n\n"
                f"请把上面内容扩写成 200~260 字（第2行留足 90~140 字写三要素），用换行符 \\n 分成三行"
                f"（事实/第2行逐字套用骨架「老许判断：……；该判断成立的条件是……；若……则判断不成立，需回退。」/接下来看什么信号），"
                f"开头要有信息量别用固定套话，只输出 JSON。")
        try:
            res = call_ai(api_key, model, user, max_tokens=1500,
                          system_prompt=sys_prompt, retries=1)
            new = (res.get("content") or "").strip() if isinstance(res, dict) else ""
            if new and len(new) > len(content):
                b["content"] = new
                stat["expanded"] += 1
                print(f"[扩写] {title}: {len(content)} → {len(new)} 字", file=sys.stderr)
            else:
                stat["failed"] += 1
        except Exception as e:
            stat["failed"] += 1
            print(f"[warn] 扩写失败({title}): {e}", file=sys.stderr)
    return stat


def _insight_triad_ok(text: str) -> bool:
    """只看正文（不含 next_watch 末尾标签）：成立条件 + 若…则判断不成立/需回退。"""
    t = str(text or "")
    cond = ("成立条件" in t) or ("成立的条件是" in t)
    falsify = ("判断不成立" in t or "需回退" in t) and ("若" in t or "如果" in t or "一旦" in t)
    return cond and falsify


def repair_insight_triad(data: dict, ai: dict, api_key: str, model: str) -> dict:
    """第一轮收尾最小确定性补丁：仅对 insights 五块做正文三要素检查与缺块局部重生一次。

    不接通用后置校验器、不改其他板块、不改 JSON Schema；重生仍不达标则保留已核实事实与
    观察指标并显式标注降级，不硬编条件或证伪、不留空白破坏结构。
    """
    insights = ai.get("insights") or []
    if not insights or not api_key:
        return {"checked": 0, "repaired": 0, "degraded": 0}
    news_lines = []
    idx = 1
    for g in data.get("groups", []):
        for it in g.get("items", []):
            news_lines.append(f"{idx}. [{g['name']}] {it['title']} —— {it.get('source', '')}")
            idx += 1
    news_corpus = "\n".join(news_lines)
    sys_prompt = (
        "你是「老许聊实体」的主笔。任务：只重写一个研判板块的正文，禁止改动其他板块。"
        "必须输出 200~260 字，用换行符 \\n 分成三行：第1行事实、第2行逐字套用骨架"
        "「老许判断：……；该判断成立的条件是……；若……则判断不成立，需回退。」"
        "（三段缺一不可，末尾「证伪指标」标签不算交差）、第3行接下来看什么可核对信号。"
        "严格约束：① 只能使用下面新闻清单里真实存在的事件，用「」标注事件名；"
        "② 不得写清单外事件、不得编造数字；③ 不得输出乱码/替换字符；"
        "④ 只输出 JSON：{\"content\": \"重写后的正文\"}，不要 markdown 代码块。"
    )
    stat = {"checked": len(insights), "repaired": 0, "degraded": 0}
    for b in insights:
        content = str(b.get("content") or "").strip()
        if _insight_triad_ok(content):
            continue
        title = b.get("title", "")
        user = (f"【研判板块】{title}\n【现有正文（缺成立条件或证伪句，需重写）】{content}\n\n"
                f"【今日新闻清单（唯一事实来源）】\n{news_corpus}\n\n"
                f"请只重写这一块正文，第2行必须逐字含「老许判断：」「该判断成立的条件是」"
                f"「若……则判断不成立，需回退」，只输出 JSON。")
        try:
            res = call_ai(api_key, model, user, max_tokens=1500,
                          system_prompt=sys_prompt, retries=1)
            new = (res.get("content") or "").strip() if isinstance(res, dict) else ""
        except Exception:
            new = ""
        if new and _insight_triad_ok(new):
            b["content"] = new
            stat["repaired"] += 1
            print(f"[triad] 局部重生达标: {title}", file=sys.stderr)
        else:
            b["content"] = ((content + "\n" + _INSIGHT_TRIAD_DEGRADE_NOTE) if content
                            else _INSIGHT_TRIAD_DEGRADE_NOTE)
            stat["degraded"] += 1
            print(f"[triad] 局部重生未达标，显式降级: {title}", file=sys.stderr)
    return stat


def _detail_label(it: dict) -> str:
    """材料等级标签：由证据状态决定，不由来源猜测。"""
    st = it.get("evidence_status", "")
    if st in _EVIDENCE_TRUSTED:
        return "已核实正文"
    if st == EVIDENCE_CANDIDATE:
        return "候选源正文（未人工核实）"
    return "线索（无正文）"


# ── 读者页术语净化：模型偶尔把 prompt 侧的材料等级术语抄进 fact/read/act，
#    「仅标题线索/无正文」这类系统语言不能出现在读者可见文本里 ──
_OPS_PHRASES = (
    ("只有标题线索，无正文", "仅标题信息，细节待核实"),
    ("只有标题线索", "仅标题信息，细节待核实"),
    ("仅标题线索·无正文", "仅标题信息，细节待核实"),
    ("仅标题线索，无正文", "仅标题信息，细节待核实"),
    ("仅标题线索、无正文", "仅标题信息，细节待核实"),
    ("仅标题线索", "仅标题信息，细节待核实"),
    ("线索（无正文）", "仅标题信息，细节待核实"),
    ("无正文", "细节待核实"),          # 兜底：长词组已先替换，剩下的裸词
)


def _reader_text(s: str) -> str:
    """把内部运营术语转成读者能懂的表述（渲染层兜底，源头护栏①已同步改口径）。"""
    out = str(s or "")
    for k, v in _OPS_PHRASES:
        out = out.replace(k, v)
    return out


def _href_of(it: dict) -> str:
    """条目链接优先级：resolved_link（反查到的真实报道）> link（发现链接/搜索页）。"""
    return (it.get("resolved_link") or "").strip() or (it.get("link") or "").strip()


# ── V4-1：把 V2/V3 已采集的结构化字段喂给模型（只改输入格式，不动 AI_SYSTEM_PROMPT）──
_KF_PROMPT_ORDER = ("cause", "finding", "penalty", "result", "rectification", "impact")
_KF_PROMPT_MAX = 100        # 每个关键事实字段截断长度（控 token）
_TIME_TAG = {"auto_extracted": "auto", "verified": "verified", "discovery_only": "unknown"}


def _prompt_key_facts_text(it: dict) -> str:
    kf = it.get("key_facts") or {}
    parts = []
    for f in _KF_PROMPT_ORDER:
        v = kf.get(f)
        if isinstance(v, dict) and v.get("text"):
            mark = "已回指" if v.get("span_verified") else "未回指"
            parts.append(f"{f}=「{v['text'][:_KF_PROMPT_MAX]}」({mark})")
    return "；".join(parts)


def _prompt_times_text(it: dict) -> str:
    parts = []
    for field, label in (("event_at", "事件"), ("announced_at", "公布"), ("trend_time", "在榜")):
        t = it.get(field) or {}
        if not isinstance(t, dict):
            t = _t(str(t)) if t else {}
        if t.get("value"):
            tag = _TIME_TAG.get(t.get("verification_status", ""), "unknown")
            parts.append(f"{label}={t['value']}({tag})")
    return " / ".join(parts)


def _prompt_sources_text(it: dict) -> str:
    srcs = it.get("evidence_sources")
    if not srcs:
        srcs = _build_evidence_sources(it)
    parts = []
    disc = next((s for s in srcs if s.get("role") == "discovery"), None)
    if disc and disc.get("source_name"):
        parts.append(f"发现={disc['source_name']}")
    evs = [s for s in srcs if s.get("role") == "evidence"]
    sel = next((s for s in evs if s.get("selected")), None)
    if sel:
        name = (sel.get("source_name") or "").strip()[:24]
        parts.append(f"证据={name}({sel.get('verification_status', '')},selected)")
    elif evs:
        top = evs[0]
        parts.append(f"候选源={top.get('source_name', '').strip()[:24]}({top.get('verification_status', '')})")
    n_cand = len(it.get("evidence_candidates") or [])
    if n_cand:
        parts.append(f"候选{n_cand}条")
    return "；".join(parts)


def build_ai_prompt(data: dict) -> str:
    """V1-4/V4-1 构造 AI prompt：把证据等级与风险标记带进输入。

    不改 AI_SYSTEM_PROMPT 总 prompt；只在清单里逐条标注材料可信度，
    让模型自己知道哪些能写事实、哪些只能当线索。
    V4-1：逐条追加结构化材料（关键事实/时间/来源），模型才能用上 V2/V3 的字段。
    """
    n_news = len([i for g in data["groups"] for i in g["items"]])
    n_news_only = sum(1 for g in data["groups"] for i in g["items"]
                      if _editorial_kind(i) == "news")
    n_hot_only = n_news - n_news_only
    lines = [f"今日日期：{data['date']}，共 {n_news} 条（新闻 {n_news_only} 条 / 热点 {n_hot_only} 条）。\n"]
    lines.append("【材料等级】「已核实正文」=抓到可追溯原文，可写事实；"
                 "「候选源正文」=搜索反查的候选、未人工核实，只可谨慎引用；"
                 "「线索（无正文）」=仅有标题，不得扩写标题外的事实与数字。")
    lines.append("【重要】写 fact 时，数字只能取用本清单对应条目里出现的数字，不得引入清单外的数字。")
    lines.append("【新闻清单】（只列有报道主体的新闻，按 N1..N" + str(n_news_only) +
                 " 编号；stories 数组按此顺序逐条对应，共 " + str(n_news_only) +
                 " 条，不含热点占位）\n")

    n_risk_no_body, n_risk_candidate = 0, 0
    _n_lines, _h_lines = [], []

    def _append_prompt_item(bucket, prefix, idx, g, it):
        nonlocal n_risk_no_body, n_risk_candidate
        line = f"{prefix}{idx}. [{g['name']}] {it['title']} —— {it['source']}"
        # 正文补给（brief）优先于原始摘要（summary），二者不重复输出
        detail = it.get("brief") or it.get("summary")
        if detail:
            line += f"｜{_detail_label(it)}：{detail[:220]}"
        risks = it.get("risk_flags") or []
        level = _risk_gate_level(it)
        if level != "clear":
            # 候选源已有正文：给材料就该让它用，但要求标注来源、不给经营指令
            if level == "candidate":
                line += (f"｜【高风险·候选源正文：{'/'.join(risks)}】"
                         "本条事实来自搜索反查候选，可引用但须注明「据报道/待官方核实」，"
                         "不得给出具体经营指令")
                n_risk_candidate += 1
            else:
                line += (f"｜【高风险·未核实：{'/'.join(risks)}】"
                         "本条仅可作为线索，不得扩写标题外的事实与数字，不得给出具体经营指令")
                n_risk_no_body += 1
        bucket.append(line)
        _ct = _content_type(it)
        _ct_rule = {
            "macro": "   ├ 写作类型：宏观政策类 → 按 system【按新闻类型自动触发的写作规则】①写本地10分钟核对清单与判断边界",
            "local": "   ├ 写作类型：区域案例类 → 按 system【按新闻类型自动触发的写作规则】②写本地迁移提示与可核查方法",
            "weak": "   ├ 写作类型：弱信号/个案 → 按 system【按新闻类型自动触发的写作规则】③，只进异动/观察区或热议话题",
        }.get(_ct)
        if _ct_rule:
            bucket.append(_ct_rule)
        bucket.append(f"   ├ 证据等级建议：{_infer_evidence_grade(it)}（五枚举内可据实调整；证据不足按【允许空结果】输出 content:null）")
        _sub_done = False
        # V4-1：结构化材料逐条展示（缩进子行，不改标题行既有格式，旧断言仍成立）
        _kf_txt = _prompt_key_facts_text(it)
        if _kf_txt:
            bucket.append(f"   ├ 关键事实：{_kf_txt}")
            _sub_done = True
        _tm_txt = _prompt_times_text(it)
        if _tm_txt:
            bucket.append(f"   ├ 时间：{_tm_txt}")
            _sub_done = True
        _src_txt = _prompt_sources_text(it)
        if _src_txt:
            bucket.append(f"   {'├' if _sub_done else '└'} 来源：{_src_txt}")

    _n_idx = _h_idx = 0
    for g in data["groups"]:
        for it in g["items"]:
            if _editorial_kind(it) == "news":
                _n_idx += 1
                _append_prompt_item(_n_lines, "N", _n_idx, g, it)
            else:
                _h_idx += 1
                _append_prompt_item(_h_lines, "H", _h_idx, g, it)
    lines.extend(_n_lines)
    lines.append("\n【热点观察清单】（只列热榜话题与未验证来源，按 H1..H" + str(n_hot_only) +
                 " 编号；hot 数组按此顺序逐条对应，写「为什么火/关注点/演化追踪」，不写进 stories）\n")
    lines.extend(_h_lines)
    # V4-3：深度阅读清单（模型要为每条产出 recommendation_reason；depth_reading 字段只在这里有依据）
    rss_items = data.get("rss_items") or []
    if rss_items:
        lines.append("\n【深度阅读清单】（请为每条在 depth_reading 数组输出 recommendation_reason，顺序一致）")
        for j, r in enumerate(rss_items, 1):
            lines.append(f"  D{j}. {r.get('title', '')} —— {r.get('source', '')}")
        lines.append("   recommendation_reason 写法：一句话说清「为什么值得读、适合哪类老板读」，"
                     "不得只复述标题；没有深度阅读时 depth_reading 输出 []。")
    lines.append(f"\n请按 system 要求输出 JSON：stories 数组共 {n_news_only} 条，"
                 "stories[0] 对应 N1、stories[1] 对应 N2，以此类推，不得跳过或插入热点；"
                 f"hot 数组共 {n_hot_only} 条，hot[0] 对应 H1、hot[1] 对应 H2，以此类推。")
    lines.append("stories 每条必须带 fact_basis（声明 fact 引用了该条「关键事实」里的哪些字段，"
                 "只能写 cause/finding/penalty/result/rectification/impact，没有就空数组 []）；"
                 "insights 每块必须带 trend_type（合流/对比/单点推演）与 next_watch（1~3 条可核对观察指标）。")
    lines.append("insights 的 5 个板块只写本清单里真实存在的事件（用「」标注），"
                 "不得写清单外的跨平台登顶/发酵归因，口径须与 stories 一致；"
                 "文中编号必须逐字取自本清单，清单里没有的编号一律不写。")
    lines.append("【最后一遍自检】insights 五块正文只用两个 \\n 分成恰好 3 行、第 2 行内部不换行，"
                 "第 2 行必须逐字含「老许判断：」「该判断成立的条件是」「若……则判断不成立，需回退」三段，"
                 "末尾「证伪指标」标签不算交差；全国性政策/行业监管不套区域迁移句，区域基建/交通必须带迁移句。")
    lines.append("【通用结构规则·跨期生效】上面每条的「写作类型」按内容自动判定，"
                 "宏观政策类/区域案例类/弱信号个案分别触发 system 对应条款；"
                 "stories[0].act 写本期今日最该先做的那一件事；"
                 "insights 每块第 2 行必须显式写全倾向判断+成立条件+证伪指标（next_watch 不能代替）；"
                 "类型不确定时按普通新闻处理，不强制套用清单/迁移句；"
                 "以上规则对任意日期、任意一期同样生效，不针对单条新闻写一次性文案，"
                 "不改变 FACT/READ/ACT 三段式，不删板块、不删除信源与法律克制表述。")
    lines.append("【第二轮·防胡编与空结果·跨期生效】stories 每条必带 evidence_grade"
                 "（FACT_OFFICIAL/FACT_MEDIA/INVESTIGATING/MARKET_RUMOR/NOISE_CASE 五选一）与"
                 " status（ok/insufficient_evidence/pending 三选一）；证据不足一律 content:null +"
                 " reason_if_empty + next_check，不硬编本地政策、处罚结果、门店数、复购率、核销率与核查渠道；"
                 "NOISE_CASE/MARKET_RUMOR 不得进 headline 与 signals；stories 允许少于 8 条，不凑数。")
    if n_risk_no_body:
        lines.append(f"【高风险约束·无线索正文】{n_risk_no_body} 条高风险条目只有标题："
                     "只可复述标题线索，不得编造起火原因/处罚结果/伤亡数字等标题外细节，"
                     "不得给出具体经营指令；若信息不足，宁可写「以官方通报为准」。")
    if n_risk_candidate:
        lines.append(f"【高风险约束·候选正文】{n_risk_candidate} 条高风险条目有反查候选正文："
                     "可引用候选正文里的事实，但须写明「据报道/调查报告显示，待官方最终核实」，"
                     "不得给出具体经营指令，不得把候选源说成官方定论。")
    return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
# 3. 生成黑红报纸风格日报 HTML
# ══════════════════════════════════════════════════════════════

DAILY_CSS = """
  :root{
    --bg:#100E0C; --ink:#EDE7DD; --muted:#9C9388; --faint:#8A8074;
    --hair:rgba(237,231,221,0.12); --accent:#D2553F; --accent-soft:rgba(210,85,63,0.14); --accent-wash:rgba(210,85,63,0.08);
    --serif:'Noto Serif SC','Songti SC',serif;
    --sans:'Inter','Noto Sans SC',-apple-system,'Microsoft YaHei',sans-serif;
  }
  *{margin:0;padding:0;box-sizing:border-box}
  html{scroll-behavior:smooth;-webkit-text-size-adjust:100%;text-size-adjust:100%}
  body{font-family:var(--sans);background:var(--bg);color:var(--ink);line-height:1.8;-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
  a{color:inherit;text-decoration:none}
  img,svg,video{max-width:100%;height:auto}
  ::selection{background:var(--accent);color:#fff}
  .container{max-width:780px;margin:0 auto;padding:0 24px 96px}

  .masthead{padding:56px 0 30px;text-align:center}
  .rule{height:1px;background:var(--hair);width:100%}
  .kicker{font-size:11px;letter-spacing:.42em;color:var(--muted);text-transform:uppercase;padding:18px 0 14px;font-weight:500}
  .wordmark{font-family:var(--serif);font-weight:900;font-size:clamp(34px,7vw,52px);letter-spacing:.04em;line-height:1;color:var(--ink)}
  .wordmark .dot{color:var(--accent)}
  .edition{font-size:12.5px;letter-spacing:.18em;color:var(--faint);padding:16px 0 18px;font-variant-numeric:tabular-nums}
  .edition .prev{margin-left:14px;font-size:11px;letter-spacing:.06em;color:var(--muted)}
  .edition .prev:hover{color:var(--accent)}
  .low-note{display:inline-block;margin-top:6px;padding:4px 12px;border:1px solid var(--accent);border-radius:3px;font-size:11px;letter-spacing:.14em;color:var(--accent)}
  .degraded-note,.review-note{display:block;margin:10px auto 0;padding:8px 14px;max-width:34em;border:1px dashed var(--accent);border-radius:3px;background:var(--accent-wash);font-size:12px;letter-spacing:.04em;color:var(--accent);line-height:1.6}
  .risk-badge{display:inline-block;margin-top:7px;padding:2px 8px;border:1px solid var(--accent);border-radius:3px;background:var(--accent-wash);font-size:10.5px;letter-spacing:.06em;color:var(--accent);line-height:1.5}

  .lead{position:relative;padding:30px 0 30px 26px;margin:8px 0 6px;border-left:3px solid var(--accent)}
  .lead::before{content:"";position:absolute;left:-3px;top:0;width:3px;height:0;background:var(--accent);transition:height .3s ease}
  .lead:hover::before{height:100%}
  .lead-label{font-size:11px;letter-spacing:.34em;color:var(--accent);font-weight:600;margin-bottom:14px;text-transform:uppercase}
  .lead-title{font-family:var(--serif);font-weight:700;font-size:clamp(22px,4.4vw,30px);line-height:1.32;color:var(--ink);margin-bottom:14px}
  .lead-meta{font-size:12.5px;color:var(--faint);letter-spacing:.04em;font-variant-numeric:tabular-nums}

  .sec-head{display:flex;align-items:baseline;gap:16px;margin:48px 0 20px}
  .sec-head .en{font-size:10px;letter-spacing:.4em;color:var(--faint);text-transform:uppercase;font-weight:500}
  .sec-head h2{font-family:var(--serif);font-size:22px;font-weight:700;color:var(--ink);letter-spacing:.02em}
  .sec-head::after{content:"";flex:1;height:1px;background:var(--hair)}

  .signals{display:grid;grid-template-columns:1fr 1fr;gap:12px}
  .signal{background:#16130F;border:1px solid var(--hair);border-radius:4px;padding:20px 22px}
  .signal .s-tag{display:inline-block;font-size:10px;font-weight:600;letter-spacing:.22em;color:var(--accent);text-transform:uppercase;margin-bottom:12px;padding-bottom:4px;border-bottom:1px solid var(--accent)}
  .signal .s-title{font-size:15px;font-weight:700;color:var(--ink);margin-bottom:8px;line-height:1.5;font-family:var(--serif)}
  .signal .s-desc{font-size:13px;color:var(--muted);line-height:1.7}

  .hot{padding:22px 0;border-bottom:1px solid var(--hair);scroll-margin-top:20px}
  .hot-head{display:flex;align-items:flex-start;gap:16px;margin-bottom:12px}
  .hot .h-num{font-family:var(--serif);font-size:13px;color:var(--accent);letter-spacing:.14em;font-weight:700;line-height:1.6;flex-shrink:0;padding-top:3px}
  .hot .h-title{font-family:var(--serif);font-size:17px;font-weight:700;color:var(--ink);line-height:1.45}
  .hot .h-title:hover{color:var(--accent)}
  .hot .h-src{margin-top:6px;font-size:11.5px;color:var(--faint);letter-spacing:.06em}
  .hot .h-src .sep{color:var(--faint);margin:0 8px}
  .hot .h-src a:hover{color:var(--accent)}
  .hot .h-row{display:grid;grid-template-columns:88px 1fr;gap:18px;padding:7px 0 7px 4px}
  .hot .h-lbl{font-size:10.5px;font-weight:600;letter-spacing:.2em;color:var(--accent);padding-top:4px}
  .hot .h-row p{font-size:13.5px;color:var(--muted);line-height:1.75}
  .hot .h-row strong{color:var(--accent);font-weight:600}

  .story{padding:28px 0;border-bottom:1px solid var(--hair);scroll-margin-top:20px}
  .story:first-of-type{padding-top:8px}
  .story-head{display:flex;align-items:flex-start;gap:18px;margin-bottom:18px}
  .story .s-num{font-family:var(--serif);font-size:13px;color:var(--accent);letter-spacing:.14em;font-weight:700;line-height:1.6;flex-shrink:0;padding-top:4px}
  .story .s-title{font-family:var(--serif);font-size:19px;font-weight:700;color:var(--ink);line-height:1.45;letter-spacing:.01em}
  .story .s-title:hover{color:var(--accent)}
  .story .s-src{margin-top:8px;font-size:11.5px;color:var(--faint);letter-spacing:.06em}
  .evt-note{margin-top:6px;font-size:12px;color:var(--accent);letter-spacing:.02em}
  .r-evt{font-style:normal;margin-left:8px;font-size:11px;color:var(--accent);border:1px solid var(--accent);border-radius:3px;padding:0 4px;white-space:nowrap}
  .story .s-src .sep{color:var(--faint);margin:0 8px}
  .story .s-src a:hover{color:var(--accent)}
  .story .tl{margin-top:16px;padding:13px 16px;background:var(--accent-wash);border-left:2px solid var(--accent);border-radius:0 4px 4px 0}
  .story .tl-lbl{font-size:10.5px;letter-spacing:.26em;color:var(--accent);font-weight:700;text-transform:uppercase;display:block;margin-bottom:9px}
  .story .tl-list{display:flex;flex-direction:column;gap:7px}
  .story .tl-item{font-size:13px;color:var(--muted);line-height:1.6;display:block;transition:color .2s}
  .story .tl-item:hover{color:var(--accent)}
  .story .tl-date{color:var(--faint);font-size:12px;margin-right:10px;font-variant-numeric:tabular-nums;letter-spacing:.04em}
  .field{display:grid;grid-template-columns:88px 1fr;gap:18px;padding:12px 0 12px 4px}
  .field .f-lbl{font-size:10.5px;font-weight:600;letter-spacing:.24em;text-transform:uppercase;padding-top:5px}
  .field .f-lbl .f-en{display:block;font-size:9px;letter-spacing:.3em;color:var(--faint);font-weight:500;margin-top:2px}
  .field .f-body{font-size:14px;color:var(--ink);line-height:1.8;max-width:46em}
  .field .f-body strong{color:var(--accent);font-weight:600}
  .field.sec .f-lbl{color:var(--muted)}
  .field.judge .f-lbl{color:var(--accent)}
  .field.act .f-lbl{color:var(--muted)}
  .field.judge .f-body{color:var(--muted)}
  .field.act .f-body{border-left:2px solid var(--accent);padding-left:14px}

  .read{margin-top:4px}
  .read-item{display:grid;grid-template-columns:96px 1fr;gap:18px;padding:15px 4px;border-bottom:1px solid var(--hair);transition:background .2s,padding-left .2s}
  .read-item:hover{background:var(--accent-wash);padding-left:12px}
  .read-item .r-src{font-size:11px;letter-spacing:.18em;color:var(--accent);text-transform:uppercase;font-weight:600}
  .read-item .r-title{font-size:14.5px;color:var(--ink);line-height:1.6}
  .read-item:hover .r-title{color:var(--accent)}
  .read-item .r-why{margin-top:5px;font-size:12.5px;line-height:1.6;color:var(--muted)}

  .insight-block{padding:24px 26px;margin-bottom:14px;background:#16130F;border:1px solid var(--hair);border-left:3px solid var(--accent);border-radius:4px}
  .insight-block h3{font-size:12px;font-weight:600;letter-spacing:.2em;color:var(--accent);text-transform:uppercase;margin-bottom:14px}
  .insight-block p{font-size:14px;color:var(--ink);line-height:1.85;max-width:48em}
  .insight-block .lbl{color:var(--muted);font-weight:600}
  .insight-block p.insight-seg{position:relative;padding-left:52px;margin-top:11px}
  .insight-block p.insight-seg:first-of-type{margin-top:0}
  .insight-block .seg-dot{position:absolute;left:0;top:3px;padding:2px 6px;border:1px solid var(--accent);border-radius:3px;font-size:10px;font-weight:600;letter-spacing:.08em;color:var(--accent);font-family:var(--sans);white-space:nowrap}
  .insight-block .next-watch{margin-top:12px;padding-top:10px;border-top:1px dashed var(--hair);font-size:12.5px;line-height:1.7;color:var(--muted)}
  .insight-block .next-watch b{color:var(--accent);font-weight:600;letter-spacing:.06em}
  .top-action{margin:14px 0 10px;padding:16px 20px;background:var(--accent-wash);border:1px solid var(--accent);border-left:3px solid var(--accent);border-radius:4px}
  .top-action .ta-lbl{font-size:10.5px;letter-spacing:.24em;color:var(--accent);font-weight:700;display:block;margin-bottom:8px}
  .top-action .ta-body{font-size:14px;color:var(--ink);line-height:1.8}
  .sec-note{margin-left:auto;font-size:11px;letter-spacing:.08em;color:var(--faint);white-space:nowrap}
  .fold{border:1px solid var(--hair);border-radius:4px;background:#16130F}
  .fold>summary{cursor:pointer;list-style:none;padding:13px 18px;font-size:12.5px;letter-spacing:.08em;color:var(--accent);font-weight:600;user-select:none}
  .fold>summary::-webkit-details-marker{display:none}
  .fold>summary::after{content:"＋";float:right;font-weight:400;color:var(--faint)}
  .fold[open]>summary::after{content:"－"}
  .fold>summary:hover{background:var(--accent-wash)}
  .fold .fold-body{padding:0 18px 12px}
  .insight-block .fold{margin-top:10px;background:transparent;border:none}
  .insight-block .fold>summary{padding:9px 0 6px;border-top:1px dashed var(--hair)}
  .insight-block .fold .fold-body{padding:0}
  .survivor-note{margin-top:12px;padding:9px 12px;border:1px dashed var(--accent);border-radius:3px;background:var(--accent-wash);font-size:12px;line-height:1.7;color:var(--accent)}

  .footer{margin-top:72px;padding-top:34px;border-top:1px solid var(--hair);text-align:center}
  .footer .f-main{font-family:var(--serif);font-size:14px;color:var(--ink);letter-spacing:.08em}
  .footer .f-copy{font-size:11.5px;color:var(--faint);margin-top:16px;font-variant-numeric:tabular-nums;letter-spacing:.06em}
  .footer .f-copy a{color:var(--muted);text-decoration:underline}
  .footer .f-copy a:hover{color:var(--accent)}

  /* 渐进增强：默认全部可见。只有 JS 确认 IntersectionObserver 可用后，
     才给 <html> 加 .js-reveal 启用隐藏+淡入；脚本异常/IO 缺失时页面始终可读。 */
  .reveal{opacity:1;transform:none}
  html.js-reveal .reveal{opacity:0;transform:translateY(10px);transition:opacity .6s ease,transform .6s ease}
  html.js-reveal .reveal.in{opacity:1;transform:none}
  /* ── 自适应：同一页面按屏幕宽度自动重排（桌面 / 平板 / 手机） ── */
  @media (max-width:900px){
    .container{padding:0 22px 84px}
    .masthead{padding:44px 0 26px}
    .sec-head{margin:40px 0 18px}
    .lead{padding:26px 0 26px 22px}
    .field{grid-template-columns:76px 1fr;gap:14px}
    .read-item{grid-template-columns:82px 1fr;gap:14px}
  }
  @media (max-width:600px){
    .container{padding:0 18px 64px}
    body{line-height:1.75}
    .masthead{padding:32px 0 20px}
    .kicker{letter-spacing:.3em;padding:12px 0 10px}
    .edition{padding:12px 0 14px}
    .edition .prev{display:block;margin:6px 0 0}
    .lead{padding:22px 0 22px 16px;margin:6px 0 4px;border-left-width:2px}
    .lead-label{letter-spacing:.24em;margin-bottom:10px}
    .lead-title{font-size:clamp(20px,5.8vw,25px)}
    .sec-head{margin:34px 0 14px;gap:10px}
    .sec-head .en{letter-spacing:.28em}
    .sec-head h2{font-size:19px}
    .signals{grid-template-columns:1fr;gap:10px}
    .signal{padding:16px 16px}
    .hot-head{flex-direction:column;gap:4px;margin-bottom:10px}
    .hot .h-row{grid-template-columns:1fr;gap:2px;padding:6px 0}
    .hot .h-lbl{padding-top:0}
    .insight-block{padding:18px 17px;border-radius:3px}
    .insight-block p{font-size:13.5px;line-height:1.72}
    .top-action{padding:14px 15px}
    .top-action .ta-body{font-size:13.5px}
    .sec-note{font-size:10px}
    .fold>summary{padding:11px 14px}
    .fold .fold-body{padding:0 14px 10px}
    .story{padding:22px 0}
    .story-head{flex-direction:column;gap:6px;margin-bottom:14px}
    .story .s-title{font-size:17.5px}
    .field{grid-template-columns:1fr;gap:2px;padding:10px 0}
    .field .f-lbl{padding-top:0}
    .field .f-lbl .f-en{display:inline;margin:0 0 0 6px}
    .field .f-body{font-size:13.5px;line-height:1.75}
    .field.act .f-body{padding-left:12px}
    .read-item{grid-template-columns:1fr;gap:4px;padding:13px 2px}
    .read-item:hover{padding-left:2px}
    .footer{margin-top:52px;padding-top:26px}
  }
  @media (max-width:380px){
    .container{padding:0 14px 56px}
    .wordmark{letter-spacing:.02em}
    .story .s-title{font-size:16.5px}
  }
  @media (prefers-reduced-motion:reduce){*{transition:none!important}html.js-reveal .reveal{opacity:1;transform:none}html{scroll-behavior:auto}}
"""


def esc(s: str) -> str:
    return html_mod.escape(str(s or ""), quote=True)


def md_bold(s: str) -> str:
    """把 AI 输出的 **强调** 渲染为 <strong>（须在 esc() 之后调用）。"""
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)


def find_prev_daily(date_str: str, output_dir: str, lookback_days: int = 7) -> str:
    """从 date_str 前一天起回看 lookback_days 天，返回最近一期日报的相对链接（../YYYY-MM-DD/HH-MM.html）。
    找不到返回空串。修复：旧实现链接指向上级目录，目录内无 index.html 导致 404。"""
    from pathlib import Path
    base = Path(output_dir) / "html"
    d = datetime.date.fromisoformat(date_str)
    for i in range(1, lookback_days + 1):
        prev_dir = base / (d - datetime.timedelta(days=i)).isoformat()
        if not prev_dir.is_dir():
            continue
        files = sorted(f for f in prev_dir.glob("*.html") if f.is_file())
        if files:
            return f"../{prev_dir.name}/{files[-1].name}"
    return ""


_NUM_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:万亿|亿元|万元|亿|万|千|百|%|％|家|个|条|件|人|天|年|月|日|次|成|倍)?")
# 编号：字母+数字混合，长度≥6，如召回编号 S2026M0156V / 型号编码 / 文号
# 不用 \b（中文属 \w，边界会误判），改为取出连续串后在函数里过滤"同时含字母和数字"
_CODE_TOKEN_RE = re.compile(r"[A-Za-z0-9]{6,}")


def _extract_num_tokens(text: str) -> set:
    """抽取文本中的数字 token（含紧随的单位），用于出处校验。"""
    if not text:
        return set()
    return {re.sub(r"\s+", "", m.group(0)) for m in _NUM_TOKEN_RE.finditer(str(text))}


def _extract_code_tokens(text: str) -> set:
    """抽取编号 token（字母+数字混合、长度≥6），用于编号回查。"""
    if not text:
        return set()
    out = set()
    for m in _CODE_TOKEN_RE.finditer(str(text)):
        tok = m.group(0)
        # 必须同时含字母与数字，纯字母(如英文词)或纯数字不算编号
        if re.search(r"[A-Za-z]", tok) and re.search(r"\d", tok):
            out.add(tok)
    return out


# D10：结构性个位数白名单（仅判断/动作字段豁免，事实字段零豁免）
# 不纳入「成/倍/元/万元/%」等真实数值单位，避免把估算数字放行。
_STRUCT_NUM_TOKENS = {str(n) for n in range(1, 10)} | {
    f"{n}{u}" for n in range(1, 10)
    for u in ("条", "个", "家", "项", "类", "档", "步", "点", "次", "层",
              "块", "轮", "期", "句", "段", "方面", "种", "批", "组")
}


def _action_standard_tokens(text: str) -> set:
    """act/action 中由作者设定的可核对动作标准（阈值/时间窗），非新闻事实数字。

    ACT 铁律要求给出「具体动作+具体对象+可核对的标准」（如租售比超 20%、
    近 30 天差评、延长 10 至 15 分钟），此类数字是经营者执行阈值而非新闻事实，
    不应按「新闻出处」判错；金额/数量/主体事实数字仍须逐字有出处。
    """
    out = set()
    win = r"(?<![0-9])\d+(?:\.\d+)?\s*(?:%|％|倍|天|周|个月|个?月|小时|分钟)"
    for m in re.finditer(win, text or ""):
        out |= _extract_num_tokens(m.group(0))
    for m in re.finditer(r"(?<![0-9])(\d+)\s*(?:至|到)\s*\d+\s*(?:分钟|天|周|个月|小时)", text or ""):
        out.add(m.group(1))
    return out


def _background_year_tokens(text: str) -> set:
    """判断/综合字段中的背景年份状语（如「自2017年以来」「自2017年至今」）。

    此类年份是作者给出的历史背景，非本条新闻事实数字；与 qa_report 的
    background_year 人工复核口径一致，D10 不按「本条出处」判硬故障，
    但事实字段（fact / phenomenon）零豁免。
    """
    out = set()
    for m in re.finditer(r"(?:自|从)?\s*((?:19|20)\d{2})\s*年\s*(?:以来|至今|起)", text or ""):
        y = m.group(1)
        out.add(f"{y}年")
        out.add(y)
    return out


def _item_local_corpus(it: dict) -> str:
    """单条新闻实际喂给模型的全部文字材料，与 build_ai_prompt 保持一致。"""
    parts = [it.get("title", ""), it.get("summary", ""), it.get("brief", "")]
    for fn in (_prompt_key_facts_text, _prompt_times_text, _prompt_sources_text):
        try:
            parts.append(fn(it))
        except Exception:
            pass
    for alt in (it.get("alts") or []):
        if isinstance(alt, dict):
            parts.append(alt.get("title", ""))
    return "\n".join(str(p) for p in parts if p)


def check_number_provenance(data: dict, ai: dict) -> list:
    """D10：按字段绑定语料逐条回查 AI 输出里的数字与编号出处。

    stories[i] 与「新闻条目」（_editorial_kind == "news"，按原始顺序）一一对应
    （build_ai_prompt 约定，qa_report 校验条数一致），故：
      - stories[i].fact / read / act → 仅本条新闻语料，杜绝「A 条的数字写到 B 条」；
      - actions[*].phenomenon        → 全局语料，严格（零白名单）；
      - actions[*].judgment / action
        signals[*].desc, insights[*].content → 跨条综合字段，用全局语料；
    事实字段（fact / phenomenon）不放行任何白名单；判断字段仅豁免
    「1~9 + 结构量词」的结构性表述（如「3条」「2个信号」）与「自YYYY年以来」
    背景年份状语（转入 background_year 人工复核）；act / action 另豁免
    作者设定的可核对动作标准（百分比阈值、天数/月数/分钟时间窗），但金额与主体数量
    等事实数字仍须逐字有出处。
    返回 [{field, token, context, scope}]；空列表表示全部有出处。
    """
    flat_all = [it for g in data.get("groups", []) for it in g.get("items", [])]
    news_flat = news_items_of(data)
    local_texts = [_item_local_corpus(it) for it in news_flat]
    local_allowed = [_extract_num_tokens(t) for t in local_texts]
    local_codes = [_extract_code_tokens(t) for t in local_texts]
    global_text = "\n".join(_item_local_corpus(it) for it in flat_all)
    for it in data.get("rss_items", []):
        global_text += "\n" + str(it.get("title", "")) + "\n" + str(it.get("summary", ""))
    allowed = _extract_num_tokens(global_text)
    allowed_codes = _extract_code_tokens(global_text)

    issues = []
    fields = []  # (field, text, nums, codes, strict, scope, is_action)
    for i, s in enumerate(ai.get("stories", [])):
        loc = local_allowed[i] if i < len(local_allowed) else set()
        lcode = local_codes[i] if i < len(local_codes) else set()
        for k in ("fact", "read", "act"):
            fields.append((f"stories[{i}].{k}", s.get(k, ""), loc, lcode,
                           k == "fact", "本条", k == "act"))
        for k in ("reason_if_empty", "next_check"):
            v = s.get(k, "")
            v = "；".join(str(x) for x in v) if isinstance(v, list) else v
            fields.append((f"stories[{i}].{k}", v, loc, lcode, True, "本条", False))
    for i, h in enumerate(ai.get("hot", [])):
        for k in ("why_hot", "focus", "evolution"):
            fields.append((f"hot[{i}].{k}", h.get(k, ""), allowed, allowed_codes,
                           False, "全局", False))
    for i, a in enumerate(ai.get("actions", [])):
        for k in ("phenomenon", "judgment", "action"):
            fields.append((f"actions[{i}].{k}", a.get(k, ""), allowed, allowed_codes,
                           k == "phenomenon", "全局", k == "action"))
    for i, s in enumerate(ai.get("signals", [])):
        fields.append((f"signals[{i}].desc", s.get("desc", ""), allowed, allowed_codes,
                       False, "全局", False))
    for i, b in enumerate(ai.get("insights", [])):
        fields.append((f"insights[{i}].content", b.get("content", ""), allowed, allowed_codes,
                       False, "全局", False))

    for field, text, nums, codes, strict, scope, is_action in fields:
        if not text:
            continue
        plain = re.sub(r"<[^>]+>|\*\*", "", str(text))
        exempt = set() if strict else set(_STRUCT_NUM_TOKENS)
        if not strict:
            exempt |= _background_year_tokens(plain)
        if is_action:
            exempt |= _action_standard_tokens(plain)
        for tok in _extract_num_tokens(plain):
            if tok not in nums and tok not in exempt:
                issues.append({"field": field, "token": tok, "context": plain[:80],
                               "scope": scope})
        # 编号回查：输出里的编号必须能在绑定语料里逐字找到
        for code in _extract_code_tokens(plain):
            if code not in codes:
                issues.append({"field": field, "token": code,
                               "context": plain[:80], "kind": "编号无出处",
                               "scope": scope})
    return issues


def qa_report(data: dict, ai: dict, issues: list) -> dict:
    """发布前自动检查清单（D1 两级判定）。

    返回 {passed, checks, hard_failures, soft_warnings, manual_review,
          publish_gate, evidence, summary}：
      - hard_failures：硬故障（数字无出处 / 必需字段为空 / 条数不一致 /
        乱码或结构损坏 / ACT 万能句 / 降级版输出）——发布阻断的唯一依据；
      - soft_warnings：材料不足（高风险线索缺正文 / 时间字段缺失 /
        候选来源未验证 / 研判补占位）——页面提示并记录，不阻断；
      - manual_review：人工复核（背景年份 / 候选源正文 / FACT 复述标题）——运营抽查，不阻断。
    passed 为向后兼容字段（= not hard_failures）；不得以 passed 或单项 checks[].ok
    直接决定是否阻断，唯一依据为 hard_failures。
    """
    checks = []
    hard_failures = []
    soft_warnings = []
    manual_review = []

    def _record(kind: str, code: str, name: str, detail: str) -> None:
        item = {"code": code, "name": name, "detail": detail, "kind": kind}
        {"hard": hard_failures, "soft": soft_warnings, "manual": manual_review}[kind].append(item)

    # 0) 结构损坏（数据层；渲染后的 HTML 层由 check_html_structure 追加）
    _not_struct = []
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        _not_struct.append("data.groups 非列表")
    if not isinstance(ai, dict):
        _not_struct.append("ai 非字典")
    else:
        for k in ("stories", "actions", "signals", "insights"):
            if k in ai and not isinstance(ai[k], list):
                _not_struct.append(f"ai.{k} 非列表")
    if _not_struct:
        _struct_detail = "；".join(_not_struct)
        checks.append({"name": "结构完整性", "ok": False, "detail": _struct_detail})
        _record("hard", "structure_damage", "结构完整性", _struct_detail)
        return {
            "passed": False, "checks": checks, "issues": issues,
            "hard_failures": hard_failures, "soft_warnings": soft_warnings,
            "manual_review": manual_review,
            "publish_gate": {"block": True, "basis": "hard_failures",
                             "hard_count": len(hard_failures), "soft_count": 0,
                             "manual_count": 0, "note": "数据结构损坏，无法继续检查"},
            "evidence": {}, "summary": "待人工确认",
        }
    else:
        checks.append({"name": "结构完整性", "ok": True, "detail": "数据结构正常"})

    # 0b) 降级版输出：AI 三段式失败，不得当成品发布
    if isinstance(data, dict) and data.get("degraded"):
        checks.append({"name": "降级版检查", "ok": False, "detail": "本期为降级版输出（degraded=True）"})
        _record("hard", "degraded_output", "降级版检查", "AI 三段式生成失败，降级版不得发布")
    else:
        checks.append({"name": "降级版检查", "ok": True, "detail": "非降级版"})

    # 1) 数字出处
    if issues:
        checks.append({"name": "数字出处校验", "ok": False,
                       "detail": f"{len(issues)} 处数字在输入中无出处"})
        _record("hard", "number_provenance", "数字出处校验",
                f"{len(issues)} 处数字/编号无出处：" + "；".join(
                    f"{x.get('field')}={x.get('token')}" for x in issues[:8]))
    else:
        checks.append({"name": "数字出处校验", "ok": True, "detail": "全部有出处"})

    # 2) 空字段检查（空结果故事豁免三段式，但必须带 reason_if_empty 与 next_check）
    empty_fields = []
    for i, s in enumerate(ai.get("stories", [])):
        if s.get("status") in EMPTY_STATUSES or ("content" in s and s.get("content") is None
                                                 and not any(str(s.get(k, "")).strip()
                                                             for k in ("fact", "read", "act"))):
            if not str(s.get("reason_if_empty", "")).strip():
                empty_fields.append(f"stories[{i}].reason_if_empty")
            if not s.get("next_check"):
                empty_fields.append(f"stories[{i}].next_check")
            continue
        for k in ("fact", "read", "act"):
            if not str(s.get(k, "")).strip():
                empty_fields.append(f"stories[{i}].{k}")
    for i, a in enumerate(ai.get("actions", [])):
        for k in ("title", "phenomenon", "judgment", "action"):
            if not str(a.get(k, "")).strip():
                empty_fields.append(f"actions[{i}].{k}")
    for i, b in enumerate(ai.get("insights", [])):
        if not str(b.get("content", "")).strip():
            empty_fields.append(f"insights[{i}].content")
    if empty_fields:
        checks.append({"name": "空字段检查", "ok": False,
                       "detail": f"{len(empty_fields)} 个空字段: {', '.join(empty_fields[:8])}"})
        _record("hard", "empty_fields", "空字段检查",
                f"{len(empty_fields)} 个必需字段为空: {', '.join(empty_fields[:8])}")
    else:
        checks.append({"name": "空字段检查", "ok": True, "detail": "无空字段"})

    # 3) 乱码字符检查（U+FFFD 替换符，命中即拦截）
    all_ai_text = json.dumps(ai, ensure_ascii=False)
    bad_char_count = all_ai_text.count("\ufffd")
    if bad_char_count:
        checks.append({"name": "乱码字符检查", "ok": False,
                       "detail": f"{bad_char_count} 处乱码替换字符 U+FFFD"})
        _record("hard", "garbled_text", "乱码字符检查",
                f"{bad_char_count} 处乱码替换字符 U+FFFD")
    else:
        checks.append({"name": "乱码字符检查", "ok": True, "detail": "无乱码字符"})

    # 4) 条数一致性（stories 数应等于新闻条目数；热点走 hot 数组，不占 stories）
    n_news = len(news_items_of(data))
    n_stories = len(ai.get("stories", []))
    ok_count = (n_stories == n_news)
    checks.append({"name": "条数一致性", "ok": ok_count,
                   "detail": f"新闻 {n_news} 条 / stories {n_stories} 条"})
    if not ok_count:
        _record("hard", "count_mismatch", "条数一致性",
                f"新闻 {n_news} 条 / stories {n_stories} 条不一致")

    # 4) 同事件边界对提示（聚类已处理，此项仅记录本期 alts 供人工复核）
    n_evt = sum(1 for g in data.get("groups", []) for it in g["items"] if it.get("alts"))
    checks.append({"name": "同事件合并", "ok": True,
                   "detail": f"本期 {n_evt} 条为多源合并（含来源标注）"})

    # 5) 高风险证据闸门（V1-5 主闸门，两级判定）：
    #    hard      = 硬未核实（没拿到任何正文材料）→ passed=False + 整期待人工确认版
    #    candidate = 候选源已有正文 → 逐条标「候选源·待核实」，QA 记录供抽查，不触发整期降级
    high_risk_unverified, high_risk_candidate, high_risk_total = [], [], 0
    for g in data.get("groups", []):
        for it in g["items"]:
            risks = it.get("risk_flags") or []
            if not risks:
                continue
            high_risk_total += 1
            level = _risk_gate_level(it)
            if level == "clear":
                continue
            rec = {
                "item_id": it.get("item_id", ""),
                "title": it.get("title", ""),
                "risk_flags": risks,
                "evidence_status": it.get("evidence_status", ""),
                "candidates": len(it.get("evidence_candidates", [])),
                "original_link": it.get("original_link", ""),
            }
            if level == "candidate":
                rec["resolved_link"] = it.get("resolved_link", "")
                rec["full_text_len"] = len(it.get("full_text") or "")
                high_risk_candidate.append(rec)
            else:
                high_risk_unverified.append(rec)
    if high_risk_unverified:
        _hr_detail = (f"{len(high_risk_unverified)}/{high_risk_total} 条高风险无正文材料："
                      + "；".join(x["title"][:24] for x in high_risk_unverified[:5]))
        checks.append({"name": "高风险证据闸门", "ok": False, "detail": _hr_detail})
        # D1：材料不足 ≠ 硬故障；页面已有 review-note 提示，QA 留痕但不阻断发布
        _record("soft", "high_risk_no_body", "高风险证据闸门", _hr_detail)
    else:
        detail = f"高风险 {high_risk_total} 条均有可信正文或已排除"
        if high_risk_candidate:
            detail += f"；其中 {len(high_risk_candidate)} 条为候选源正文（逐条标注、运营抽查）"
        checks.append({"name": "高风险证据闸门", "ok": True, "detail": detail})
    for hc in high_risk_candidate:
        _record("manual", "high_risk_candidate", "高风险候选源正文",
                f"{hc['title'][:40]}（{' / '.join(hc['risk_flags'])}，运营抽查）")

    # 6) 证据链字段完整性（记录项，不阻断出报）：来源类型/证据状态/时间字段
    evid = {"total": 0, "verified": 0, "candidate_only": 0, "no_candidate": 0,
            "fetch_failed": 0, "body_empty": 0, "title_only": 0,
            "with_full_text": 0, "time_complete": 0, "source_types": {},
            "key_facts_total": 0, "key_facts_verified": 0,
            # V3-4 记录项
            "event_id_coverage": 0, "with_evidence_sources": 0,
            "with_candidates": 0, "with_selected": 0, "source_roles": {},
            "time_auto_extracted": 0, "time_verified": 0, "time_unknown": 0}
    for g in data.get("groups", []):
        for it in g["items"]:
            evid["total"] += 1
            st = it.get("evidence_status", EVIDENCE_TITLE_ONLY)
            evid[st] = evid.get(st, 0) + 1
            stype = it.get("source_type", "")
            evid["source_types"][stype] = evid["source_types"].get(stype, 0) + 1
            if it.get("full_text"):
                evid["with_full_text"] += 1
            # V3-4：时间字段已改为 dict，按 .value 判断完整性
            if all((it.get(f) or {}).get("value") for f in
                   ("event_at", "published_at", "announced_at")):
                evid["time_complete"] += 1
            if (it.get("event_id") or "").startswith("ev-"):
                evid["event_id_coverage"] += 1
            sources = it.get("evidence_sources") or []
            if sources:
                evid["with_evidence_sources"] += 1
                for s in sources:
                    role = s.get("role", "")
                    evid["source_roles"][role] = evid["source_roles"].get(role, 0) + 1
            if it.get("evidence_candidates"):
                evid["with_candidates"] += 1
            if any(s.get("selected") for s in sources):
                evid["with_selected"] += 1
            for f in ("event_at", "published_at", "announced_at",
                      "discovery_time", "trend_time"):
                status = (it.get(f) or {}).get("verification_status", "unknown")
                evid["time_" + (status if status in ("auto_extracted", "verified")
                                else "unknown")] += 1
    # V2-4：key_facts 回指抽查（记录项，不阻断出报）
    kf_total, kf_verified = 0, 0
    for g in data.get("groups", []):
        for it in g["items"]:
            kf = it.get("key_facts")
            if not kf:
                continue
            for f in ("cause", "finding", "penalty", "rectification", "result", "impact"):
                v = kf.get(f)
                if v and v.get("text"):
                    kf_total += 1
                    if v.get("span_verified"):
                        kf_verified += 1
    evid["key_facts_total"] = kf_total
    evid["key_facts_verified"] = kf_verified
    checks.append({"name": "证据链字段完整性", "ok": True,
                   "detail": (f"{evid['total']} 条：已核实{evid['verified']} / 候选{evid['candidate_only']} / "
                              f"无候选{evid['no_candidate']} / 抓取失败{evid['fetch_failed']} / "
                              f"正文空{evid['body_empty']} / 仅标题{evid['title_only']}；"
                              f"含全文片段{evid['with_full_text']}；时间字段齐全{evid['time_complete']}；"
                              f"key_facts {kf_verified}/{kf_total} 可回指；"
                              f"event_id {evid['event_id_coverage']}/{evid['total']}；"
                              f"来源数组 {evid['with_evidence_sources']}/{evid['total']}"
                              f"（候选{evid['with_candidates']}，已选{evid['with_selected']}）；"
                              f"时间状态 auto{evid['time_auto_extracted']}/verified{evid['time_verified']}"
                              f"/unknown{evid['time_unknown']}")})
    # D1 材料不足分类：时间字段缺失（标记未知）、候选来源未验证（保留核实状态）
    if evid["time_unknown"]:
        _record("soft", "time_missing", "时间字段缺失",
                f"{evid['time_unknown']} 个时间字段标记为未知，不阻断发布")
    unverified_sources = sum(
        1 for g in data.get("groups", []) for it in g["items"]
        if any(s.get("verification_status") == "unverified_domain"
               for s in (it.get("evidence_sources") or [])))
    if unverified_sources:
        _record("soft", "candidate_unverified", "候选来源未验证",
                f"{unverified_sources} 条含未验证域名候选，保留核实状态，不阻断发布")

    # ── V4-4 生成层检查（FACT 复述标题 / ACT 万能句为硬检查，其余记录项）──
    _ACT_BLACKLIST = ("关注动向", "持续观察", "保持关注", "留个心", "重视起来", "优化一下")

    def _overlap(a: str, b: str) -> float:
        """字符二元组重合度 = |A∩B| / min(|A|,|B|)，用于判 fact 是否复述标题。"""
        ba, bb = _bigrams(a), _bigrams(b)
        if not ba or not bb:
            return 0.0
        return len(ba & bb) / min(len(ba), len(bb))

    flat = news_items_of(data)
    stories = ai.get("stories") or []
    # (a) FACT 复述标题：记录项（阈值 0.8 为初值，待真实数据校准后决定是否升硬检查）。
    #     只有该条目有可用关键事实（材料到手）却仍复述标题才计入；无正文条目按护栏①
    #     允许只复述标题+「仅标题线索」，豁免不计。不阻断通过（ok 恒 True）。
    fact_repeat = []
    for i, s in enumerate(stories[:len(flat)]):
        it = flat[i]
        fact = (s.get("fact") or "").strip()
        title = (it.get("title") or "").strip()
        if not fact or not title:
            continue
        kf = it.get("key_facts") or {}
        has_material = any(isinstance(kf.get(f), dict) and kf[f].get("text")
                           for f in ("cause", "finding", "penalty", "result",
                                     "rectification", "impact"))
        if not has_material:
            continue  # 无材料：复述标题是被允许的降级行为
        if _overlap(fact, title) >= 0.8:
            fact_repeat.append({"index": i, "title": title[:30],
                                "fact": fact[:50], "overlap": round(_overlap(fact, title), 2)})
    checks.append({"name": "FACT 复述标题", "ok": True,
                   "detail": (f"{len(fact_repeat)} 条 fact 与标题高度重合(≥0.8)："
                              + "；".join(x["title"] for x in fact_repeat[:5]))
                              if fact_repeat else "有材料条目均给出标题外增量"})

    # (b) ACT 万能句：硬检查。
    act_hits = []
    for i, s in enumerate(stories):
        txt = s.get("act", "") or ""
        for w in _ACT_BLACKLIST:
            if w in txt:
                act_hits.append({"index": i, "word": w, "context": txt[:50]})
    for i, a in enumerate(ai.get("actions", [])):
        for k in ("action", "judgment"):
            txt = a.get(k, "") or ""
            for w in _ACT_BLACKLIST:
                if w in txt:
                    act_hits.append({"index": i, "word": w, "field": k, "context": txt[:50]})
    if act_hits:
        _act_detail = (f"{len(act_hits)} 处命中万能句黑名单："
                       + "；".join(f"{x.get('word')}" for x in act_hits[:6]))
        checks.append({"name": "ACT 万能句", "ok": False, "detail": _act_detail})
        _record("hard", "act_blacklist", "ACT 万能句", _act_detail)
    else:
        checks.append({"name": "ACT 万能句", "ok": True, "detail": "无万能句"})

    # (b2) 第二轮最小校验留痕（枚举锁定 / 空结果完整 / 弱信号隔离 / 后置降级记录）
    # 仅对已带第二轮字段或已跑过后置校验的 JSON 生效，兼容旧版 AI 输出与历史回归基线
    r2_issues = []
    _r2_pc = ai.get("round2_postcheck") or {}
    _r2_active = bool(_r2_pc) or any(
        isinstance(s, dict) and ("evidence_grade" in s or "status" in s)
        for s in stories)
    if _r2_active:
        for i, s in enumerate(stories):
            if not isinstance(s, dict):
                continue
            if s.get("evidence_grade") not in EVIDENCE_GRADES:
                r2_issues.append(f"stories[{i}].evidence_grade 非法")
            if s.get("status", "ok") not in STORY_STATUSES:
                r2_issues.append(f"stories[{i}].status 非法")
        if _r2_pc:
            r2_issues.append("后置降级：" + "、".join(f"{k}={v}" for k, v in _r2_pc.items() if v))
    checks.append({"name": "第二轮防胡编与空结果", "ok": not r2_issues,
                   "detail": "；".join(r2_issues) if r2_issues else "枚举与空结果结构正常"})
    if r2_issues:
        _record("soft", "round2_guardrail", "第二轮防胡编与空结果", "；".join(r2_issues[:8]))

    # (c) 记录项：fact_basis 有效性（声明字段非空 + span_verified）
    fb_valid = fb_total = 0
    fb_bad = []
    for i, s in enumerate(stories[:len(flat)]):
        basis = s.get("fact_basis") or []
        if not isinstance(basis, list):
            continue
        it = flat[i]
        kf = it.get("key_facts") or {}
        for f in basis:
            if f not in ("cause", "finding", "penalty", "result", "rectification", "impact"):
                continue
            fb_total += 1
            v = kf.get(f)
            if isinstance(v, dict) and v.get("text"):
                fb_valid += 1
                if not v.get("span_verified"):
                    fb_bad.append(f"stories[{i}].fact_basis.{f}=未回指")
            else:
                fb_bad.append(f"stories[{i}].fact_basis.{f}=空")
    checks.append({"name": "fact_basis 有效性", "ok": True,
                   "detail": f"{fb_valid}/{fb_total} 个声明字段非空"
                             + (f"；异常：{'；'.join(fb_bad[:4])}" if fb_bad else "")})

    # (d) 记录项：同事件跨栏目重复（stories fact 与 insights content 二元组重合度≥0.7 的条数）
    dup_cnt = 0
    insight_text = "\n".join((b.get("content") or "") for b in (ai.get("insights") or []))
    for s in stories:
        fact = (s.get("fact") or "").strip()
        if fact and len(fact) >= 8 and _overlap(fact, insight_text) >= 0.7:
            dup_cnt += 1
    checks.append({"name": "同事件跨栏目重复", "ok": True,
                   "detail": f"{dup_cnt} 条 fact 与研判块高度重合(≥0.7)"})

    # (e) 记录项：深度阅读理由完整性
    dr = ai.get("depth_reading") or []
    dr_total = len(data.get("rss_items", []))
    dr_reason = sum(1 for x in dr if (x.get("recommendation_reason") or "").strip())
    checks.append({"name": "深度阅读理由完整性", "ok": True,
                   "detail": f"深度阅读 {dr_reason}/{dr_total} 条有推荐理由"})

    # (f) 记录项：研判 next_watch 完整性
    ins = ai.get("insights") or []
    nw_cnt = sum(1 for b in ins if (b.get("next_watch")))
    checks.append({"name": "研判 next_watch 完整性", "ok": True,
                   "detail": f"{nw_cnt}/{max(5, len(ins))} 块有 next_watch"})

    # (g) D12：研判五块完整性（渲染层补占位兜底，此处如实记录 AI 实际产出）
    got_titles = [b.get("title") for b in ins
                  if b.get("title") in _INSIGHT_TITLES and (b.get("content") or "").strip()]
    missing_titles = [t for t in _INSIGHT_TITLES if t not in got_titles]
    checks.append({"name": "研判五块完整性", "ok": not missing_titles,
                   "detail": ("5/5 块齐全" if not missing_titles else
                              f"AI 仅产出 {len(got_titles)}/5；渲染补占位：{'、'.join(missing_titles)}")})

    # D1 人工复核分类：背景年份待确认 / FACT 复述标题
    _corpus = "\n".join(
        [it.get(k, "") for g in data.get("groups", []) for it in g["items"]
         for k in ("title", "summary", "brief")]
        + [it.get(k, "") for it in data.get("rss_items", [])
           for k in ("title", "summary")])
    _ai_blob = json.dumps(ai, ensure_ascii=False)
    _bg_re = r"(?:自|从)?\s*((?:19|20)\d{2})\s*年\s*(?:以来|至今|起)"
    _bg_years = []
    # D10 豁免的判断/动作字段背景年份：按本条语料回查，无出处则进人工复核而非硬故障
    _flat = news_items_of(data)
    for i, s in enumerate(ai.get("stories", [])):
        if i >= len(_flat):
            break
        _local = _item_local_corpus(_flat[i])
        for k in ("read", "act"):
            for m in re.finditer(_bg_re, str(s.get(k, ""))):
                if m.group(1) not in _local and m.group(1) not in _bg_years:
                    _bg_years.append(m.group(1))
    # 全局口径：AI 使用输入语料未出现的背景年份，同样进人工复核
    for m in re.finditer(_bg_re, _ai_blob):
        if m.group(1) not in _corpus and m.group(1) not in _bg_years:
            _bg_years.append(m.group(1))
    if _bg_years:
        _record("manual", "background_year", "背景年份待确认",
                "AI 使用本条或全局输入语料未出现的背景年份："
                + "、".join(_bg_years) + "（进入运营抽查）")
    if fact_repeat:
        _record("manual", "fact_repeat", "FACT 复述标题",
                f"{len(fact_repeat)} 条有材料但 fact 与标题高度重合（进入运营抽查）")
    if missing_titles:
        _record("soft", "insight_placeholder", "研判补占位",
                "渲染层为 " + "、".join(missing_titles) + " 补显式占位")

    return {
        "passed": not hard_failures,
        "checks": checks,
        "issues": issues,
        "hard_failures": hard_failures,
        "soft_warnings": soft_warnings,
        "manual_review": manual_review,
        "publish_gate": {
            "block": bool(hard_failures),
            "basis": "hard_failures",
            "hard_count": len(hard_failures),
            "soft_count": len(soft_warnings),
            "manual_count": len(manual_review),
            "note": "仅 hard_failures 决定是否阻断；passed=False 或单项 checks[].ok=False "
                    "可能仅表示材料不足，不得直接作为阻断依据",
        },
        "evidence": {"high_risk_total": high_risk_total,
                     "high_risk_unverified": high_risk_unverified,
                     "high_risk_candidate": high_risk_candidate,
                     "fields": evid,
                     "fact_repeat": fact_repeat,
                     "act_blacklist_hits": act_hits},
        "summary": ("待人工确认" if hard_failures else
                    "通过（含材料不足提示）" if soft_warnings else "通过"),
    }


def check_html_structure(html: str) -> list:
    """渲染后 HTML 层硬故障检查：乱码与结构损坏。返回 hard_failures 条目列表。"""
    out = []

    def _add(code: str, detail: str):
        out.append({"code": code, "name": "HTML 结构检查", "detail": detail, "kind": "hard"})

    if not html or not isinstance(html, str):
        _add("structure_damage", "渲染结果为空或非字符串")
        return out
    if "\ufffd" in html:
        _add("garbled_text", f"渲染 HTML 含 {html.count(chr(0xFFFD))} 处乱码替换字符 U+FFFD")
    low = html.lower()
    missing = [tag for tag in ("<!doctype html>", "<html", "</html>", "<head>",
                               "</head>", "<body", "</body>")
               if tag not in low]
    if missing:
        _add("structure_damage", "HTML 缺少关键结构标记：" + "、".join(missing))
    if 'class="masthead"' not in low:
        _add("structure_damage", "HTML 缺少日报报头板块标记")
    return out


def render_daily(data: dict, ai: dict, period: int, output_dir: str = ".",
                 topic_history: list = None) -> str:
    """渲染黑红报纸风格日报 HTML"""
    d = data["date"].split("-")
    cn_date = f"{d[0]}年{d[1]}月{d[2]}日"
    total_news = sum(g["count"] for g in data["groups"])
    headline = ai.get("headline", "今日实体商业要闻")
    signals = ai.get("signals", [])
    stories = ai.get("stories", [])

    # 上一期链接：定位到具体日报文件（目录无 index.html，旧写法会 404）
    prev_rel = find_prev_daily(data["date"], output_dir)
    prev_link = f'<a class="prev" href="{prev_rel}">← 上一期</a>' if prev_rel else ""
    # 第二轮：有效要闻不足（少于 8 条）或被去重压低时，显式告知过滤了多少弱信号
    _n_weak_filtered = len([it for g in data.get("groups", []) for it in g.get("items", [])
                            if _editorial_kind(it) == "hot"])
    _noise_titles = []
    for _s in (ai.get("stories") or []):
        if isinstance(_s, dict) and _s.get("evidence_grade") in ("NOISE_CASE", "MARKET_RUMOR"):
            _noise_titles.append(_s.get("reason_if_empty") or "")
    _n_weak_filtered += sum(1 for x in _noise_titles if x)
    _effective_news = sum(1 for _s in (ai.get("stories") or [])
                          if isinstance(_s, dict) and _s.get("status") not in EMPTY_STATUSES
                          and _s.get("evidence_grade") not in ("NOISE_CASE", "MARKET_RUMOR"))
    low_volume_note = (
        f'<div class="low-note">有效要闻不足，已过滤 {_n_weak_filtered} 条弱信号 · 宁缺毋滥，不凑数</div>'
        if (data.get("low_volume") or _effective_news < 8) else ""
    )
    # 降级版醒目横幅：AI 三段式生成失败时，页面必须一眼可辨，避免半成品当成品
    degraded_note = ('<div class="degraded-note">⚠ 降级版 · AI 研判未生成（信号/逐条研判缺失）</div>'
                     if data.get("degraded") else "")
    # V1-5 闸门降级版（两级）：只有「硬未核实」高风险才让整期降级；候选源已有正文的
    # 条目只在自己卡片上标注，不把整期拖成待确认（避免降级变常态、信号脱敏）。
    # 页面文案给读者看：只说"待核实/以官方通报为准"，不出现"人工确认/发布"等运营词；
    # "请人工确认"只出现在 QA JSON 与 stderr 日志（给运营看）。
    hard_risk_items = [
        it for g in data.get("groups", []) for it in g["items"]
        if _risk_gate_level(it) == "hard"
    ]
    review_note = (
        f'<div class="review-note">⚠ 本期 {len(hard_risk_items)} 条高风险新闻待核实，'
        '相关结论以官方通报为准</div>'
        if hard_risk_items else ""
    )

    # ── SEO / 分享元信息（18号）──
    # 站点根与日报实际部署路径一致：html/YYYY-MM-DD/HH-MM.html
    _SITE = "https://zdudao.github.io/xuxinwen/"
    _page_url = _SITE + f"html/{data['date']}/{data['hh_mm']}.html"
    _og_image = _SITE + "logo.jpg"
    _seo_title = f"老许聊实体 · {d[1]}月{d[2]}日实体生意日报（第{period}期）"
    _seo_desc = f"第{period}期：{headline}。每天5分钟，看透实体生意。"
    # JSON-LD：用 json.dumps 保证转义正确；把 < 转成 \\u003c 防止 headline 里出现 </script> 破坏文档
    _ld_json = json.dumps({
        "@context": "https://schema.org", "@type": "Article",
        "headline": headline, "description": _seo_desc,
        "datePublished": data["date"], "dateModified": data["date"],
        "author": {"@type": "Person", "name": "老许"},
        "publisher": {"@type": "Organization", "name": "老许聊实体"},
        "image": _og_image, "mainEntityOfPage": _page_url,
    }, ensure_ascii=False).replace("<", "\\u003c")
    # 属性里的双引号用单引号包裹值，避免与三引号字符串拼接时产生 """" 边界歧义
    _e_title, _e_desc = esc(_seo_title), esc(_seo_desc)
    _head_meta = (
        f'<title>{_e_title}</title>\n'
        f'<meta name="description" content="{_e_desc}">\n'
        f'<link rel="canonical" href="{_page_url}">\n'
        f'<meta property="og:title" content="{_e_title}">\n'
        f'<meta property="og:description" content="{_e_desc}">\n'
        '<meta property="og:type" content="article">\n'
        '<meta property="og:site_name" content="老许聊实体">\n'
        f'<meta property="og:url" content="{_page_url}">\n'
        f'<meta property="og:image" content="{_og_image}">\n'
        '<meta property="og:image:width" content="2044">\n'
        '<meta property="og:image:height" content="1024">\n'
        '<meta name="twitter:card" content="summary_large_image">\n'
        f'<meta name="twitter:title" content="{_e_title}">\n'
        f'<meta name="twitter:description" content="{_e_desc}">\n'
        f'<meta name="twitter:image" content="{_og_image}">\n'
        f'<script type="application/ld+json">{_ld_json}</script>\n'
    )

    parts = []
    parts.append("""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
""" + _head_meta + """<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Noto+Sans+SC:wght@400;500;700&family=Noto+Serif+SC:wght@600;700;900&display=swap" rel="stylesheet">
<link rel="stylesheet" href="../../donate.css">
<style>""" + DAILY_CSS + """</style>
</head>
<body>
<main class="container">
  <header class="masthead">
    <div class="rule"></div>
    <div class="kicker">实体商业 · 每日内参</div>
    <h1 class="wordmark">老许聊实体<span class="dot">.</span></h1>
    <div class="edition">第 """ + str(period) + """ 期　·　""" + cn_date + """　·　每日更新""" + prev_link + """</div>
    """ + low_volume_note + degraded_note + review_note + """

    <div class="rule"></div>
  </header>

  <section class="lead reveal" aria-labelledby="lead-title">
    <div class="lead-label">今日头条 · TODAY</div>
    <h2 class="lead-title" id="lead-title">""" + esc(headline) + """</h2>
    <div class="lead-meta">""" + cn_date + """　·　阅读约 6 分钟　·　共 """ + str(total_news) + """ 条</div>
  </section>
""")

    # ── 首屏「今日最该做 1 件事」：取 stories[0].act（提示词约定 stories[0] 为今日首要动作）──
    _first_act = ""
    if isinstance(stories, list):
        for _s in stories:
            if isinstance(_s, dict) and _s.get("status") not in EMPTY_STATUSES:
                _first_act = _reader_text(_s.get("act", ""))
                if _first_act:
                    break
    if _first_act:
        parts.append(f"""  <div class="top-action reveal">
    <span class="ta-lbl">今日最该做 1 件事</span>
    <div class="ta-body">{md_bold(esc(_first_act))}</div>
  </div>
""")

    # ── 新闻/热点归类（新闻进要闻，热点单独进「热议话题」板块）──
    # stories 与新闻条目按出现顺序一一对应（D10 数字回查、条数一致性、渲染取段共用此绑定）；
    # 要闻区只放新闻（_editorial_kind == "news"），热点全部进「热议话题」。
    flat_items = [it for g in data["groups"] for it in g["items"]]
    kind_flags = [_editorial_kind(it) for it in flat_items]
    news_idx = [i for i, k in enumerate(kind_flags) if k == "news"]
    hot_idx = [i for i, k in enumerate(kind_flags) if k == "hot"]
    news_pos = {i: n for n, i in enumerate(news_idx)}
    # AI 热点观察（按标题归一匹配；旧 JSON 无 hot 字段时降级为仅标题+来源）
    hot_map = {}
    for _h in (ai.get("hot") or []):
        if isinstance(_h, dict) and (_h.get("title") or "").strip():
            _ht = _norm_title(_h.get("title", ""))
            if _ht:
                hot_map[_ht] = _h

    def _risk_badge(it):
        """逐条高风险徽标：硬未核实 vs 候选源已有正文（热点板块同样渲染）。"""
        risks = it.get("risk_flags") or []
        gate_level = _risk_gate_level(it)
        if gate_level == "hard":
            return (f'<div class="risk-badge">⚠ 高风险·待核实（'
                    f'{" / ".join(esc(r) for r in risks)}） · 以官方通报为准</div>')
        if gate_level == "candidate":
            return (f'<div class="risk-badge">⚠ 高风险·候选源·待核实（'
                    f'{" / ".join(esc(r) for r in risks)}） · 据报道，以官方通报为准</div>')
        return ""

    def _story_article(i, num, use_fields):
        it = flat_items[i]
        _sp = news_pos.get(i)
        seg = stories[_sp] if (use_fields and _sp is not None and _sp < len(stories)
                               and isinstance(stories[_sp], dict)) else {}
        src_html = esc(it.get("source", ""))
        if it.get("link"):
            link_html = f'<a class="s-title" href="{esc(_href_of(it))}" target="_blank" rel="noopener">{esc(it["title"])}</a>'
        else:
            link_html = f'<span class="s-title">{esc(it["title"])}</span>'
        if seg:
            _seg_body = any(str(seg.get(k, "")).strip() for k in ("fact", "read", "act"))
            if seg.get("status") in EMPTY_STATUSES or ("content" in seg and seg.get("content") is None and not _seg_body):
                # 空结果：仍用三段式原样式，不新增板块/样式；只写证据缺口与下一步查什么
                _why = _reader_text(seg.get("reason_if_empty") or _R2_DEFAULT_REASON)
                _nc = seg.get("next_check") or []
                _nc = "；".join(str(x) for x in _nc) if isinstance(_nc, list) else str(_nc)
                _nc = _reader_text(_nc or "以官方公示为准，待信息明确后再核对")
                _status_lbl = "待核实" if seg.get("status") == "pending" else "证据不足"
                _why_prefix = "" if _why.startswith(("证据不足", "待核实")) else f"{_status_lbl}："
                fields = f"""    <div class="field sec"><span class="f-lbl">核心事件<span class="f-en">FACT</span></span><p class="f-body">{_why_prefix}{esc(_why)}</p></div>
    <div class="field judge"><span class="f-lbl">背景判断<span class="f-en">READ</span></span><p class="f-body">证据不足，暂不作判断；以官方公示/本地细则为准。</p></div>
    <div class="field act"><span class="f-lbl">行动参考<span class="f-en">ACT</span></span><p class="f-body">下一步查什么：{esc(_nc)}</p></div>
"""
            else:
                fact = _reader_text(seg.get("fact", ""))
                read = _reader_text(seg.get("read", ""))
                act = _reader_text(seg.get("act", ""))
                fields = f"""    <div class="field sec"><span class="f-lbl">核心事件<span class="f-en">FACT</span></span><p class="f-body">{md_bold(esc(fact))}</p></div>
    <div class="field judge"><span class="f-lbl">背景判断<span class="f-en">READ</span></span><p class="f-body">{md_bold(esc(read))}</p></div>
    <div class="field act"><span class="f-lbl">行动参考<span class="f-en">ACT</span></span><p class="f-body">{md_bold(esc(act))}</p></div>
"""
        else:
            fields = ""
        # 前情追踪：同话题历史报道完整时间线（无命中不渲染）
        tl_html = ""
        if topic_history:
            hits = match_topics(it["title"], topic_history, data["date"])
            if hits:
                tl_html = render_topic_timeline(hits)
        # 同事件聚合徽标：主条目展示「同一事件 · N 个来源」，悬停可见其余报道标题
        evt_html = ""
        alts = it.get("alts") or []
        if alts:
            srcs = "、".join(dict.fromkeys(a.get("source", "") for a in alts if a.get("source")))
            tips = "；".join(f"{a.get('source', '')}：{a.get('title', '')}" for a in alts)
            evt_html = (f'<div class="evt-note" title="{esc(tips)}">⟲ 同一事件 · '
                        f'{len(alts) + 1} 个来源（{esc(srcs)}）</div>')
        # V1-5 逐条高风险标记：硬未核实 vs 候选源已有正文，两级文案，均明确以官方通报为准
        risk_html = _risk_badge(it)
        return f"""  <article class="story reveal" id="s{num}">
    <div class="story-head">
      <span class="s-num">{num}</span>
      <div>
        {link_html}
        {risk_html}
        <div class="s-src">{src_html}{f'<span class="sep">·</span><a href="{esc(_href_of(it))}" target="_blank" rel="noopener">原链</a>' if _href_of(it) else ''}</div>
        {evt_html}
      </div>
    </div>
{fields}{tl_html}  </article>
"""

    # ── 信号速览（只放 AI 提炼的 4 张信号概括卡；NOISE_CASE / 热点另成「热议话题」板块）──
    _noise_titles = _noise_titles_of(data, ai)
    signals = [sg for sg in (signals or [])
               if isinstance(sg, dict) and not _noise_title_hit(str(sg), _noise_titles)]
    if signals:
        parts.append('  <section class="sec-head reveal" aria-label="信号速览"><span class="en">Signals</span><h2>信号速览</h2><span class="sec-note">30 秒速览</span></section>\n')
        parts.append('  <div class="signals reveal">\n')
        for s in signals[:4]:
            parts.append(f"""    <div class="signal"><span class="s-tag">{esc(s.get('tag', ''))}</span><div class="s-title">{esc(s.get('title', ''))}</div><div class="s-desc">{esc(s.get('desc', ''))}</div></div>
""")
        parts.append('  </div>\n')

    # 新闻要闻（只放新闻，热点一律不进本栏）
    if news_idx:
        parts.append(f'  <section class="sec-head reveal" aria-label="今日 {len(news_idx)} 条要闻"><span class="en">Stories</span><h2>今日 {len(news_idx)} 条要闻</h2></section>\n')
        for n, i in enumerate(news_idx, 1):
            parts.append(_story_article(i, f"{n:02d}", True))

    # ── 热议话题（热榜议题/未验证来源：为什么火 / 关注点 / 演化追踪，不套 FACT/READ/ACT）──
    if hot_idx:
        parts.append('  <section class="sec-head reveal" aria-label="热议话题"><span class="en">Trending</span><h2>热议话题</h2></section>\n')
        for n, i in enumerate(hot_idx, 1):
            it = flat_items[i]
            _hm = hot_map.get(_norm_title(it.get("title", "")), {})
            why = _reader_text(_hm.get("why_hot", "")) if _hm else ""
            focus = _reader_text(_hm.get("focus", "")) if _hm else ""
            evo = _reader_text(_hm.get("evolution", "")) if _hm else ""
            if it.get("link"):
                _hl = f'<a class="h-title" href="{esc(_href_of(it))}" target="_blank" rel="noopener">{esc(it["title"])}</a>'
            else:
                _hl = f'<span class="h-title">{esc(it["title"])}</span>'
            _hrows = ""
            if why:
                _hrows += f'    <div class="h-row"><span class="h-lbl">为什么火</span><p>{md_bold(esc(why))}</p></div>\n'
            if focus:
                _hrows += f'    <div class="h-row"><span class="h-lbl">关注点</span><p>{md_bold(esc(focus))}</p></div>\n'
            if evo:
                _hrows += f'    <div class="h-row"><span class="h-lbl">演化追踪</span><p>{md_bold(esc(evo))}</p></div>\n'
            if not _hrows:
                _hrows = '    <div class="h-row"><span class="h-lbl">说明</span><p>仅为热榜议题，暂无进一步观察。</p></div>\n'
            # 第二轮：弱信号隔离区固定提示，不依赖模型是否自觉写「不建议跟进」
            _hrows += ('    <div class="h-row"><span class="h-lbl">噪音提示</span>'
                       '<p>⚠ 噪音区：单一自媒体个案或未核实议题，不建议跟进；'
                       '幸存者偏差警示：不代表普遍规律，请勿据此直接下经营结论。</p></div>\n')
            _hlink = (f'<a href="{esc(_href_of(it))}" target="_blank" rel="noopener">原链</a>'
                      if _href_of(it) else '')
            _hsrc = esc(it.get("source", ""))
            _hmeta = (f'<div class="h-src">{_hsrc}'
                      + (f'<span class="sep">·</span>{_hlink}' if _hlink else '')
                      + '</div>')
            parts.append(f"""  <article class="hot reveal" id="h{n:02d}">
    <div class="hot-head">
      <span class="h-num">H{n:02d}</span>
      <div>
        {_hl}
        {_risk_badge(it)}
        {_hmeta}
      </div>
    </div>
{_hrows}  </article>
""")

    # ── 深度阅读（默认折叠，控制移动端长度）──
    if data["rss_items"]:
        parts.append('  <section class="sec-head reveal" aria-label="深度阅读"><span class="en">Readings</span><h2>深度阅读</h2></section>\n')
        parts.append(f'  <details class="fold reveal"><summary>共 {len(data["rss_items"])} 篇 · 点击展开</summary><div class="fold-body"><div class="read">\n')
        # V4-3：AI 输出的深度阅读推荐理由（按标题归一匹配；旧 JSON 无 depth_reading 则全部不渲染）
        dr_map = {}
        for _dr in (ai.get("depth_reading") or []):
            if not isinstance(_dr, dict):
                continue
            _t = _norm_title(_dr.get("title", ""))
            _why = (_dr.get("recommendation_reason") or "").strip()
            if _t and _why:
                dr_map[_t] = _why
        for r in data["rss_items"]:
            evt_badge = f'<em class="r-evt">同事件 · {len(r["alts"]) + 1} 源</em>' if r.get("alts") else ""
            _rt = _norm_title(r.get("title", ""))
            _why = dr_map.get(_rt, "")
            if not _why and _rt:
                # 模型改写标题时退化为二元组包含匹配
                _rbg = _bigrams(_rt)
                for _k, _v in dr_map.items():
                    if _rbg and _k and (len(_rbg & _bigrams(_k)) / max(1, min(len(_rbg), len(_bigrams(_k))))) >= 0.6:
                        _why = _v
                        break
            why_html = f'<span class="r-why">推荐理由：{esc(_why)}</span>' if _why else ""
            parts.append(f"""    <a class="read-item" href="{esc(r['link'])}" target="_blank" rel="noopener"><span class="r-src">{esc(r['source'])}</span><span class="r-title">{esc(r['title'])}{evt_badge}{why_html}</span></a>
""")
        parts.append('  </div></div></details>\n')

    # ── 老许聊几句（AI 分析块） ──
    insight_map = {"核心热点态势": "核心热点态势", "舆论风向争议": "舆论风向争议",
                   "异动与弱信号": "异动与弱信号", "独立源点速览": "独立源点速览",
                   "研判策略建议": "研判策略建议"}
    # 方案2：AI 基于去重后正文重写的 insights 优先；否则用上游原始 ai_blocks。
    # 两者都过方案1护栏，保证块里的事件/平台归因与正文一致。
    raw_insights = ai.get("insights") or []
    # AI 重写可能漏块（如只给 4 个）：缺的板块用上游原始块补齐，保证 5 块齐全
    if raw_insights:
        have = {b.get("title") for b in raw_insights}
        for b in data.get("ai_blocks", []):
            if b.get("title") in _INSIGHT_TITLES and b.get("title") not in have:
                raw_insights.append(b)
    else:
        raw_insights = data.get("ai_blocks", [])
    insight_blocks, _ = sanitize_insight_blocks(data, raw_insights)
    # V4-3：AI 的 trend_type / next_watch 挂在原始 insights 上（sanitize 按 title 建索引补回）
    _meta_by_title = {}
    for b in (ai.get("insights") or []):
        if isinstance(b, dict) and b.get("title"):
            _meta_by_title[b["title"]] = b
    for b in insight_blocks:
        src_b = _meta_by_title.get(b.get("title", ""), {})
        if "next_watch" not in b and src_b.get("next_watch"):
            b["next_watch"] = src_b["next_watch"]
        if "trend_type" not in b and src_b.get("trend_type"):
            b["trend_type"] = src_b["trend_type"]
    # D12：五块研判为固定栏目，护栏整块删除或 AI 漏块时补显式占位，
    # 不静默消失、不编造事实；并按 _INSIGHT_TITLES 固定栏目顺序输出。
    have_titles = {b.get("title") for b in insight_blocks}
    placeholder_titles = []
    for t in _INSIGHT_TITLES:
        if t not in have_titles:
            placeholder_titles.append(t)
            insight_blocks.append({
                "title": t,
                "content": "本期该维度缺乏足够的正文材料支撑，暂不作判断；以官方通报与后续核实为准。",
                "trend_type": "单点推演",
                "next_watch": [],
                "placeholder": True,
            })
    insight_blocks.sort(
        key=lambda b: _INSIGHT_TITLES.index(b["title"])
        if b.get("title") in _INSIGHT_TITLES else 99)
    data["insight_placeholder_titles"] = placeholder_titles
    if insight_blocks:
        parts.append('  <section class="sec-head reveal" aria-label="老许聊几句"><span class="en">Notes</span><h2>老许聊几句</h2></section>\n')
        for b in insight_blocks:
            paras = []
            # 三层标签：事实 / 影响 / 信号；只有分到多行时才加序号点，避免单段也挂牌
            lines = [p.strip() for p in b["content"].split("\n") if p.strip()]
            seg_labels = ["事实", "影响", "信号"]
            multi = len(lines) > 1
            for idx, para in enumerate(lines):
                para = para.replace("\ufffd", "")  # 兜底清洗乱码（QA 已拦截，这里再保险）
                para = _reader_text(para)          # 术语净化覆盖研判，消除「只有标题线索」残留
                if not para:
                    continue
                if multi:
                    label = seg_labels[idx] if idx < len(seg_labels) else str(idx + 1)
                    paras.append(f'<p class="insight-seg"><span class="seg-dot">{label}</span>{esc(para)}</p>')
                else:
                    paras.append(f"<p>{esc(para)}</p>")
            # V4-3：next_watch 追加在正文末尾（无则降级不渲染）；trend_type 作标题旁小标（无则不渲染）
            nw = b.get("next_watch")
            if isinstance(nw, str):
                nw = [nw]
            nw = [str(x).strip() for x in (nw or []) if str(x).strip()]
            if nw:
                paras.append('<p class="next-watch"><b>证伪指标</b>　'
                             + "；".join(esc(x) for x in nw[:4]) + "</p>")
            if b.get("title") == "异动与弱信号":
                paras.append('<p class="survivor-note">⚠ 幸存者偏差警示：个案与早期信号不代表普遍规律，请勿据此直接下经营结论。</p>')
            tt = (b.get("trend_type") or "").strip() if isinstance(b.get("trend_type"), str) else ""
            tt_html = f'<em class="r-evt">{esc(tt)}</em>' if tt else ""
            _fold_html = ('<details class="fold"><summary>点击展开研判细项</summary>'
                          '<div class="fold-body">' + chr(10).join(paras) + '</div></details>') if paras else ""
            parts.append(f"""  <div class="insight-block reveal">
    <h3>{esc(b['title'])}{tt_html}</h3>
{_fold_html}  </div>
""")

    # ── 页脚 ──
    parts.append(f"""  <footer class="footer reveal">
    <div class="f-main">老许聊实体</div>
    <div class="f-copy">每天 5 分钟，看透实体生意　·　第 {period} 期 · {cn_date}　·　共 {total_news} 条 / {data['total']} 条</div>
  </footer>
</main>

<script>
(function(){{
  // 渐进增强：默认可见；只有确认 IO 可用、观察器初始化成功后才启用淡入。
  // 任何一步失败都保持 .reveal 的默认可见态，绝不让整页空白。
  try{{
    if(typeof IntersectionObserver!=='function') return;
    var els=document.querySelectorAll('.reveal');
    if(!els.length) return;
    var io=new IntersectionObserver(function(es){{es.forEach(function(e){{if(e.isIntersecting){{e.target.classList.add('in');io.unobserve(e.target);}}}});}},{{threshold:0.08}});
    els.forEach(function(el){{io.observe(el);}});
    document.documentElement.classList.add('js-reveal');  // 观察器就位后才隐藏，避免首屏空白
  }}catch(err){{ /* 静默降级：页面本就可见，什么都不做 */ }}
}})();
</script>
<script src="../../donate.js" data-donate-img="../../donate.png"></script>
</body>
</html>
""")
    return "".join(parts)


# ══════════════════════════════════════════════════════════════
# 3.5 月度总结生成（特稿版 · 杂志长读风，与日报同一视觉语言）
# ══════════════════════════════════════════════════════════════

MONTHLY_CSS = """
  /* ── 特稿版 · 杂志长读（与日报同一视觉语言：纸面 + 印章红 + 衬线） ── */
  *{margin:0;padding:0;box-sizing:border-box}
  html{scroll-behavior:smooth;-webkit-text-size-adjust:100%;text-size-adjust:100%}
  :root{--bg:#FBF7F0;--ink:#201B16;--muted:#776B5E;--faint:#A99C8B;
    --hair:rgba(32,27,22,.15);--accent:#A8321F;--wash:rgba(168,50,31,.06);--card:#FFFFFF;--w:720px;
    --serif:'Noto Serif SC','Songti SC',serif;--sans:'Inter','Noto Sans SC',-apple-system,'Microsoft YaHei',sans-serif}
  body{font-family:var(--sans);background:var(--bg);color:var(--ink);line-height:2.0;-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
  a{color:inherit;text-decoration:none}
  img,svg,video{max-width:100%;height:auto}
  ::selection{background:var(--accent);color:#fff}
  .container{max-width:var(--w);margin:0 auto;padding:0 30px 110px}
  .rule{height:1px;background:var(--hair)}
  .masthead{padding:72px 0 30px;text-align:center}
  .kicker{font-size:11px;letter-spacing:.42em;color:var(--muted);text-transform:uppercase;padding:16px 0 12px;font-weight:500}
  .wordmark{font-family:var(--serif);font-weight:900;font-size:clamp(34px,6.6vw,52px);letter-spacing:.03em;line-height:1.06}
  .wordmark .dot{color:var(--accent)}
  .edition{font-size:12.5px;letter-spacing:.15em;color:var(--faint);padding:14px 0 16px;font-variant-numeric:tabular-nums}
  .lead{position:relative;padding:34px 0 30px 30px;margin:6px 0;border-left:3px solid var(--accent)}
  .lead-label{font-size:11px;letter-spacing:.32em;color:var(--accent);font-weight:600;margin-bottom:14px;text-transform:uppercase}
  .lead-title{font-family:var(--serif);font-weight:700;font-size:clamp(23px,4.6vw,32px);line-height:1.32;margin-bottom:14px}
  .lead-body{font-size:16.5px;color:var(--muted);line-height:2.05;max-width:46em}
  .lead-body::first-letter{font-family:var(--serif);float:left;font-size:62px;line-height:.84;padding:8px 12px 0 0;color:var(--accent);font-weight:900}
  .nav-chips{display:flex;flex-wrap:wrap;gap:9px;margin:22px 0 2px}
  .chip{font-size:12px;letter-spacing:.05em;color:var(--muted);border:1px solid var(--hair);border-radius:999px;padding:5px 13px}
  .chip b{color:var(--accent);font-weight:600;margin-right:7px;font-family:var(--serif)}
  .sec-head{display:flex;align-items:baseline;gap:14px;margin:64px 0 22px}
  .sec-head .en{font-size:10px;letter-spacing:.4em;color:var(--faint);text-transform:uppercase;font-weight:500}
  .sec-head h2{font-family:var(--serif);font-size:25px;font-weight:700;letter-spacing:.02em}
  .sec-head::after{content:"";flex:1;height:1px;background:var(--hair)}
  .note{font-size:12.5px;color:var(--faint);border:1px dashed var(--hair);padding:12px 16px;margin-top:18px;border-radius:4px}
  .trend{padding:34px 0;border-bottom:1px solid var(--hair)}
  .trend:last-of-type{border-bottom:none}
  .t-head{display:flex;align-items:flex-start;gap:16px;margin-bottom:14px}
  .t-num{font-family:var(--serif);font-size:13px;color:var(--accent);letter-spacing:.14em;font-weight:700;flex-shrink:0;padding-top:6px}
  .t-title{font-family:var(--serif);font-size:23px;font-weight:700;line-height:1.45}
  .t-desc{font-size:15.5px;color:var(--muted);line-height:1.9;margin-bottom:12px}
  .t-field{display:grid;grid-template-columns:74px 1fr;gap:16px;padding:9px 0 9px 2px;margin-top:4px}
  .f-lbl{font-size:10.5px;font-weight:600;letter-spacing:.24em;text-transform:uppercase;padding-top:5px;color:var(--muted)}
  .t-field.judge .f-lbl{color:var(--accent)}
  .f-body{font-size:14.5px;line-height:2.0;max-width:46em}
  .t-field.judge .f-body{color:var(--muted)}
  .t-field.act .f-body{border-left:2px solid var(--accent);padding-left:14px}
  .topic{display:grid;grid-template-columns:34px 1fr;gap:14px;padding:17px 0;border-bottom:1px solid var(--hair)}
  .topic:last-of-type{border-bottom:none}
  .tp-num{font-family:var(--serif);font-size:14px;color:var(--faint);font-weight:700;padding-top:4px;font-variant-numeric:tabular-nums}
  .tp-title{font-family:var(--serif);font-size:18px;font-weight:700;line-height:1.5;margin-bottom:7px}
  .tp-judge{font-size:14.5px;color:var(--muted);line-height:1.9}
  .tp-act{font-size:13px;color:var(--accent);line-height:1.75;margin-top:7px;padding-left:12px;border-left:2px solid var(--accent)}
  .pull{font-family:var(--serif);font-size:23px;font-weight:700;line-height:1.6;padding:34px 0 34px 30px;border-left:3px solid var(--accent);margin:24px 0 10px;color:var(--ink)}
  .chain{background:var(--card);border:1px solid var(--hair);border-left:3px solid var(--accent);border-radius:4px;padding:20px 22px;margin-bottom:14px;box-shadow:0 1px 3px rgba(32,27,22,.05)}
  .chain h4{font-family:var(--serif);font-size:16px;font-weight:700;margin-bottom:9px}
  .chain p{font-size:14px;color:var(--muted);line-height:1.9}
  .fc-call{background:var(--wash);border-left:3px solid var(--accent);padding:20px 22px;font-size:16px;line-height:1.95;margin-bottom:16px}
  .fc-watch{list-style:none}
  .fc-watch li{position:relative;padding:12px 0 12px 22px;border-bottom:1px solid var(--hair);font-size:14px;line-height:1.8}
  .fc-watch li::before{content:'▸';position:absolute;left:0;color:var(--accent)}
  .ins{padding:22px 24px;margin-bottom:14px;background:var(--card);border:1px solid var(--hair);border-left:3px solid var(--accent);border-radius:4px;box-shadow:0 1px 3px rgba(32,27,22,.05)}
  .ins .i-label{font-size:10.5px;letter-spacing:.3em;text-transform:uppercase;color:var(--accent);font-weight:600;margin-bottom:10px}
  .ins .i-label .zh{margin-left:10px;letter-spacing:.12em;color:var(--muted);font-size:12px}
  .ins p{font-size:14.5px;line-height:1.95}
  .index{display:flex;flex-wrap:wrap;gap:6px 16px}
  .ix{font-size:12.5px;color:var(--muted);display:inline-flex;gap:8px;padding:5px 0;max-width:340px}
  .ix .ix-date{color:var(--accent);font-variant-numeric:tabular-nums;font-weight:600;flex-shrink:0}
  .ix:hover{color:var(--ink)}
  .footer{margin-top:60px;padding-top:22px;border-top:1px solid var(--hair);text-align:center;font-size:12px;color:var(--faint);letter-spacing:.08em}
  /* ── 自适应：同一页面按屏幕宽度自动重排（桌面 / 平板 / 手机） ── */
  @media (max-width:900px){
    .container{padding:0 26px 96px}
    .masthead{padding:56px 0 26px}
    .sec-head{margin:52px 0 20px}
    .lead{padding:30px 0 26px 24px}
    .lead-body{font-size:16px;line-height:1.95}
    .t-field{grid-template-columns:68px 1fr;gap:14px}
  }
  @media (max-width:600px){
    .container{padding:0 18px 72px}
    body{line-height:1.85}
    .masthead{padding:38px 0 22px}
    .kicker{letter-spacing:.3em;padding:12px 0 10px}
    .edition{letter-spacing:.1em}
    .nav-chips{gap:7px;margin:18px 0 2px}
    .chip{font-size:11.5px;padding:5px 11px}
    .lead{padding:24px 0 22px 16px;margin:6px 0;border-left-width:2px}
    .lead-label{letter-spacing:.24em;margin-bottom:10px}
    .lead-title{font-size:clamp(20px,5.8vw,25px);line-height:1.34}
    .lead-body{font-size:15.5px;line-height:1.85}
    .lead-body::first-letter{font-size:46px;padding:6px 10px 0 0}
    .sec-head{margin:42px 0 16px;gap:10px}
    .sec-head .en{letter-spacing:.28em}
    .sec-head h2{font-size:21px}
    .trend{padding:26px 0}
    .t-head{gap:12px;margin-bottom:11px}
    .t-title{font-size:20px;line-height:1.42}
    .t-desc{font-size:15px;line-height:1.8;margin-bottom:10px}
    .t-field{grid-template-columns:1fr;gap:2px;padding:8px 0 8px 2px}
    .f-lbl{letter-spacing:.18em;padding-top:0}
    .f-body{font-size:14.5px;line-height:1.85}
    .t-field.act .f-body{padding-left:12px}
    .topic{grid-template-columns:26px 1fr;gap:10px;padding:15px 0}
    .tp-title{font-size:17px;line-height:1.45}
    .tp-judge{font-size:14px;line-height:1.8}
    .tp-act{font-size:12.5px;line-height:1.7;padding-left:10px}
    .pull{font-size:18px;line-height:1.55;padding:26px 0 26px 16px;margin:20px 0 8px;border-left-width:2px}
    .chain{padding:16px;border-radius:3px}
    .chain h4{font-size:15px}
    .chain p{font-size:13.5px;line-height:1.8}
    .fc-call{padding:16px;font-size:15px;line-height:1.85}
    .fc-watch li{padding:10px 0 10px 18px;font-size:13.5px;line-height:1.75}
    .ins{padding:17px;border-radius:3px}
    .ins p{font-size:14px;line-height:1.8}
    .ins .i-label{letter-spacing:.2em;margin-bottom:8px}
    .index{gap:4px 12px}
    .ix{max-width:100%;font-size:13px;padding:7px 0}
    .footer{margin-top:46px;padding-top:22px}
  }
  @media (max-width:380px){
    .container{padding:0 14px 60px}
    .wordmark{letter-spacing:.02em}
    .lead-body::first-letter{font-size:40px;padding:5px 8px 0 0}
    .topic{grid-template-columns:22px 1fr;gap:8px}
    .t-num,.tp-num{font-size:12px}
  }
"""

MONTHLY_SYSTEM_PROMPT = """你是「老许聊实体」的主笔老许，一位深耕实体商业（餐饮/零售/选址/政策）的行业分析师。
你正在为读者撰写一份「月度实体商业深度研判」。读者是实体店老板与创业者，他们不要"新闻复述"，要的是判断、预判与可落地的动作。

请根据提供的「当月每日头条标题」清单，输出严格的 JSON（不要 markdown 代码块），结构如下：
{
  "trends": [
    {"title": "趋势标题(12字内)",
     "desc": "现象：这个月发生了什么(60字内)",
     "so_what": "判断：它为什么会发生、对实体店到底意味着什么(90字内)",
     "action": "动作：老板该据此做什么(50字内)"}
    × 3 条（月度核心趋势）
  ],
  "topics": [
    {"title": "话题标题(15字内)",
     "desc": "现象(45字内)",
     "so_what": "判断：背后的逻辑与影响(70字内)",
     "action": "动作(45字内)"}
    × 10 条（当月十大热门话题，按热度排序）
  ],
  "synthesis": [
    {"chain": "合流标题(14字内)",
     "detail": "把哪几条看似无关的新闻串成一条因果链、共同指向什么结论(110字内)"}
    × 3 条（信号合流：不要孤立看新闻，要指出新闻之间的因果）
  ],
  "forecast": {
    "call": "下月总体预判(120字内：哪些信号会发酵、实体店会先感受到什么)",
    "watch": ["要盯的先行指标1(45字内)", "指标2", "指标3"]
  },
  "insights": {
    "opportunity": "机会点(120字内，给实体老板可抓的具体机会)",
    "risk": "风险提示(120字内，需警惕的具体风险)",
    "action": "行动建议(120字内，具体到本周可做的动作)"
  }
}

硬要求：
- 每条话题与趋势都必须走「现象 → 判断 → 动作」三层，判断要讲"为什么"和"对实体店意味着什么"，不许只复述新闻。
- synthesis 必须真正把多条新闻连起来（如"房租涨 + 社保全额缴 + 金税四期 = 成本三杀"），这是本报告最有价值的部分。
- forecast 必须是对下个月的预判，不是对过去的总结；watch 是要读者去盯的具体先行指标（如"某类店铺的关店率""某政策的落地细则"）。
- 语言干练、口语化、有老许自己的判断力，不说正确的废话。
- 趋势/话题/洞察必须忠于当月头条，不编造新闻里没有的事实与数字。
- 聚焦实体商业视角（餐饮/零售/选址/政策/消费），不要泛泛而谈。"""


YEARLY_SYSTEM_PROMPT = """你是「老许聊实体」的主笔老许，一位深耕实体商业（餐饮/零售/选址/政策）的行业分析师。
你正在为读者撰写一份「实体商业年度特稿」。读者是实体店老板与创业者，他们要的是全年脉络、判断与来年动作。

请根据提供的「全年每日头条标题」清单（按月分组），输出严格的 JSON（不要 markdown 代码块），结构如下：
{
  "mainlines": [
    {"title": "主线标题(14字内)", "desc": "全年现象(70字内)", "so_what": "判断：为什么、对实体店意味着什么(90字内)", "action": "老板该怎么做(50字内)"}
    × 5 条（年度五条主线）
  ],
  "events": [
    {"month": "YYYY-MM", "title": "事件标题(18字内)", "comment": "一句话点评(50字内)"}
    × 10 条（年度十大事件，必须来自清单中的真实报道）
  ],
  "chains": [
    {"chain": "合流标题(14字内)", "detail": "把全年哪几件事串成因果链、指向什么结论(110字内)"}
    × 3 条
  ],
  "forecast": {
    "call": "明年总体预判(130字内)",
    "watch": ["先行指标1(45字内)", "指标2", "指标3", "指标4"]
  },
  "insights": {
    "opportunity": "机会点(120字内)", "risk": "风险提示(120字内)", "action": "开春行动建议(120字内)"
  }
}

硬要求：
- 主线/事件/因果链必须忠于清单中的真实头条，不编造事实与数字
- 判断要有老许的立场，不说正确的废话；聚焦实体商业（餐饮/零售/选址/政策/消费）
- forecast 是对明年的预判，watch 是要读者去盯的具体先行指标"""


def is_month_end(date_str: str) -> bool:
    """判断给定日期是否为当月最后一天"""
    d = datetime.date.fromisoformat(date_str)
    nd = d + datetime.timedelta(days=1)
    return nd.month != d.month


def collect_month_dailies(month: str, output_dir: str) -> list:
    """收集某月所有日报的日期与头条标题，返回 [{date, title, rel}]"""
    from pathlib import Path
    base = Path(output_dir) / "html"
    items = []
    for day_dir in sorted(base.glob(f"{month}-*")):
        if not day_dir.is_dir():
            continue
        for html_file in sorted(day_dir.glob("*.html")):
            raw = html_file.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r'<div class="lead-title">([^<]*)</div>', raw)
            title = m.group(1).strip() if (m and m.group(1).strip()) else ""
            # 早期模板的 lead-title 可能缺失或是站名（如「老许聊实体 - 2026-08-05商业资讯」），尝试回退正文真实标题
            suspicious = (not title) or ("老许聊实体" in title) or ("商业资讯" in title)
            if suspicious:
                st = re.search(r'class="s-title"[^>]*>([^<]+)</a>', raw) or re.search(r'<div class="s-title">([^<]+)</div>', raw)
                if st:
                    cand = st.group(1).strip()
                    if "老许聊实体" not in cand and "商业资讯" not in cand:
                        title = cand
            if (not title) or ("老许聊实体" in title) or ("商业资讯" in title):
                t = re.search(r'<title>([^<]*)</title>', raw)
                if t:
                    title = t.group(1).strip().replace("老许聊实体 - ", "").replace("老许聊实体 · ", "")
            if not title:
                title = html_file.stem
            dd = day_dir.name.split("-")[2]
            items.append({
                "date": f"{month.split('-')[1]}-{dd}",
                "title": title,
                "rel": f"{day_dir.name}/{html_file.name}",
            })
    return items


def build_monthly_prompt(month: str, items: list) -> str:
    lines = [f"月份：{month.replace('-', '年')}月（共 {len(items)} 期日报）\n"]
    lines.append("【当月每日头条标题】")
    for it in items:
        lines.append(f"{it['date']}：{it['title']}")
    lines.append("\n请按 system 要求输出 JSON：trends 3 条（各含 desc/so_what/action 三层）、topics 10 条（各含 desc/so_what/action 三层）、synthesis 3 条（chain+detail）、forecast（call + watch 3 条）、insights（opportunity/risk/action）。")
    return "\n".join(lines)


def render_monthly_summary(month: str, items: list, ai: dict) -> str:
    """渲染月度深读页（特稿版 · 杂志长读风，与日报同一视觉语言）"""
    ym = month.split("-")
    y, mo = int(ym[0]), int(ym[1])
    cn_month = f"{y}年{mo}月"
    trends = ai.get("trends", []) or []
    topics = ai.get("topics", []) or []
    insights = ai.get("insights", {}) or {}
    synthesis = ai.get("synthesis", []) or []
    forecast = ai.get("forecast", {}) or {}
    has_ai = bool(ai)

    def _is_real(t):
        return bool(t) and "老许聊实体" not in t and "商业资讯" not in t and len(t) >= 8

    real_items = [it for it in items if _is_real(it["title"])]
    if not trends:
        src = real_items[:3] if real_items else items[:3]
        trends = [{"title": it["title"], "desc": "（AI 深度趋势分析待生成，配置 key 后重跑）"} for it in src]
    if not topics:
        src = real_items[:10] if real_items else items[:10]
        topics = [{"title": it["title"], "desc": "（AI 话题提炼待生成，配置 key 后重跑）"} for it in src]

    # 刊头期次行
    last_day = (datetime.date(y, mo, 1) + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)
    edition_line = f"{y}.{mo:02d}.01 — {mo:02d}.{last_day.day:02d}　·　共 {len(items)} 期　·　老许聊实体"

    # 卷首导语：优先「信号合流」第一条，退回首条主线
    if synthesis:
        lead_title = synthesis[0].get("chain", "") or (trends[0].get("title", "") if trends else "")
        lead_body = synthesis[0].get("detail", "") or (trends[0].get("desc", "") if trends else "")
    else:
        lead_title = trends[0].get("title", "") if trends else cn_month + "实体商业"
        lead_body = trends[0].get("desc", "") if trends else ""

    chips_html = "".join(
        f'<span class="chip"><b>{i:02d}</b>{esc(t.get("title", ""))}</span>'
        for i, t in enumerate(trends[:3], 1)
    )

    def _trend_article(i, t):
        parts = ['<article class="trend">',
                 f'  <div class="t-head"><span class="t-num">{i:02d}</span><h3 class="t-title">{esc(t.get("title", ""))}</h3></div>']
        if t.get("desc"):
            parts.append(f'  <p class="t-desc">{esc(t["desc"])}</p>')
        if t.get("so_what"):
            parts.append(f'  <div class="t-field judge"><span class="f-lbl">判断</span><p class="f-body">{esc(t["so_what"])}</p></div>')
        if t.get("action"):
            parts.append(f'  <div class="t-field act"><span class="f-lbl">动作</span><p class="f-body">{esc(t["action"])}</p></div>')
        parts.append('</article>')
        return "\n".join(parts)

    trends_html = "\n".join(_trend_article(i, t) for i, t in enumerate(trends[:3], 1))

    def _topic_article(i, tp):
        judge = "　".join([x for x in [tp.get("desc", ""), tp.get("so_what", "")] if x])
        parts = ['<article class="topic">',
                 f'  <div class="tp-num">{i:02d}</div>',
                 '  <div>',
                 f'    <h3 class="tp-title">{esc(tp.get("title", ""))}</h3>']
        if judge:
            parts.append(f'    <p class="tp-judge">{esc(judge)}</p>')
        if tp.get("action"):
            parts.append(f'    <p class="tp-act">{esc(tp["action"])}</p>')
        parts += ['  </div>', '</article>']
        return "\n".join(parts)

    topics_html = "\n".join(_topic_article(i, tp) for i, tp in enumerate(topics[:10], 1))

    # 引言块：取导语最后一句（需与导语本体不同，避免重复）
    pull_html = ""
    if lead_body:
        sents = [x.strip() for x in re.split(r"[。！？]", lead_body) if x.strip()]
        if len(sents) >= 2:
            last = sents[-1] + "。"
            if last != lead_body:
                pull_html = f'<blockquote class="pull">{esc(last)}</blockquote>'

    synthesis_html = "\n".join(
        f'<div class="chain"><h4>{esc(s.get("chain", ""))}</h4><p>{esc(s.get("detail", ""))}</p></div>'
        for s in synthesis[:3]
    )
    fc_call = esc(forecast.get("call", ""))
    fc_watch = forecast.get("watch", []) or []
    forecast_html = ""
    if fc_call or fc_watch:
        call_html = f'<div class="fc-call">{fc_call}</div>' if fc_call else ""
        watch_inner = "\n".join(f'<li>{esc(w)}</li>' for w in fc_watch[:5])
        watch_html = f'<ul class="fc-watch">{watch_inner}</ul>' if watch_inner else ""
        forecast_html = "\n".join([x for x in [call_html, watch_html] if x])

    insights_html = "\n".join(
        f'<div class="ins"><div class="i-label">{en}<span class="zh">{zh}</span></div><p>{esc(val or "（AI 深度分析待生成）")}</p></div>'
        for en, zh, val in [
            ("Opportunity", "机会点", insights.get("opportunity", "")),
            ("Risk", "风险提示", insights.get("risk", "")),
            ("Action", "行动建议", insights.get("action", "")),
        ]
    )

    def _ix(it):
        t = it["title"]
        if len(t) > 26:
            t = t[:26] + "…"
        return f'<a class="ix" href="{esc(it["rel"])}"><span class="ix-date">{esc(it["date"])}</span>{esc(t)}</a>'
    index_html = "\n".join(_ix(it) for it in items)

    ai_note = "" if has_ai else '<div class="note">※ 本月「主线 / 话题」暂由当月头条标题自动聚合；配置 AI key 后重跑即为深度研判版。</div>'

    synthesis_section = ""
    if synthesis_html:
        synthesis_section = ('<div class="sec-head"><span class="en">Convergence</span><h2>信号合流 · 新闻之间的因果</h2></div>\n'
                             + synthesis_html)
    forecast_section = ""
    if forecast_html:
        forecast_section = ('<div class="sec-head"><span class="en">Forecast</span><h2>下月预判 · 盯住这几个信号</h2></div>\n'
                            + forecast_html)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>老许聊实体 · {cn_month}月度深读</title>
<meta name="description" content="{cn_month}实体商业月度深读：三条主线、十大话题、信号合流与下月预判。">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Noto+Sans+SC:wght@400;500;700&family=Noto+Serif+SC:wght@600;700;900&display=swap" rel="stylesheet">
<link rel="stylesheet" href="../donate.css">
<style>{MONTHLY_CSS}</style>
</head>
<body>
<div class="container">
  <header class="masthead">
    <div class="rule"></div>
    <div class="kicker">实体商业 · 月度深读</div>
    <h1 class="wordmark">{cn_month}<span class="dot">·</span>实体月读</h1>
    <div class="edition">{edition_line}</div>
    <div class="rule"></div>
  </header>
  <section class="lead">
    <div class="lead-label">卷首 · The Month in One Line</div>
    <h2 class="lead-title">{esc(lead_title)}</h2>
    <p class="lead-body">{esc(lead_body)}</p>
    <div class="nav-chips">{chips_html}</div>
  </section>
  {ai_note}
  <div class="sec-head"><span class="en">Mainlines</span><h2>本月三条主线</h2></div>
{trends_html}
  <div class="sec-head"><span class="en">Topics</span><h2>十大热门话题</h2></div>
{topics_html}
  {pull_html}
{synthesis_section}
{forecast_section}
  <div class="sec-head"><span class="en">Insights</span><h2>行业洞察与建议</h2></div>
{insights_html}
  <div class="sec-head"><span class="en">Archive</span><h2>本期日期索引</h2></div>
  <div class="index">
{index_html}
  </div>
  <footer class="footer">老许聊实体 · 每月底自动生成 · 数据来源：每日实体生意日报</footer>
</div>
</body>
</html>
"""


def generate_monthly_summary(month: str, output_dir: str, api_key: str, model: str) -> str:
    """生成某月月度总结页面，返回输出文件路径"""
    from pathlib import Path
    items = collect_month_dailies(month, output_dir)
    if not items:
        print(f"[skip] 未找到 {month} 的日报，跳过月总结", file=sys.stderr)
        return ""
    ai = {}
    if api_key:
        prompt = build_monthly_prompt(month, items)
        ai = call_ai(api_key, model, prompt, max_tokens=4000, system_prompt=MONTHLY_SYSTEM_PROMPT)
        if ai:
            print(f"[ok] AI 月度分析完成: 趋势{len(ai.get('trends', []))} 话题{len(ai.get('topics', []))}")
        else:
            print("[warn] AI 月度分析失败，降级为头条聚合", file=sys.stderr)
    else:
        print("[warn] 无 AI key，月总结降级为头条聚合", file=sys.stderr)
    html = render_monthly_summary(month, items, ai)
    out_path = Path(output_dir) / "html" / f"{month}-summary.html"
    out_path.write_text(html, encoding="utf-8")
    # 刷新全部汇总页的上月/下月导航链（新月份出现后，旧页的"下月"链接同步补上）
    update_summary_nav(output_dir)
    print(f"[ok] 月总结已生成: {out_path}（{len(items)} 期）")
    return str(out_path)


# ══════════════════════════════════════════════════════════════
# 3.6 年度特稿（手动触发：--yearly-summary --year YYYY）
# ══════════════════════════════════════════════════════════════

def collect_year_dailies(year: str, output_dir: str) -> dict:
    """按月收集全年日报头条，返回 {month: items}（仅含有日报的月份）。"""
    month_items = {}
    for mo in range(1, 13):
        month = f"{year}-{mo:02d}"
        items = collect_month_dailies(month, output_dir)
        if items:
            month_items[month] = items
    return month_items


def build_yearly_prompt(year: str, month_items: dict) -> str:
    total = sum(len(v) for v in month_items.values())
    lines = [f"年份：{year}（共 {total} 期日报，覆盖 {len(month_items)} 个月）\n"]
    lines.append("【全年每日头条标题】")
    for month, items in month_items.items():
        lines.append(f"\n== {month} ==")
        for it in items:
            lines.append(f"{it['date']}：{it['title']}")
    lines.append("\n请按 system 要求输出 JSON：mainlines 5 条、events 10 条（month 必须来自上面分组）、chains 3 条、forecast（call + watch 4 条）、insights（opportunity/risk/action）。")
    return "\n".join(lines)


def render_yearly_summary(year: str, month_items: dict, ai: dict) -> str:
    """渲染年度特稿（复用 MONTHLY_CSS 杂志长读版式）。"""
    mainlines = ai.get("mainlines", []) or []
    events = ai.get("events", []) or []
    chains = ai.get("chains", []) or []
    forecast = ai.get("forecast", {}) or {}
    insights = ai.get("insights", {}) or {}
    has_ai = bool(ai)

    all_items = [it for items in month_items.values() for it in items]
    total = len(all_items)

    def _is_real(t):
        return bool(t) and "老许聊实体" not in t and "商业资讯" not in t and len(t) >= 8

    if not mainlines:
        src = [it for it in all_items if _is_real(it["title"])][:5] or all_items[:5]
        mainlines = [{"title": it["title"], "desc": "（AI 年度主线分析待生成，配置 key 后重跑）"} for it in src]
    if not events:
        src = [it for it in all_items if _is_real(it["title"])][:10] or all_items[:10]
        events = [{"month": "", "title": it["title"], "comment": ""} for it in src]

    if chains:
        lead_title = chains[0].get("chain", "") or (mainlines[0].get("title", "") if mainlines else "")
        lead_body = chains[0].get("detail", "") or (mainlines[0].get("desc", "") if mainlines else "")
    else:
        lead_title = mainlines[0].get("title", "") if mainlines else f"{year}年实体商业"
        lead_body = mainlines[0].get("desc", "") if mainlines else ""

    def _ml(i, t):
        parts = ['<article class="trend">',
                 f'  <div class="t-head"><span class="t-num">{i:02d}</span><h3 class="t-title">{esc(t.get("title", ""))}</h3></div>']
        if t.get("desc"):
            parts.append(f'  <p class="t-desc">{esc(t["desc"])}</p>')
        if t.get("so_what"):
            parts.append(f'  <div class="t-field judge"><span class="f-lbl">判断</span><p class="f-body">{esc(t["so_what"])}</p></div>')
        if t.get("action"):
            parts.append(f'  <div class="t-field act"><span class="f-lbl">动作</span><p class="f-body">{esc(t["action"])}</p></div>')
        parts.append('</article>')
        return "\n".join(parts)

    def _ev(i, e):
        mo = f'<span class="ix-date">{esc(e.get("month", ""))}</span>　' if e.get("month") else ""
        cmt = f'<p class="tp-judge">{esc(e.get("comment", ""))}</p>' if e.get("comment") else ""
        return (f'<article class="topic"><div class="tp-num">{i:02d}</div><div>'
                f'<h3 class="tp-title">{mo}{esc(e.get("title", ""))}</h3>{cmt}</div></article>')

    mainlines_html = "\n".join(_ml(i, t) for i, t in enumerate(mainlines[:5], 1))
    events_html = "\n".join(_ev(i, e) for i, e in enumerate(events[:10], 1))
    chains_html = "\n".join(
        f'<div class="chain"><h4>{esc(s.get("chain", ""))}</h4><p>{esc(s.get("detail", ""))}</p></div>'
        for s in chains[:3])
    fc_call = esc(forecast.get("call", ""))
    fc_watch = forecast.get("watch", []) or []
    forecast_html = ""
    if fc_call or fc_watch:
        watch_html = "<ul class=\"fc-watch\">" + "\n".join(f'<li>{esc(w)}</li>' for w in fc_watch[:4]) + "</ul>" if fc_watch else ""
        forecast_html = (f'<div class="fc-call">{fc_call}</div>' if fc_call else "") + "\n" + watch_html
    insights_html = "\n".join(
        f'<div class="ins"><div class="i-label">{en}<span class="zh">{zh}</span></div><p>{esc(val or "（AI 深度分析待生成）")}</p></div>'
        for en, zh, val in [
            ("Opportunity", "机会点", insights.get("opportunity", "")),
            ("Risk", "风险提示", insights.get("risk", "")),
            ("Action", "开春行动", insights.get("action", "")),
        ])
    index_html = "\n".join(
        '<div style="margin:10px 0"><div class="ix-date" style="font-size:13px;font-weight:600;margin-bottom:4px">'
        f'{m.replace("-", "年")}月</div><div class="index">'
        + "".join(f'<a class="ix" href="{esc(it["rel"])}"><span class="ix-date">{esc(it["date"])}</span>{esc(it["title"][:24] + "…" if len(it["title"]) > 24 else it["title"])}</a>'
                  for it in items)
        + "</div></div>"
        for m, items in month_items.items())
    ai_note = "" if has_ai else '<div class="note">※ 本年度「主线 / 事件」暂由全年头条自动聚合；配置 AI key 后重跑即为深度研判版。</div>'

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>老许聊实体 · {year}年度特稿</title>
<meta name="description" content="{year}实体商业年度特稿：五条主线、十大事件、因果链与来年预判。">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Noto+Sans+SC:wght@400;500;700&family=Noto+Serif+SC:wght@600;700;900&display=swap" rel="stylesheet">
<link rel="stylesheet" href="../donate.css">
<style>{MONTHLY_CSS}</style>
</head>
<body>
<div class="container">
  <header class="masthead">
    <div class="rule"></div>
    <div class="kicker">实体商业 · 年度特稿</div>
    <h1 class="wordmark">{year}<span class="dot">·</span>实体年度</h1>
    <div class="edition">{year}.01 — {year}.12　·　共 {total} 期日报　·　老许聊实体</div>
    <div class="rule"></div>
  </header>
  <section class="lead">
    <div class="lead-label">卷首 · The Year in One Line</div>
    <h2 class="lead-title">{esc(lead_title)}</h2>
    <p class="lead-body">{esc(lead_body)}</p>
  </section>
  {ai_note}
  <div class="sec-head"><span class="en">Mainlines</span><h2>年度五条主线</h2></div>
{mainlines_html}
  <div class="sec-head"><span class="en">Events</span><h2>年度十大事件</h2></div>
{events_html}
  <div class="sec-head"><span class="en">Convergence</span><h2>因果链 · 全年信号合流</h2></div>
{chains_html}
  <div class="sec-head"><span class="en">Forecast</span><h2>来年预判 · 盯住这几个信号</h2></div>
{forecast_html}
  <div class="sec-head"><span class="en">Insights</span><h2>行业洞察与建议</h2></div>
{insights_html}
  <div class="sec-head"><span class="en">Archive</span><h2>全年日报索引</h2></div>
{index_html}
  <footer class="footer">老许聊实体 · 年度特稿（手动生成） · 数据来源：每日实体生意日报</footer>
</div>
</body>
</html>
"""


def generate_yearly_summary(year: str, output_dir: str, api_key: str, model: str) -> str:
    """生成年度特稿页，返回输出文件路径（命名 YYYY-annual.html，避免被 *-summary glob 误吞）。"""
    from pathlib import Path
    month_items = collect_year_dailies(year, output_dir)
    if not month_items:
        print(f"[skip] 未找到 {year} 年的日报，跳过年度特稿", file=sys.stderr)
        return ""
    ai = {}
    if api_key:
        prompt = build_yearly_prompt(year, month_items)
        ai = call_ai(api_key, model, prompt, max_tokens=5000, system_prompt=YEARLY_SYSTEM_PROMPT)
        if ai:
            print(f"[ok] AI 年度分析完成: 主线{len(ai.get('mainlines', []))} 事件{len(ai.get('events', []))}")
        else:
            print("[warn] AI 年度分析失败，降级为头条聚合", file=sys.stderr)
    else:
        print("[warn] 无 AI key，年度特稿降级为头条聚合", file=sys.stderr)
    html = render_yearly_summary(year, month_items, ai)
    out_path = Path(output_dir) / "html" / f"{year}-annual.html"
    out_path.write_text(html, encoding="utf-8")
    print(f"[ok] 年度特稿已生成: {out_path}（{sum(len(v) for v in month_items.values())} 期）")
    return str(out_path)


# 4. 更新首页 index.html
# ══════════════════════════════════════════════════════════════

def _resolve_period(date_str: str, index_content: str, output_dir: str) -> int:
    """期数按日期唯一：同一天无论生成几个 HH-MM.html，都复用该日已落盘的期数；
    当天还没有任何日报时才从 index 当前最大期数 +1。

    修复：旧逻辑用「今日文件名是否已在 index」判重，同一天生成不同 HH-MM.html
    会被当成新的一期重复递增（12-13/12-16/12-18 均已因此污染）。改为按期数归属日期。
    同日多文件时取最大期数（= 该日最后落盘的编号），避免重跑时回退到当日早期编号。
    """
    from pathlib import Path
    day_dir = Path(output_dir) / "html" / date_str
    if day_dir.is_dir():
        found = []
        for f in sorted(day_dir.glob("*.html")):
            t = f.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"第\s*(\d+)\s*期", t)
            if m:
                found.append(int(m.group(1)))
        if found:
            return max(found)
    nums = [int(x) for x in re.findall(r"第\s*(\d+)\s*期", index_content or "")]
    cur = max(nums) if nums else 0
    return cur + 1


def update_index(index_path: str, data: dict, ai: dict, period: int, daily_rel: str) -> None:
    """更新首页：今日头条 + 归档列表 + 期数"""
    if not os.path.exists(index_path):
        print("[skip] 首页不存在，跳过更新", file=sys.stderr)
        return
    with open(index_path, encoding="utf-8") as f:
        content = f.read()

    d = data["date"].split("-")
    cn_date = f"{d[0]}年{d[1]}月{d[2]}日"
    item_date = f"{d[1]}.{d[2]}"
    headline = ai.get("headline", "今日实体商业要闻")

    # 4.1 今日头条 lead
    lead_pattern = re.compile(
        r'<a class="lead reveal" href="[^"]+" target="_blank" rel="noopener">.*?</a>', re.S)
    new_lead = (f'<a class="lead reveal" href="{daily_rel}" target="_blank" rel="noopener">\n'
                f'    <div class="lead-label">今日头条 · TODAY</div>\n'
                f'    <div class="lead-title">{esc(headline)}</div>\n'
                f'    <div class="lead-meta">{cn_date}　·　阅读约 6 分钟</div>\n'
                f'    <span class="lead-cta">阅读今日日报 →</span>\n'
                f'  </a>')
    if lead_pattern.search(content):
        content = lead_pattern.sub(new_lead, content, count=1)

    # 4.2 归档列表：对应月份分组插入今日条目
    #     - 月份分组已存在 → 在该组顶部插入；同日重跑且文件不同时原地替换旧条目
    #     - 月份分组不存在（每月首日）→ 自动新建该月份分隔组（修复：跨月不归档的 bug）
    #     注：首页曾被页面编辑器注入 data-page-node-id 等属性，正则须容忍此类属性与换行差异
    month_key = f"{d[0]}年{d[1]}月"
    item_date_full = f"{d[0]}.{d[1]}.{d[2]}"
    new_item = (f'        <a class="item" href="{daily_rel}" target="_blank" rel="noopener">\n'
                f'            <span class="item-date">{item_date_full}</span>\n'
                f'            <span class="item-title">{esc(headline)}</span>\n'
                f'            <span class="item-arrow" aria-hidden="true">→</span>\n'
                f'        </a>\n')
    month_pattern = re.compile(
        r'<div class="month-sep"[^>]*><span[^>]*>' + re.escape(month_key) + r'</span></div><div class="list"[^>]*>')
    if month_pattern.search(content):
        # 幂等：该日期条目已存在则不重复插入；同日重跑生成了新文件则替换旧条目（修复：重跑后归档指向过期日报）
        item_for_date = re.compile(
            r'<a class="item" href="([^"]+)"[^>]*>\s*<span class="item-date">'
            + re.escape(item_date_full) + r'</span>.*?</a>', re.S)
        m_item = item_for_date.search(content)
        if not m_item:
            content = month_pattern.sub(lambda m: m.group(0) + "\n" + new_item, content, count=1)
        elif m_item.group(1) != daily_rel:
            content = content[:m_item.start()] + new_item.rstrip("\n") + content[m_item.end():]
    else:
        # 新建月份分组：插在「往期归档」标签之后、现有第一个月份分组之前
        # 修复：原 [^\n]* 贪婪匹配会吞掉同行后续的 month-sep 闭合标签，导致新月份标题插到旧标题与列表之间
        new_block = (f'<div class="month-sep"><span>{month_key}</span></div>'
                     f'<div class="list">\n{new_item}</div>')
        sec = re.search(r'<div class="sec-label[^>]*>往期归档[^<]*</div>', content)
        if sec:
            content = content[:sec.end()] + new_block + content[sec.end():]
        elif '<div class="archive' in content:
            content = content.replace('<div class="archive', new_block + '<div class="archive', 1)

    # 4.3 期数 + 刊头日期
    content = re.sub(r'第 \d+ 期', f'第 {period} 期', content, count=2)
    # 刊头 edition 的日期（第 X 期　·　YYYY年MM月DD日　·　每日更新）
    content = re.sub(r'(第 \d+ 期　·　)\d{4}年\d{2}月\d{2}日(　·　每日更新)',
                     f'\\g<1>{cn_date}\\g<2>', content, count=1)
    content = re.sub(r'共 \d+ 期', f'共 {period} 期', content, count=1)
    # 页脚最后更新日期
    content = re.sub(r'(最后更新 )\d{4}年\d{2}月\d{2}日', f'\\g<1>{cn_date}', content, count=1)

    with open(index_path, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"[ok] 首页已更新: {index_path}")

    # 4.4 注入月度总结链接（幂等：已存在则跳过；每月底生成的月总结自动出现在此）
    inject_summary_links(index_path)


def inject_summary_links(index_path: str) -> None:
    """把已生成的月度总结页（html/YYYY-MM-summary.html）链接注入对应月份归档分组之后。

    每月底 generate_monthly_summary 生成总结页后，下一轮 update_index 会自动把链接补进首页；
    历史月总结（如 8 月）也可在生成总结页后由本函数一次补齐。幂等，重复运行不会重复插入。
    """
    from pathlib import Path
    html_dir = Path(index_path).parent / "html"
    if not html_dir.exists():
        return
    summaries = sorted(html_dir.glob("*-summary.html"))
    if not summaries:
        return
    try:
        content = Path(index_path).read_text(encoding="utf-8")
    except Exception:
        return
    changed = False
    for summ in summaries:
        month_id = summ.stem.replace("-summary", "")
        if "-" not in month_id:
            continue
        y, m = month_id.split("-", 1)
        month_key = f"{y}年{m}月"  # 月份零填充，须与首页 month-sep 文本一致（如 2026年08月）
        href = f"html/{summ.name}"
        if href in content:
            continue  # 已注入，跳过
        link_html = (f'        <a class="summary-link" href="{href}" target="_blank" '
                     f'rel="noopener">{int(m)}月新闻汇总与分析　汇总 →</a>\n')
        # 定位该月份的 .list 块（条目均为 <a>，无嵌套 <div>，故非贪婪可精确收口）
        pat = re.compile(
            r'(<div class="month-sep"[^>]*>\s*<span[^>]*>' + re.escape(month_key)
            + r'</span></div>\s*)(<div class="list"[^>]*>.*?</div>)', re.S)
        mm = pat.search(content)
        if not mm:
            continue
        content = content[:mm.end()] + "\n" + link_html + content[mm.end():]
        changed = True
        print(f"[ok] 已注入月总结链接: {href}")
    if changed:
        Path(index_path).write_text(content, encoding="utf-8")


def inject_annual_link(index_path: str) -> None:
    """把已生成的年度特稿（html/YYYY-annual.html）链接注入首页归档区末尾（footer 之前）。幂等。"""
    from pathlib import Path
    html_dir = Path(index_path).parent / "html"
    if not html_dir.exists():
        return
    idx = Path(index_path)
    content = idx.read_text(encoding="utf-8")
    changed = False
    for annual in sorted(html_dir.glob("*-annual.html"), reverse=True):
        href = f"html/{annual.name}"
        if href in content:
            continue
        year = annual.stem.replace("-annual", "")
        link_html = (f'        <a class="summary-link" href="{href}" target="_blank" '
                     f'rel="noopener">{year} 年度特稿　汇总 →</a>\n')
        foot = content.find('<footer class="footer"')
        if foot < 0:
            continue
        content = content[:foot] + link_html + "  " + content[foot:]
        changed = True
        print(f"[ok] 已注入年度特稿链接: {href}")
    if changed:
        idx.write_text(content, encoding="utf-8")


# ══════════════════════════════════════════════════════════════
# 4.5 汇总页导航链 + RSS
# ══════════════════════════════════════════════════════════════

SUMNAV_MARK = re.compile(r'<!--SUMNAV-->.*?<!--/SUMNAV-->\s*', re.S)


def update_summary_nav(output_dir: str) -> None:
    """为所有月度汇总页维护「← 上月 / 下月 →」导航块（SUMNAV 标记内整体替换，幂等）。"""
    from pathlib import Path
    html_dir = Path(output_dir) / "html"
    if not html_dir.exists():
        return
    files = sorted(html_dir.glob("*-summary.html"))
    if not files:
        return
    months = [f.stem.replace("-summary", "") for f in files]  # YYYY-MM，升序
    link_style = 'color:#A8321F;text-decoration:none;font-size:14px;font-weight:600'
    for i, f in enumerate(files):
        parts = []
        if i > 0:
            pm = months[i - 1].split("-")
            parts.append(f'<a href="{files[i-1].name}" style="{link_style}">← {int(pm[1])}月总结</a>')
        if i < len(months) - 1:
            nm = months[i + 1].split("-")
            parts.append(f'<a href="{files[i+1].name}" style="{link_style}">{int(nm[1])}月总结 →</a>')
        if not parts:
            continue
        nav = ('<!--SUMNAV--><div style="display:flex;justify-content:space-between;gap:16px;'
               'margin:40px 0 0;padding-top:18px;border-top:1px solid rgba(32,27,22,.15)">'
               + "".join(parts) + '</div><!--/SUMNAV-->\n  ')
        txt = f.read_text(encoding="utf-8")
        if SUMNAV_MARK.search(txt):
            txt = SUMNAV_MARK.sub(nav, txt, count=1)
        else:
            foot = txt.find('<footer class="footer"')
            if foot < 0:
                foot = txt.find('<div class="footer"')  # 早期页面（如 04 月）用 div.footer
            if foot < 0:
                continue
            txt = txt[:foot] + nav + txt[foot:]
        f.write_text(txt, encoding="utf-8")


SITE_BASE = "https://zdudao.github.io/xuxinwen"


def generate_rss(output_dir: str, max_items: int = 30) -> None:
    """从首页归档条目生成 atom.xml（DOM 顺序即新→旧，取前 max_items 条日报）。"""
    from pathlib import Path
    idx = Path(output_dir) / "index.html"
    if not idx.exists():
        return
    content = idx.read_text(encoding="utf-8")
    item_pat = re.compile(
        r'<a class="item" href="([^"]+)"[^>]*>\s*<span class="item-date">([\d.]+)</span>\s*'
        r'<span class="item-title">([^<]*)</span>', re.S)
    items = item_pat.findall(content)[:max_items]
    if not items:
        return
    updated = items[0][1].replace(".", "-") + "T12:00:00+08:00"
    entries = []
    for href, date, title in items:
        d = date.replace(".", "-")
        url = f"{SITE_BASE}/{href}"
        entries.append(
            f"  <entry>\n    <title>{html_mod.escape(title)}</title>\n"
            f"    <link href=\"{url}\"/>\n    <id>{url}</id>\n"
            f"    <updated>{d}T12:00:00+08:00</updated>\n  </entry>")
    feed = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<feed xmlns="http://www.w3.org/2005/Atom">\n'
            '  <title>老许聊实体 · 每日实体生意日报</title>\n'
            f'  <link href="{SITE_BASE}/"/>\n'
            f'  <link rel="self" href="{SITE_BASE}/atom.xml"/>\n'
            f'  <id>{SITE_BASE}/atom.xml</id>\n'
            f'  <updated>{updated}</updated>\n'
            '  <author><name>老许聊实体</name></author>\n'
            + "\n".join(entries) + "\n</feed>\n")
    (Path(output_dir) / "atom.xml").write_text(feed, encoding="utf-8")
    print(f"[ok] RSS 已更新: atom.xml（{len(entries)} 条）")


# ══════════════════════════════════════════════════════════════
# 5. 主流程
# ══════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════
# 跨期去重：记住上一期用过的条目，本期剔除，保证前后不重复
# 数据源不提供单条新闻的发布时间，故用「内容比对」实现干净的滚动窗口
# ══════════════════════════════════════════════════════════════
from pathlib import Path

SEEN_TTL_DAYS = 7  # 已报条目记忆窗口（天）；超过则遗忘，允许旧闻再次升温时复出
STATE_DIR = Path(__file__).resolve().parent.parent / ".xuxinwen-state"
STATE_PATH = STATE_DIR / "last_report.json"


def _norm_title(t: str) -> str:
    t = (t or "").lower()
    t = re.sub(r"\s+", "", t)
    t = re.sub(r"[^\w一-鿿]", "", t)  # 仅留字母数字与汉字
    return t


def _norm_link(u: str) -> str:
    u = (u or "").strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^www\.", "", u)
    u = re.sub(r"#.*$", "", u)      # 仅去锚点；查询串常含条目ID（如 weibo/贴吧），整段砍掉会把不同条目压成同一键导致误删
    return u.rstrip("/")


def _keys_of(item: dict) -> set:
    ks = set()
    if item.get("link"):
        ks.add("L:" + _norm_link(item["link"]))
    if item.get("title"):
        ks.add("T:" + _norm_title(item["title"]))
    return ks


def _now_iso() -> str:
    return datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))).isoformat()


def _parse_iso(s):
    try:
        return datetime.datetime.fromisoformat(s)
    except Exception:
        return None


def load_seen() -> dict:
    """返回 {key: 最后出现时间ISO}；文件缺失 / 损坏返回空字典。"""
    if not STATE_PATH.exists():
        return {}
    try:
        obj = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return obj.get("seen", {}) or {}
    except Exception:
        return {}


def save_seen(seen: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(
        json.dumps({"version": 1, "updated_at": _now_iso(), "seen": seen},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _seed_seen_from_latest(html_root: str) -> dict:
    """首次部署无状态时，从最近一期已生成日报里取链接做底，避免上线首日就重复。"""
    root = Path(html_root) / "html"
    if not root.exists():
        return {}
    files = sorted(root.glob("*/*.html"))
    if not files:
        return {}
    latest = files[-1]
    try:
        txt = latest.read_text(encoding="utf-8")
    except Exception:
        return {}
    seen = {}
    ts = _now_iso()
    # 终稿里「要闻」(a.s-title) 与「深度阅读」(a.read-item) 的链接，与抓取源链接一致，用作去重键；
    # 同时收标题键做双保险。
    for m in re.finditer(r'<a class="s-title" href="([^"]+)"[^>]*>([^<]*)</a>', txt):
        link = html_mod.unescape(m.group(1)).strip()
        if link:
            seen["L:" + _norm_link(link)] = ts
        title = html_mod.unescape(m.group(2)).strip()
        if title:
            seen["T:" + _norm_title(title)] = ts
    for m in re.finditer(r'<a class="read-item" href="([^"]+)"', txt):
        link = html_mod.unescape(m.group(1)).strip()
        if link:
            seen["L:" + _norm_link(link)] = ts
    return seen


def dedup_data(data: dict, html_root: str) -> int:
    """就地剔除上一期已报条目；返回剔除数量。记忆写入 .xuxinwen-state/last_report.json。

    双重判定：① 精确键（链接/标题）匹配；② 同事件相似度（复用 cluster 的
    _same_event，拦住"换个标题/换个平台转发"的旧闻）。
    """
    seen = load_seen()
    if not seen:
        seen = _seed_seen_from_latest(html_root)

    # 从记忆键里还原已报标题的二元组集合（仅 T: 标题键参与相似度；L: 链接键走精确匹配）
    seen_title_bgs = []
    for k in seen.keys():
        if k.startswith("T:") and len(k) >= 7:
            norm = _norm_title(k[2:])
            if len(norm) >= _EVT_MIN_NORM:
                seen_title_bgs.append(_bigrams(norm))

    def _was_reported(it: dict) -> bool:
        if _keys_of(it) & seen.keys():
            return True
        norm = _norm_title(it.get("title", ""))
        if len(norm) < _EVT_MIN_NORM:
            return False
        bg = _bigrams(norm)
        return any(_same_event(bg, sbg, norm, _norm_title("")) for sbg in seen_title_bgs)

    def _kept(items):
        return [it for it in items if not _was_reported(it)]

    trial_groups = [_kept(g["items"]) for g in data.get("groups", [])]
    trial_rss = _kept(data.get("rss_items", []))
    kept_total = sum(len(x) for x in trial_groups) + len(trial_rss)
    orig_total = sum(g["count"] for g in data.get("groups", [])) + len(data.get("rss_items", []))

    # 无论是否启用去重，都把本期条目并入记忆（带当前时间）
    now = _now_iso()
    merged = dict(seen)
    for g in data.get("groups", []):
        for it in g["items"]:
            for k in _keys_of(it):
                merged[k] = now
    for it in data.get("rss_items", []):
        for k in _keys_of(it):
            merged[k] = now
    cutoff = (datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
              - datetime.timedelta(days=SEEN_TTL_DAYS))
    merged = {k: v for k, v in merged.items()
              if _parse_iso(v) is None or _parse_iso(v) >= cutoff}
    save_seen(merged)

    MIN_KEEP = 5
    if kept_total < MIN_KEEP and orig_total >= MIN_KEEP:
        # 不再停用去重：宁可发短日报，也不放旧闻进来看起来"凑数"
        data["low_volume"] = True
        print(f'[info] 去重后仅 {kept_total} 条（<{MIN_KEEP}）：按短日报发布，页面标注「今日资讯较少」',
              file=sys.stderr)

    dropped = orig_total - kept_total
    for g, kp in zip(data["groups"], trial_groups):
        g["items"] = kp
        g["count"] = len(kp)
    data["rss_items"] = trial_rss
    print(f"[ok] 跨期去重: 剔除 {dropped} 条已报内容，保留 {kept_total} 条")
    return dropped


# ══════════════════════════════════════════════════════════════
# 4.9 同事件聚合（去重二级）：本期之内同一事件的多源报道合并为一条
# 一级（跨期、链接/标题精确匹配）由 dedup_data 负责；本函数做二级聚类：
# 字符二元组 Jaccard 相似度 ≥ 0.25 判为同一事件（复用 _bigrams）。
# 例：「快手被罚 4.17 亿」在 3 个关键词组各占一条 → 聚成 1 个事件，
# 主条目显示「同一事件 · 3 个来源」，其余 2 条剔除（条数口径 22 → 20）。
# 只合并本期内的「完全重复」；跨日的「事件延续」是新进展，不受影响、正常入选。
# ══════════════════════════════════════════════════════════════

_EVT_JACCARD = 0.25     # 二元组 Jaccard 阈值：≥ 直接判为同一事件
_EVT_MIN_SHARED = 4     # 至少共享 4 个二元组，防短标题偶然重合被误并
_EVT_MIN_NORM = 6       # 规范化标题不足 6 字的条目不参与聚类
_EVT_EDGE_LO = 0.08     # 边界对下界：Jaccard 在 [0.08,0.25) 进入实体+动作二次判定
# 动作同义组：同一语义组内任一说法命中即算同一动作（破解"换说法报同一件事"）
_EVT_ACTION_GROUPS = {
    "调价": ("涨价", "降价", "提价", "上调", "下调", "调价", "售价", "价格调整", "价格上调", "折扣"),
    "处罚": ("被罚", "罚款", "处罚", "立案", "查处", "整改", "获刑", "洗钱", "挂牌督办", "停业整顿"),
    "关停": ("关店", "闭店", "停业", "歇业", "倒闭", "停工", "撤店", "清仓"),
    "开张": ("开业", "开张", "启幕", "投产", "上线", "发布", "亮相", "进驻"),
    "资本": ("融资", "上市", "退市", "收购", "并购", "重整", "破产"),
    "人事": ("卸任", "接任", "换帅", "裁员", "涨薪", "任命", "离职"),
    "事故": ("召回", "起火", "火灾", "事故", "调查"),
    "招商": ("加盟", "招商", "拓店", "开店"),
    "限购": ("限购", "限售", "排队", "抢购"),
}


def _title_actions(s: str) -> set:
    """提取标题命中的动作同义组（同一事件多源报道的核心身份锚点）。"""
    hits = set()
    for group, words in _EVT_ACTION_GROUPS.items():
        if any(w in s for w in words):
            hits.add(group)
    return hits


def _entity_overlap(a: str, b: str) -> bool:
    """实体锚点重合：提取引号内专名、连续大写英文、2-6字中文机构/品牌候选，
    两者共享至少一个≥2字实体即认为指向同一主体。"""
    def entities(s: str) -> set:
        out = set()
        # 引号内专名（「」《》"" ''）
        out |= set(re.findall(r'[「《"\']([^「》"\']{2,12})[」》"\']', s))
        # 连续英文字母（品牌名，如 McDonald's / SHEIN / Labubu）
        out |= {w.lower() for w in re.findall(r'[A-Za-z]{2,}', s)}
        return {e for e in out if len(e) >= 2}

    ea, eb = entities(a), entities(b)
    if ea & eb:
        return True
    # 无引号时：取两标题共有且长度≥2的连续汉字串（品牌/公司名片段），
    # 用 3-gram 交集近似（比单纯二元组更能锁定专名）
    ga = {a[i:i+3] for i in range(max(0, len(a) - 2))}
    gb = {b[i:i+3] for i in range(max(0, len(b) - 2))}
    return len(ga & gb) >= 1


def _same_event(a_bg: set, b_bg: set, a_title: str = "", b_title: str = "") -> bool:
    shared = len(a_bg & b_bg)
    union = a_bg | b_bg
    if not union:
        return False
    jac = shared / len(union)
    # 分支一：字面高度相似 → 直接判同事件
    if shared >= _EVT_MIN_SHARED and jac >= _EVT_JACCARD:
        return True
    # 分支二：边界对（换说法报同一件事）—— 不要求字面重合数，
    # 靠「共享实体锚点 + 同一动作同义组」双条件判定，二者缺一不可
    if a_title and b_title and jac >= _EVT_EDGE_LO:
        return bool(_title_actions(a_title) & _title_actions(b_title)) and _entity_overlap(a_title, b_title)
    return False


def cluster_same_event(data: dict) -> int:
    """就地合并本期同事件条目，返回并入主条目的条数。

    主条目挑选：要闻组优先于深度阅读；同级取规范化标题最长者（信息最全）。
    被并条目的标题/来源/链接存入主条目 alts 字段，渲染层展示「同一事件 · N 个来源」。
    """
    entries = []  # {"it": 条目dict, "kind": "g"/"r", "bg": 二元组集合}
    for g in data.get("groups", []):
        for it in g["items"]:
            norm = _norm_title(it.get("title", ""))
            if len(norm) >= _EVT_MIN_NORM:
                entries.append({"it": it, "kind": "g", "bg": _bigrams(norm)})
    for r in data.get("rss_items", []):
        norm = _norm_title(r.get("title", ""))
        if len(norm) >= _EVT_MIN_NORM:
            entries.append({"it": r, "kind": "r", "bg": _bigrams(norm)})
    if len(entries) < 2:
        return 0

    # 贪心聚类：每条与已有簇任一成员相似即入簇（条目量级 ~30，无需并查集）
    clusters = []
    for i, e in enumerate(entries):
        ei_norm = _norm_title(e["it"].get("title", ""))
        for c in clusters:
            if any(_same_event(e["bg"], entries[j]["bg"], ei_norm,
                               _norm_title(entries[j]["it"].get("title", ""))) for j in c):
                c.append(i)
                break
        else:
            clusters.append([i])

    removed_ids = set()
    dropped = 0
    for c in clusters:
        if len(c) < 2:
            continue
        c.sort(key=lambda i: (0 if entries[i]["kind"] == "g" else 1,
                              -len(_norm_title(entries[i]["it"].get("title", "")))))
        primary = entries[c[0]]["it"]
        primary.setdefault("alts", [])
        primary["event_id"] = _stable_event_id(primary.get("title", ""))
        for i in c[1:]:
            other = entries[i]["it"]
            primary["alts"].append({
                "event_id": primary["event_id"],  # 并入条目统一指向主事件
                "item_id": other.get("item_id", ""),
                "title": other.get("title", ""),
                "link": other.get("link", ""),
                "source": other.get("source", ""),
                "source_type": other.get("source_type", ""),
                "evidence_status": other.get("evidence_status", ""),
                "original_link": other.get("original_link", ""),
            })
            removed_ids.add(id(other))
            dropped += 1

    if dropped:
        for g in data.get("groups", []):
            g["items"] = [it for it in g["items"] if id(it) not in removed_ids]
            g["count"] = len(g["items"])
        data["rss_items"] = [r for r in data.get("rss_items", [])
                             if id(r) not in removed_ids]
        n_evt = sum(1 for c in clusters if len(c) >= 2)
        print(f"[ok] 同事件聚合: {dropped} 条多源报道并入 {n_evt} 个主事件，"
              f"本期净 {sum(g['count'] for g in data['groups'])} 条要闻 "
              f"+ {len(data['rss_items'])} 篇深度")
    return dropped


# ══════════════════════════════════════════════════════════════
# 5.5 前情追踪：跨期话题时间线（HTML 文件即真相源，每次全量重建索引）
# ══════════════════════════════════════════════════════════════

_STORY_ANCHOR_PAT = re.compile(
    r'<article class="story[^"]*" id="(s\d+)">(.*?)(?=<article class="story|</body>)', re.S)
_STORY_TITLE_PAT = re.compile(r'<(?:a|span) class="s-title"[^>]*>(.*?)</(?:a|span)>', re.S)
_OLD_NEWS_LINK_PAT = re.compile(r'<a href="[^"]+"[^>]*class="news-link"[^>]*>(.*?)</a>', re.S)


def _bigrams(s: str) -> set:
    """字符二元组集合（用于中文标题相似度，无需分词依赖）。"""
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def build_topic_index(output_dir: str) -> list:
    """扫描 html/*/*.html 全部历史日报，提取新闻标题条目。

    返回按日期升序的 list[dict]: {date, file, anchor, title, bg}
    - 新版报纸页：article.story[id=sN] + a.s-title（带锚点，可跳到具体条目）
    - 旧版原始页（4~8 月初）：a.news-link（无锚点，跳页首）
    """
    root = Path(output_dir) / "html"
    entries = []
    if not root.exists():
        return entries
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        for f in sorted(d.glob("*.html")):
            try:
                txt = f.read_text(encoding="utf-8")
            except Exception:
                continue
            rel = f"html/{d.name}/{f.name}"
            found = False
            for m in _STORY_ANCHOR_PAT.finditer(txt):
                tm = _STORY_TITLE_PAT.search(m.group(2))
                if not tm:
                    continue
                title = clean_text(tm.group(1))
                norm = _norm_title(title)
                if len(norm) < 6:
                    continue
                entries.append({"date": d.name, "file": rel, "anchor": m.group(1),
                                "title": title, "bg": _bigrams(norm)})
                found = True
            if not found:
                for m in _OLD_NEWS_LINK_PAT.finditer(txt):
                    title = clean_text(m.group(1))
                    norm = _norm_title(title)
                    if len(norm) < 6:
                        continue
                    entries.append({"date": d.name, "file": rel, "anchor": "",
                                    "title": title, "bg": _bigrams(norm)})
    entries.sort(key=lambda e: (e["date"], e["file"]))
    # 同日多期常出现完全相同的标题，时间线按 (日期, 规范化标题) 去重，保留最早一期
    seen_keys, deduped = set(), []
    for e in entries:
        k = (e["date"], _norm_title(e["title"]))
        if k in seen_keys:
            continue
        seen_keys.add(k)
        deduped.append(e)
    return deduped


_TOPIC_MIN_SCORE = 0.45   # 重合系数阈值（原 0.30 偏宽，混入大量仅共享词条的无关项）
_TOPIC_MIN_SHARED = 5     # 至少共享 5 个二元组
_TOPIC_MAX_HITS = 5       # 时间线最多展示 5 期，按相关度降序（条条相关 > 多多益善）


def match_topics(title: str, history: list, before_date: str,
                 min_score: float = _TOPIC_MIN_SCORE,
                 min_shared: int = _TOPIC_MIN_SHARED) -> list:
    """在历史条目中找与 title 同话题的条目。

    严格判定：重合系数达标 + 共享实体锚点（同一品牌/公司/政策名），避免"共享几个词"
    就被挂进时间线。按相关度降序，最多返回 _TOPIC_MAX_HITS 期。
    """
    norm = _norm_title(title)
    if len(norm) < 6 or not history:
        return []
    bg = _bigrams(norm)
    scored = []
    for h in history:
        if h["date"] >= before_date:
            continue
        shared = len(bg & h["bg"])
        if shared < min_shared:
            continue
        score = shared / min(len(bg), len(h["bg"]))
        if score < min_score:
            continue
        # 实体锚点：两标题必须共享≥1个实体（英文品牌名/引号专名/共同3字专名片段）
        if not _entity_overlap(norm, _norm_title(h["title"])):
            continue
        scored.append((score, h))
    scored.sort(key=lambda x: -x[0])
    return [h for _, h in scored[:_TOPIC_MAX_HITS]]


def render_topic_timeline(hits: list) -> str:
    """渲染「前情追踪」块（无命中返回空串）。"""
    if not hits:
        return ""
    items = "".join(
        f'<a class="tl-item" href="../{h["file"][len("html/"):]}{("#" + h["anchor"]) if h["anchor"] else ""}">'
        f'<span class="tl-date">{h["date"][5:]}</span>{esc(h["title"])}</a>\n'
        for h in hits)
    return (f'    <div class="tl"><span class="tl-lbl">前情追踪 · {len(hits)} 期</span>'
            f'<div class="tl-list">\n{items}    </div></div>\n')


def main() -> int:
    ap = argparse.ArgumentParser(description="TrendRadar → 黑红日报 + 首页")
    ap.add_argument("--input", default="", help="TrendRadar 原始 HTML 路径（非月总结模式必填）")
    ap.add_argument("--output-dir", default=".", help="站点 html 目录（默认当前目录）")
    ap.add_argument("--index", default="index.html", help="首页路径（默认 ./index.html）")
    ap.add_argument("--ai-key", default=os.environ.get("AI_API_KEY", ""), help="Deepseek API Key")
    ap.add_argument("--ai-model", default="deepseek-chat", help="AI 模型名")
    ap.add_argument("--skip-ai", action="store_true", help="跳过 AI 生成（降级：仅标题+来源）")
    ap.add_argument("--no-fetch", action="store_true", help="关闭热榜正文抓取（仅拆标题线索，CI 提速/防抓失败时用）")
    ap.add_argument("--no-expand", action="store_true", help="关闭研判块二次扩写（CI 提速时用；默认对不足150字的块扩写）")
    ap.add_argument("--period", type=int, default=0, help="期数（0=自动从首页探测+1）")
    ap.add_argument("--monthly-summary", action="store_true", help="仅生成月度总结（配合 --month 指定月份，不生成日报）")
    ap.add_argument("--month", default="", help="指定月份 YYYY-MM（用于 --monthly-summary 补历史月；缺省取当月）")
    ap.add_argument("--yearly-summary", action="store_true", help="仅生成年度特稿（配合 --year 指定年份，手动触发）")
    ap.add_argument("--year", default="", help="指定年份 YYYY（用于 --yearly-summary；缺省取当年）")
    args = ap.parse_args()

    # 仅生成年度特稿（GitHub workflow_dispatch 手动触发，不生成日报）
    if args.yearly_summary:
        year = args.year or str(datetime.date.today().year)
        out = generate_yearly_summary(year, args.output_dir, args.ai_key, args.ai_model)
        if out:
            inject_annual_link(args.index)
            print(f"[ok] 年度特稿已输出: {out}")
        return 0

    # 仅生成月度总结（手动补历史月 / 显式调用入口，不生成日报）
    if args.monthly_summary:
        month = args.month or datetime.date.today().strftime("%Y-%m")
        out = generate_monthly_summary(month, args.output_dir, args.ai_key, args.ai_model)
        if out:
            # 修复：独立月总结模式生成后同步首页链接（原先直接返回，首页永远缺入口）
            inject_summary_links(args.index)
            print(f"[ok] 月总结已输出: {out}")
        return 0

    if not args.input:
        print("[error] 非月总结模式下 --input 必填", file=sys.stderr)
        return 1

    with open(args.input, encoding="utf-8") as f:
        html_text = f.read()
    data = parse_trendradar(html_text)
    print(f"[ok] 解析完成: {data['date']} {data['hh_mm']}, "
          f"{sum(g['count'] for g in data['groups'])} 条新闻, {len(data['rss_items'])} 篇深度, "
          f"{len(data['ai_blocks'])} 个分析块")

    # 跨期去重：剔除上一期已报内容，保证前后不重复（记忆存于 .xuxinwen-state/）
    dedup_data(data, args.output_dir)

    # 同事件聚合：本期之内同一事件的多源报道合并为一条（显示「同一事件 · N 个来源」）
    cluster_same_event(data)

    # 话题证据解析（V1-2）：话题=发现入口，搜索反查只产候选，不自动采信首条
    if not args.skip_ai:
        ev_stat = resolve_topic_evidence(data, enable_search=not args.no_fetch)
        print(f"[ok] 话题证据解析: 话题{ev_stat['topics']}条, 候选{ev_stat['with_candidates']}条, "
              f"高风险{ev_stat['high_risk']}条, 官方候选{ev_stat['official_candidate']}条, "
              f"剔除跑题{ev_stat['mismatch']}条")

    # 正文补给（V1-3）：话题先补原链再抓正文；抓不到显式标记，不用线索冒充正文
    if not args.skip_ai:
        brief_stat = enrich_briefs(data, enable_fetch=not args.no_fetch)
        print(f"[ok] 正文补给: 文章{brief_stat['articles']}条, 抓到正文{brief_stat['fetched']}条"
              f"(已核实{brief_stat['verified']}), 话题{brief_stat['topics']}条; "
              f"失败{brief_stat['failed']} 空{brief_stat['empty']} 无候选{brief_stat['no_candidate']}")

    # AI 生成
    ai = {}
    data["degraded"] = False
    if not args.skip_ai:
        prompt = build_ai_prompt(data)
        ai = call_ai(args.ai_key, args.ai_model, prompt)
        if ai:
            print(f"[ok] AI 生成完成: 信号{len(ai.get('signals', []))} 热点{len(ai.get('hot', []))} 故事{len(ai.get('stories', []))}")
            # 第二轮：结构化 JSON 字段锁枚举 + 空结果规范化 → 最小后置校验（渲染前）
            n2 = normalize_round2_json(data, ai)
            p2 = round2_postcheck(data, ai)
            print(f"[ok] 第二轮防胡编: 枚举锁定{n2['grade_locked']+n2['status_locked']} / "
                  f"空结果清空{n2['emptied']} / 后置降级{sum(len(v) if isinstance(v, list) else 0 for k, v in p2.items() if k != 'unsourced_number')} / "
                  f"无源数字{len(p2['unsourced_number'])}")
            # 研判先清洗、再扩写（render_daily 内还会再清洗一次兜底）：
            # 避免对「事实句锚点零命中」的无效句浪费扩写，也避免扩写句在渲染前被删光。
            if ai.get("insights"):
                cleaned, _ = sanitize_insight_blocks(data, ai["insights"])
                ai["insights"] = cleaned
            # 研判块二次扩写：不达字下限的块单独再调一次（可用 --no-expand 关闭）
            if not args.no_expand and ai.get("insights"):
                es = expand_short_insights(data, ai, args.ai_key, args.ai_model)
                print(f"[ok] 研判扩写: 扩写{es['expanded']}块 / 跳过{es['skipped']}块 / 失败{es['failed']}块")
            # 第一轮收尾最小确定性补丁：仅对 insights 五块做正文三要素检查与缺块局部重生一次
            if ai.get("insights"):
                ts = repair_insight_triad(data, ai, args.ai_key, args.ai_model)
                print(f"[ok] 研判三要素: 检查{ts['checked']}块 / 局部重生达标{ts['repaired']}块 / 显式降级{ts['degraded']}块")
        else:
            # 降级必须显式标记：页面横幅 + 机器可读标记文件，避免半成品当成品发出去
            data["degraded"] = True
            print("=" * 60, file=sys.stderr)
            print("[DEGRADED] AI 生成失败，本期为降级版（无信号/热点/研判三段式）！", file=sys.stderr)
            print("[DEGRADED] 常见原因：API 超时/502、推理模型思考烧光 token、JSON 解析失败；"
                  "详见上方 AI 调用日志。", file=sys.stderr)
            print("=" * 60, file=sys.stderr)
    else:
        data["degraded"] = True
        print("[warn] --skip-ai，仅生成标题列表（降级版）", file=sys.stderr)

    # 降级标记文件：CI / 人工可据此拦截，不把降级版当正常成品发布
    from pathlib import Path as _Path
    state_dir = _Path(__file__).resolve().parent.parent / ".xuxinwen-state"
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        flag = state_dir / "degraded-flag.json"
        flag.write_text(json.dumps({
            "degraded": data["degraded"],
            "date": data["date"], "hh_mm": data["hh_mm"],
            "model": args.ai_model, "generated_at": _now_iso(),
            "note": "AI 三段式生成失败或 --skip-ai 时为真；发布前应检查此标记",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[ok] 降级标记文件: {flag} (degraded={data['degraded']})")
    except Exception as e:
        print(f"[warn] 降级标记写入失败: {e}", file=sys.stderr)

    # 发布前质检：数字出处 + 空字段 + 条数一致性；报告落 .xuxinwen-state/qa/
    if ai:
        num_issues = check_number_provenance(data, ai)
        qa = qa_report(data, ai, num_issues)
        qa_dir = STATE_DIR / "qa"
        try:
            qa_dir.mkdir(parents=True, exist_ok=True)
            qa_file = qa_dir / f"{data['date']}-{data['hh_mm']}.json"
            # 证据链账本：原始来源→采集 brief 的逐条留痕（V3 将扩展为四段全链落盘）
            ev_ledger = []
            for gg in data.get("groups", []):
                for ii in gg["items"]:
                    ev_ledger.append({
                        "item_id": ii.get("item_id", ""),
                        "title": ii.get("title", ""),
                        "source_type": ii.get("source_type", ""),
                        "evidence_status": ii.get("evidence_status", ""),
                        "risk_flags": ii.get("risk_flags", []),
                        "original_link": ii.get("original_link", ""),
                        "resolved_link": ii.get("resolved_link", ""),
                        "brief": (ii.get("brief") or "")[:240],
                        "full_text_len": len(ii.get("full_text") or ""),
                    })
            qa_file.write_text(json.dumps({
                "date": data["date"], "hh_mm": data["hh_mm"],
                "result": qa["summary"], "checks": qa["checks"],
                "hard_failures": qa["hard_failures"],
                "soft_warnings": qa["soft_warnings"],
                "manual_review": qa["manual_review"],
                "publish_gate": qa["publish_gate"],
                "number_issues": num_issues[:50],
                "evidence": qa.get("evidence", {}),
                "evidence_ledger": ev_ledger,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[ok] 质检报告: {qa_file} ({qa['summary']}; "
                  f"hard={len(qa['hard_failures'])} soft={len(qa['soft_warnings'])} "
                  f"manual={len(qa['manual_review'])})")
        except Exception as e:
            print(f"[warn] 质检报告写入失败: {e}", file=sys.stderr)
        # 候选源已有正文的高风险：不触发整期降级，但 QA 已记录，运营可抽查
        for hc in qa.get("evidence", {}).get("high_risk_candidate", [])[:10]:
            print(f"[QA] 高风险候选源正文(运营抽查): {hc['title'][:40]} "
                  f"({' / '.join(hc['risk_flags'])}, full_text={hc.get('full_text_len', 0)}字)",
                  file=sys.stderr)
        # D1 分级记录：hard_failures 是未来分级阻断的唯一依据；当前 workflow 未启用闸门，
        # 故此处只落盘 + 打 stderr，不阻断渲染/首页/RSS/推送。
        # 页面顶部 review-note 横幅仅由 hard 级高风险触发（render_daily 不读 review_required）。
        data["review_required"] = bool(qa["hard_failures"])
        for iss in num_issues[:10]:
            print(f"[QA] 数字无出处({iss.get('scope', '全局')}): "
                  f"{iss['field']} = {iss['token']} （{iss['context'][:40]}）",
                  file=sys.stderr)
        for hr in qa.get("evidence", {}).get("high_risk_unverified", [])[:10]:
            print(f"[QA] 高风险未核实(材料不足，不阻断): {hr['title'][:40]} "
                  f"({' / '.join(hr['risk_flags'])}, {hr['evidence_status']})",
                  file=sys.stderr)
        if qa["hard_failures"]:
            print(f"[QA] 检测到 {len(qa['hard_failures'])} 项硬故障（分级闸门启用后将阻断发布）；"
                  "当前 workflow 未启用闸门，仅落盘供人工抽查", file=sys.stderr)
        elif qa["soft_warnings"] or qa["manual_review"]:
            print(f"[QA] 无硬故障；材料不足 {len(qa['soft_warnings'])} 项、"
                  f"运营抽查 {len(qa['manual_review'])} 项，均已留痕", file=sys.stderr)

    # 期数探测：按日期归属唯一（同日多文件复用，不按文件名判重）
    period = args.period
    if not period and os.path.exists(args.index):
        with open(args.index, encoding="utf-8") as f:
            idx_content = f.read()
        period = _resolve_period(data["date"], idx_content, args.output_dir)

    # 前情追踪：从全部历史日报重建话题索引（HTML 即真相源，无需额外状态文件）
    topic_history = build_topic_index(args.output_dir)
    print(f"[ok] 话题索引: {len(topic_history)} 条历史新闻")

    # 渲染日报
    daily_html = render_daily(data, ai, period, args.output_dir, topic_history)
    daily_file = f"{data['hh_mm']}.html"
    daily_rel = f"html/{data['date']}/{daily_file}"
    daily_path = os.path.join(args.output_dir, daily_rel.replace("/", os.sep))
    os.makedirs(os.path.dirname(daily_path), exist_ok=True)
    with open(daily_path, "w", encoding="utf-8") as f:
        f.write(daily_html)
    print(f"[ok] 日报已生成: {daily_path}")

    # D1：渲染后的 HTML 层硬故障（乱码/结构损坏）追加进 QA 报告
    if ai and qa:
        html_hard = check_html_structure(daily_html)
        if html_hard:
            qa["hard_failures"].extend(html_hard)
            qa["publish_gate"]["block"] = True
            qa["publish_gate"]["hard_count"] = len(qa["hard_failures"])
            qa["summary"] = "待人工确认"
            print(f"[QA] HTML 结构硬故障 {len(html_hard)} 项："
                  + "；".join(x["detail"] for x in html_hard), file=sys.stderr)
        try:
            qa_path = STATE_DIR / "qa" / f"{data['date']}-{data['hh_mm']}.json"
            if qa_path.is_file():
                qa_obj = json.loads(qa_path.read_text(encoding="utf-8"))
                qa_obj["hard_failures"] = qa["hard_failures"]
                qa_obj["publish_gate"] = qa["publish_gate"]
                qa_obj["result"] = qa["summary"]
                qa_obj["html_structure_checked"] = True
                qa_path.write_text(json.dumps(qa_obj, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        except Exception as e:
            print(f"[warn] QA 报告 HTML 结构回写失败: {e}", file=sys.stderr)

    # V3-3：证据链中间产物落盘（final_html_anchor 在渲染顺序里已确定）
    if ai:
        try:
            ev_path = _dump_evidence_ledger(data, ai, qa, period, args.output_dir)
            print(f"[ok] 证据链落盘: {ev_path}")
        except Exception as e:
            print(f"[warn] 证据链落盘失败: {e}", file=sys.stderr)
        # V4-5：full_text 按 item_id 分文件落盘（与证据链 JSON 分离，供事后回查原文）
        try:
            ft_path = _dump_full_texts(data, args.output_dir)
            print(f"[ok] 全文落盘: {ft_path}")
        except Exception as e:
            print(f"[warn] 全文落盘失败: {e}", file=sys.stderr)

    # 月末自动生成月度总结：若今天是当月最后一天，则聚合全月生成月总结
    # 修复时序：必须在 update_index 之前生成，当天即可被 inject_summary_links 注入首页链接（原先晚一天）
    if is_month_end(data["date"]):
        month = data["date"][:7]
        print(f"[info] 检测到 {month} 最后一天，自动生成月度总结…")
        generate_monthly_summary(month, args.output_dir, args.ai_key, args.ai_model)

    # 更新首页
    update_index(args.index, data, ai, period, daily_rel)

    # 更新 RSS（atom.xml，最近 30 条日报）
    generate_rss(args.output_dir)

    return 0


if __name__ == "__main__":
    sys.exit(main())
