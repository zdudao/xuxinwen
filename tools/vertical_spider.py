#!/usr/bin/env python3
# coding=utf-8
"""
实体商业垂直媒体爬虫 -> 标准 RSS 2.0 文件（配置驱动，多站点）

这些中文垂直站不提供公开 RSS，只有网页资讯列表。
本脚本逐个抓取其列表页，提取标题+链接+【真实发布时间】，转换成标准 RSS 文件，
供 TrendRadar 当作本地 file:// RSS 源读取，完整复用 AI 研判 + 日报发布流程。

用法：
    python tools/vertical_spider.py                      # 抓全部站点
    python tools/vertical_spider.py --only linkshop      # 只抓某站
    python tools/vertical_spider.py --output-dir data    # 指定输出目录

设计原则：
    - 只依赖 requests（TrendRadar 已内置），不引入新依赖
    - 每站独立 try/except，单站失败不影响其他站；失败写空 RSS 兜底
    - 站点规则集中在 SITES 配置，新增站点只需加一条配置
    - 【v2.1 时间真实】每条 item 用新闻真实发布时间；取不到时间一律丢弃，
      绝不用抓取时间冒充，避免把几天前的旧闻当成当天新闻推送。
      时间来源优先级：文章URL内日期 > 列表页time标签 > 详情页 published_time。
"""

import argparse
import html as html_mod
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import urljoin
from xml.sax.saxutils import escape

try:
    import requests
except ImportError:
    print("[spider] 缺少 requests，请先安装", file=sys.stderr)
    sys.exit(1)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
HEAD = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}
CST = timezone(timedelta(hours=8))

# ============ 站点规则配置 ============
# pattern: 正则；第1组=链接，第2组=标题；可选第3组=列表页自带的时间串
#          （电商报用：href / 时间 / 标题 三组的顺序）
# date_mode: "url"    = 日期从文章URL里按 date_re 提取（零额外请求，最准）
#            "detail" = 进详情页抓 published_time / datePublished
#            列表页三组自带时间的站无需配置（时间随 pattern 第2组返回）
# date_re: date_mode=url 时用的日期正则，匹配串里须含 YYYY/MM/DD 或 YYYYMMDD
# encoding: 页面编码，None=自动判断
# block: 可选，先用该正则截取页面片段，再在片段内提取（缩小范围提质量）
# skip: 标题含这些词则丢弃（会议/广告/课程等噪音）
# max: 最多保留条数
SITES = {
    "winshang": {
        "name": "赢商网",
        "url": "https://news.winshang.com/",
        "encoding": "utf-8",
        "block": r'<div class="wnewslist">(.*?)</ul>\s*</div>',
        "pattern": r'<a[^>]*href=["\']([^"\']+)["\'][^>]*>\s*([^<]{4,120}?)\s*</a>',
        "date_mode": "detail",
        "skip": ["大会", "论坛", "峰会", "研修"],
        "max": 30,
    },
    "linkshop": {
        "name": "联商网",
        "url": "https://www.linkshop.com/news/",
        "encoding": "gb18030",
        "pattern": r'<a[^>]*href=["\']([^"\']+\.shtml)["\'][^>]*title=["\']([^"\']{8,80})["\']',
        "date_mode": "detail",
        "skip": ["大会", "论坛", "峰会"],
        "max": 30,
    },
    "canyin88": {
        "name": "餐饮老板内参",
        "url": "https://www.canyin88.com/",
        "encoding": "utf-8",
        "pattern": r'<a[^>]*href=["\']([^"\']+\.html)["\'][^>]*>\s*<img[^>]*alt=["\']([^"\']{8,80})["\']',
        # URL 形如 /zixun/2026/12/17/114835.html 或 /research/detail/2026/1208/383.html
        "date_mode": "url",
        "date_re": r'/(20\d{2}/\d{1,2}/\d{1,2}|20\d{2}/\d{4})/',
        "skip": ["大会", "论坛", "峰会", "招聘"],
        "max": 30,
    },
    "ccfa": {
        "name": "中国连锁经营协会",
        "url": "https://www.ccfa.org.cn/",
        "encoding": "utf-8",
        "pattern": r'<span>\s*<a[^>]*href=["\']([^"\']+)["\'][^>]*>\s*([^<]{6,80}[\u4e00-\u9fa5][^<]{0,40})\s*</a>',
        "date_mode": "detail",   # 微信链接取不到时间会被丢弃，保留站内可抓的
        "skip": [],
        "max": 30,
    },
    "guandian": {
        "name": "观点网·商场零售",
        "url": "https://www.guandian.cn/mall/",
        "encoding": "utf-8",
        # 标题取 title= 完整版（显示文字被网站截断成"...")
        "pattern": r'<a\s+href=["\']([^"\']*/(?:article|blogComment)/[^"\']+\.html)["\']\s+title=["\']([^"\']{8,120})["\']',
        # URL 形如 /article/20261217/644418.html
        "date_mode": "url",
        "date_re": r'/(20\d{6})/',
        "skip": ["大会", "论坛", "峰会", "直播", "报名"],
        "max": 30,
    },

    # ===== 2026-12-18 第二批：按 17 类关键词补齐的垂直源 =====
    "meadin": {
        "name": "迈点网·商业地产文旅",
        "url": "https://www.meadin.com/",
        "encoding": "utf-8",
        # 图片 alt 即完整标题（另一份纯文字链接标题相同，取 alt 版覆盖更全）
        "pattern": r'<a[^>]*href=["\'](https://www\.meadin\.com/(?:jd|wl|gyl|cx|gy|report)/\d+\.html)["\'][^>]*>\s*<img[^>]*alt=["\']([^"\']{6,120})["\']',
        "date_mode": "detail",   # 详情页 JSON-LD datePublished（不要用 <time>，那是别的文章）
        "skip": ["大会", "论坛", "峰会"],
        "max": 30,
    },
    "dsb": {
        "name": "电商报·平台快讯",
        "url": "https://www.dsb.cn/",
        "encoding": "utf-8",
        # 三组：href / 时间(datetime) / 标题（美团/外卖/餐饮团购/即时零售高相关）
        "pattern": r'<a[^>]*class="site-flash-item"[^>]*href=["\']([^"\']*/news/[a-z0-9]{10,})["\'][^>]*>.*?dateTime=["\']([\d-]{10}[ T][\d:]{8})["\'][^>]*>.*?<span class="site-flash-item-title">([^<]{6,120})</span>',
        "skip": [],
        "max": 30,
    },
    "iheima": {
        "name": "i黑马·创业",
        "url": "https://www.iheima.com/",
        "encoding": "utf-8",
        "pattern": r'<a class="title" href=["\']([^"\']*article-\d+\.html)["\'][^>]*>([^<]{6,150})</a>',
        "date_mode": "detail",   # 列表页图片路径虽带日期，但可能是旧图复用，进详情页更准
        "skip": ["周报"],
        "max": 30,
    },
    "ebrun": {
        "name": "亿邦动力·电商零售",
        "url": "https://www.ebrun.com/",
        "encoding": "utf-8",
        # 标题取 title= 完整版；URL 形如 /20261217/728827.shtml
        "pattern": r'<a[^>]*href=["\']([^"\']*/\d{8}/\d+\.shtml)["\'][^>]*title=["\']([^"\']{8,120})["\']',
        "date_mode": "url",
        "date_re": r'/(20\d{6})/',
        "skip": ["研修班", "研修", "课程", "服务中心"],
        "max": 40,
    },
    "adquan": {
        "name": "广告门·营销案例",
        "url": "https://www.adquan.com/",
        "encoding": "utf-8",
        # 头条大图区：<a href><img><div><p>标题</p><p>2026/12/15</p></div></a>，三组=链接/标题/日期
        "pattern": r'<a href=["\']([^"\']*/article/\d+)["\'][^>]*>\s*<img[^>]*>\s*<div[^>]*>\s*<p[^>]*>([^<]{6,120})</p>\s*<p[^>]*>(20\d{2}/\d{1,2}/\d{1,2})</p>',
        # 详情页无时间，改用列表页大图区自带日期；三组顺序=链接/标题/日期
        "triple_order": "link,title,date",
        "skip": ["招聘", "招文案", "代运营公司"],
        "max": 30,
    },
}

# 详情页发布时间提取正则（按可靠性排序）
DETAIL_DATE_PATTERNS = [
    re.compile(r'<meta[^>]*property=["\']article:published_time["\'][^>]*content=["\']([\d\-T :]+)', re.I),
    re.compile(r'<meta[^>]*content=["\']([\d\-T :]+)["\'][^>]*property=["\']article:published_time["\']', re.I),
    re.compile(r'["\']datePublished["\']\s*:\s*["\']([\d\-T :]+)', re.I),
    re.compile(r'<time[^>]*datetime=["\']([\d\-T :]+)', re.I),
    # i黑马：正文里的裸日期时间，如 "2026-12-17 18:05"
    re.compile(r'(20\d{2}-\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2})'),
    # CCFA："发布时间：2026/08/18"
    re.compile(r'发布时间[：:]\s*(20\d{2}[-/]\d{1,2}[-/]\d{1,2})'),
]


def decode_html(raw: bytes, encoding) -> str:
    """按指定编码解码，失败则自动尝试"""
    if encoding:
        try:
            return raw.decode(encoding, errors="ignore")
        except Exception:
            pass
    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="ignore")


def parse_date(token) -> datetime | None:
    """把各种日期串解析成带 +0800 时区的 datetime；解析不出返回 None。"""
    if not token:
        return None
    digits = re.sub(r"\D", "", str(token))
    if len(digits) < 8:
        return None
    try:
        y, mo, d = int(digits[:4]), int(digits[4:6]), int(digits[6:8])
        hh = int(digits[8:10]) if len(digits) >= 10 else 0
        mm = int(digits[10:12]) if len(digits) >= 12 else 0
        ss = int(digits[12:14]) if len(digits) >= 14 else 0
        return datetime(y, mo, d, hh, mm, ss, tzinfo=CST)
    except (ValueError, IndexError):
        return None


def date_from_detail(page_html: str) -> datetime | None:
    """从详情页HTML提取真实发布时间"""
    for pat in DETAIL_DATE_PATTERNS:
        m = pat.search(page_html)
        if m:
            dt = parse_date(m.group(1))
            if dt:
                return dt
    return None


def fetch_detail_date(link: str, encoding) -> datetime | None:
    """进详情页抓发布时间；失败返回 None"""
    try:
        r = requests.get(link, headers=HEAD, timeout=12, allow_redirects=True)
        r.raise_for_status()
        return date_from_detail(decode_html(r.content, encoding))
    except Exception:
        return None


def extract_items(page_html: str, rule: dict) -> list:
    """按规则提取 (标题, 链接, 时间串或None)"""
    scope = page_html
    if rule.get("block"):
        m = re.search(rule["block"], page_html, re.S)
        if m:
            scope = m.group(1)

    seen = set()
    items = []
    for m in re.finditer(rule["pattern"], scope, re.S):
        g = m.groups()
        if len(g) >= 3:
            if rule.get("triple_order") == "link,title,date":
                # 广告门：链接 / 标题 / 日期
                link, title, date_token = g[0], g[1], g[2]
            else:
                # 默认（电商报）：链接 / 日期 / 标题
                link, date_token, title = g[0], g[1], g[2]
        else:
            link, title, date_token = g[0], g[1], None

        title = html_mod.unescape(re.sub(r"\s+", " ", title)).strip()
        link = html_mod.unescape(link).strip()
        if not title or not link:
            continue
        if any(kw in title for kw in rule.get("skip", [])):
            continue
        if title in seen:
            continue
        seen.add(title)

        if link.startswith("/") or not link.startswith("http"):
            link = urljoin(rule["url"], link)

        # 从URL提取日期（date_mode=url）
        if not date_token and rule.get("date_mode") == "url" and rule.get("date_re"):
            dm = re.search(rule["date_re"], link)
            if dm:
                date_token = dm.group(0)

        items.append((title, link, date_token))
        if len(items) >= rule.get("max", 30) * 3:  # 详情页过滤前多取一些，避免丢弃后不足
            break
    return items


def build_rss(name: str, site_url: str, items: list) -> str:
    """生成标准 RSS 2.0 XML；items 为 (标题, 链接, datetime)"""
    now = datetime.now(CST)
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0"><channel>',
        f"<title>{escape(name)}</title>",
        f"<link>{escape(site_url)}</link>",
        f"<description>{escape(name)}资讯（网页转RSS·真实发布时间）</description>",
        f"<lastBuildDate>{format_datetime(now)}</lastBuildDate>",
    ]
    for title, link, dt in items:
        # 拆分 CDATA 结束标记，防止标题含 ]]> 破坏 XML 结构
        cdata_title = (title or "").replace("]]>", "]]]]><![CDATA[>")
        parts.append(
            "<item>"
            f"<title><![CDATA[{cdata_title}]]></title>"
            f"<link>{escape(link)}</link>"
            f"<guid isPermaLink=\"true\">{escape(link)}</guid>"
            f"<pubDate>{format_datetime(dt)}</pubDate>"
            f"<source url=\"{escape(site_url)}\">{escape(name)}</source>"
            "</item>"
        )
    parts += ["</channel>", "</rss>"]
    return "\n".join(parts)


def crawl_site(site_id: str, rule: dict, output_dir: Path) -> int:
    """抓单站并写出 RSS，返回带真实时间的条目数"""
    out = output_dir / f"{site_id}.xml"
    raw_items = []
    try:
        resp = requests.get(rule["url"], headers=HEAD, timeout=25)
        resp.raise_for_status()
        page_html = decode_html(resp.content, rule.get("encoding"))
        raw_items = extract_items(page_html, rule)
    except Exception as e:
        print(f"[spider] {rule['name']}: 列表页抓取失败 {e}；写空 RSS 兜底", file=sys.stderr)

    # 第一步：能直接从 URL / 列表页拿到时间的
    resolved = []
    need_detail = []
    for title, link, token in raw_items:
        dt = parse_date(token)
        if dt:
            resolved.append((title, link, dt))
        elif rule.get("date_mode") == "detail":
            need_detail.append((title, link))
        # 取不到时间且非 detail 模式 → 直接丢弃，绝不冒充当天

    # 第二步：并发进详情页补时间
    if need_detail:
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {
                ex.submit(fetch_detail_date, link, rule.get("encoding")): (title, link)
                for title, link in need_detail
            }
            for f in as_completed(futs):
                title, link = futs[f]
                try:
                    dt = f.result()
                except Exception:
                    dt = None
                if dt:
                    resolved.append((title, link, dt))

    # 按真实时间倒序，截断到 max
    resolved.sort(key=lambda x: x[2], reverse=True)
    resolved = resolved[:rule.get("max", 30)]

    out.write_text(build_rss(rule["name"], rule["url"], resolved), encoding="utf-8")
    print(f"[spider] {rule['name']}: 抓取 {len(raw_items)} 条 → 有时间 {len(resolved)} 条"
          + (f"（丢弃无时间 {len(raw_items)-len(resolved)} 条）" if len(raw_items) != len(resolved) else ""))
    for title, _, dt in resolved[:3]:
        print(f"    - [{dt.strftime('%m-%d %H:%M')}] {title[:36]}")
    return len(resolved)


def main():
    ap = argparse.ArgumentParser(description="实体商业垂直媒体 -> RSS（真实发布时间）")
    ap.add_argument("--only", help="只抓指定站点 id（逗号分隔），默认全部")
    ap.add_argument("--output-dir", default="data", help="RSS 输出目录")
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    targets = list(SITES.keys())
    if args.only:
        wanted = {x.strip() for x in args.only.split(",")}
        targets = [x for x in targets if x in wanted]

    total = 0
    for sid in targets:
        total += crawl_site(sid, SITES[sid], out_dir)
    print(f"[spider] 完成：{len(targets)} 个站点，共 {total} 条（均带真实发布时间）")


if __name__ == "__main__":
    main()
