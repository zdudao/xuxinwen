#!/usr/bin/env python3
# coding=utf-8
"""
实体商业垂直媒体爬虫 -> 标准 RSS 2.0 文件（配置驱动，多站点）

这些中文垂直站不提供公开 RSS，只有网页资讯列表。
本脚本逐个抓取其列表页，提取标题+链接，转换成标准 RSS 文件，
供 TrendRadar 当作本地 file:// RSS 源读取，完整复用 AI 研判 + 日报发布流程。

用法：
    python tools/vertical_spider.py                      # 抓全部站点
    python tools/vertical_spider.py --only linkshop      # 只抓某站
    python tools/vertical_spider.py --output-dir data    # 指定输出目录

设计原则：
    - 只依赖 requests（TrendRadar 已内置），不引入新依赖
    - 每站独立 try/except，单站失败不影响其他站；失败写空 RSS 兜底
    - 站点规则集中在 SITES 配置，新增站点只需加一条配置
"""

import argparse
import html as html_mod
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urljoin
from xml.sax.saxutils import escape

try:
    import requests
except ImportError:
    print("[spider] 缺少 requests，请先安装", file=sys.stderr)
    sys.exit(0)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
CST = timezone(timedelta(hours=8))

# ============ 站点规则配置 ============
# pattern: 正则，至少两个捕获组 —— 第1组=链接，第2组=标题
# title_from: "text"(默认, 标签文字) / "alt"(img alt) / "attr"(链接的某个属性)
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
        "skip": ["大会", "论坛", "峰会", "研修"],
        "max": 30,
    },
    "linkshop": {
        "name": "联商网",
        "url": "https://www.linkshop.com/news/",
        "encoding": "gb18030",
        "pattern": r'<a[^>]*href=["\']([^"\']+\.shtml)["\'][^>]*title=["\']([^"\']{8,80})["\']',
        "skip": ["大会", "论坛", "峰会"],
        "max": 30,
    },
    "canyin88": {
        "name": "餐饮老板内参",
        "url": "https://www.canyin88.com/",
        "encoding": "utf-8",
        "pattern": r'<a[^>]*href=["\']([^"\']+\.html)["\'][^>]*>\s*<img[^>]*alt=["\']([^"\']{8,80})["\']',
        "skip": ["大会", "论坛", "峰会", "招聘"],
        "max": 30,
    },
    "ccfa": {
        "name": "中国连锁经营协会",
        "url": "https://www.ccfa.org.cn/",
        "encoding": "utf-8",
        "pattern": r'<span>\s*<a[^>]*href=["\']([^"\']+)["\'][^>]*>\s*([^<]{6,80}[\u4e00-\u9fa5][^<]{0,40})\s*</a>',
        "skip": [],
        "max": 30,
    },
    "guandian": {
        "name": "观点网·商场零售",
        "url": "https://www.guandian.cn/mall/",
        "encoding": "utf-8",
        # 标题取 title= 完整版（显示文字被网站截断成"...")
        "pattern": r'<a\s+href=["\']([^"\']*/(?:article|blogComment)/[^"\']+\.html)["\']\s+title=["\']([^"\']{8,120})["\']',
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
        "skip": ["大会", "论坛", "峰会"],
        "max": 30,
    },
    "dsb": {
        "name": "电商报·平台快讯",
        "url": "https://www.dsb.cn/",
        "encoding": "utf-8",
        # 抓实时快讯流：标题在 span.site-flash-item-title（美团/外卖/餐饮团购/即时零售高相关）
        "pattern": r'<a[^>]*class="site-flash-item"[^>]*href=["\']([^"\']*/news/[a-z0-9]{10,})["\'][^>]*>.*?<span class="site-flash-item-title">([^<]{6,120})</span>',
        "skip": [],
        "max": 30,
    },
    "iheima": {
        "name": "i黑马·创业",
        "url": "https://www.iheima.com/",
        "encoding": "utf-8",
        "pattern": r'<a class="title" href=["\']([^"\']*article-\d+\.html)["\'][^>]*>([^<]{6,150})</a>',
        "skip": ["周报"],
        "max": 30,
    },
    "ebrun": {
        "name": "亿邦动力·电商零售",
        "url": "https://www.ebrun.com/",
        "encoding": "utf-8",
        # 标题取 title= 完整版；首页链接量大，取前 40 条
        "pattern": r'<a[^>]*href=["\']([^"\']*/\d{8}/\d+\.shtml)["\'][^>]*title=["\']([^"\']{8,120})["\']',
        "skip": ["研修班", "研修", "课程", "服务中心"],
        "max": 40,
    },
    "adquan": {
        "name": "广告门·营销案例",
        "url": "https://www.adquan.com/",
        "encoding": "utf-8",
        "pattern": r'<a class="article_2_href" href=["\']([^"\']*/article/\d+)["\'][^>]*>\s*<p class="article_2_p">([^<]{6,120})</p>',
        "skip": ["招聘", "招文案", "代运营公司"],
        "max": 30,
    },
}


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


def extract_items(page_html: str, rule: dict) -> list:
    """按规则提取 (标题, 链接) 列表"""
    scope = page_html
    if rule.get("block"):
        m = re.search(rule["block"], page_html, re.S)
        if m:
            scope = m.group(1)

    pairs = re.findall(rule["pattern"], scope, re.S)
    seen = set()
    items = []
    for link, title in pairs:
        title = html_mod.unescape(re.sub(r"\s+", " ", title)).strip()
        link = html_mod.unescape(link).strip()
        if not title or not link:
            continue
        if any(kw in title for kw in rule.get("skip", [])):
            continue
        if title in seen:
            continue
        seen.add(title)
        # 相对链接转绝对
        if link.startswith("/"):
            link = urljoin(rule["url"], link)
        elif not link.startswith("http"):
            link = urljoin(rule["url"], link)
        items.append((title, link))
        if len(items) >= rule.get("max", 30):
            break
    return items


def build_rss(name: str, site_url: str, items: list) -> str:
    """生成标准 RSS 2.0 XML"""
    now = datetime.now(CST)
    pub = now.strftime("%a, %d %b %Y %H:%M:%S +0800")
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0"><channel>',
        f"<title>{escape(name)}</title>",
        f"<link>{escape(site_url)}</link>",
        f"<description>{escape(name)}资讯（网页转RSS）</description>",
        f"<lastBuildDate>{pub}</lastBuildDate>",
    ]
    for title, link in items:
        parts.append(
            "<item>"
            f"<title><![CDATA[{title}]]></title>"
            f"<link>{escape(link)}</link>"
            f"<guid isPermaLink=\"true\">{escape(link)}</guid>"
            f"<pubDate>{pub}</pubDate>"
            f"<source url=\"{escape(site_url)}\">{escape(name)}</source>"
            "</item>"
        )
    parts += ["</channel>", "</rss>"]
    return "\n".join(parts)


def crawl_site(site_id: str, rule: dict, output_dir: Path) -> int:
    """抓单站并写出 RSS，返回条目数"""
    out = output_dir / f"{site_id}.xml"
    items = []
    try:
        resp = requests.get(
            rule["url"],
            headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
            timeout=25,
        )
        resp.raise_for_status()
        page_html = decode_html(resp.content, rule.get("encoding"))
        items = extract_items(page_html, rule)
        print(f"[spider] {rule['name']}: 抓取 {len(items)} 条")
        for title, _ in items[:3]:
            print(f"    - {title[:40]}")
    except Exception as e:
        print(f"[spider] {rule['name']}: 抓取失败 {e}；写空 RSS 兜底", file=sys.stderr)

    out.write_text(build_rss(rule["name"], rule["url"], items), encoding="utf-8")
    return len(items)


def main():
    ap = argparse.ArgumentParser(description="实体商业垂直媒体 -> RSS")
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
    print(f"[spider] 完成：{len(targets)} 个站点，共 {total} 条")


if __name__ == "__main__":
    main()
