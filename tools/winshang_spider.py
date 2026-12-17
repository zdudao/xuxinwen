#!/usr/bin/env python3
# coding=utf-8
"""
赢商网资讯爬虫 -> 标准 RSS 2.0 文件

赢商网（news.winshang.com）不提供公开 RSS，只有网页资讯列表。
本脚本抓取其首页主列表，转换成标准 RSS 文件，供 TrendRadar 当作普通 RSS 源读取，
从而完整复用现有的 AI 研判 + 日报生成 + 发布流程。

用法：
    python tools/winshang_spider.py
    python tools/winshang_spider.py --output /path/to/winshang.xml

设计原则：
    - 只依赖 requests（TrendRadar 已内置），不引入新依赖
    - 抓取失败时写出空 RSS（0 条目），保证主流程不被拖垮
    - 文章链接统一升级为 https
"""

import argparse
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

try:
    import requests
except ImportError:
    print("[winshang] 缺少 requests，请先安装", file=sys.stderr)
    sys.exit(0)  # 不阻塞主流程

SOURCE_URL = "https://news.winshang.com/"
DEFAULT_OUTPUT = "data/winshang.xml"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
CST = timezone(timedelta(hours=8))


def fetch_html(url: str, timeout: int = 20) -> str:
    """抓取赢商网首页 HTML"""
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    resp = requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.text


def parse_items(html: str) -> list:
    """从首页主列表 div.wnewslist 提取 (title, link) 列表"""
    block = re.search(r'<div class="wnewslist">(.*?)</ul>\s*</div>', html, re.S)
    if not block:
        return []
    pairs = re.findall(
        r'<a[^>]*href=["\']([^"\']+)["\'][^>]*>\s*([^<]{4,120}?)\s*</a>',
        block.group(1),
    )
    items = []
    seen = set()
    for link, title in pairs:
        title = re.sub(r"\s+", " ", title).strip()
        link = link.strip().replace("http://", "https://", 1)
        if not title or link in seen:
            continue
        seen.add(link)
        items.append((title, link))
    return items


def build_rss(items: list) -> str:
    """生成标准 RSS 2.0 XML"""
    now = datetime.now(CST)
    pub_date = now.strftime("%a, %d %b %Y %H:%M:%S +0800")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0">',
        "  <channel>",
        "    <title>赢商网资讯</title>",
        f"    <link>{SOURCE_URL}</link>",
        "    <description>赢商网商业地产与零售资讯（网页转 RSS）</description>",
        f"    <lastBuildDate>{pub_date}</lastBuildDate>",
    ]
    for title, link in items:
        lines += [
            "    <item>",
            f"      <title><![CDATA[{title}]]></title>",
            f"      <link>{escape(link)}</link>",
            f"      <guid isPermaLink=\"true\">{escape(link)}</guid>",
            f"      <pubDate>{pub_date}</pubDate>",
            "      <source url=\"" + SOURCE_URL + "\">赢商网</source>",
            "    </item>",
        ]
    lines += ["  </channel>", "</rss>"]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="赢商网 -> RSS")
    parser.add_argument("--url", default=SOURCE_URL, help="资讯列表页 URL")
    parser.add_argument("--output", default=DEFAULT_OUTPUT, help="RSS 输出路径")
    parser.add_argument("--timeout", type=int, default=20, help="请求超时秒数")
    args = parser.parse_args()

    items = []
    try:
        html = fetch_html(args.url, args.timeout)
        items = parse_items(html)
        print(f"[winshang] 抓取成功，提取 {len(items)} 条")
        for title, _ in items[:5]:
            print(f"  - {title}")
    except Exception as e:
        print(f"[winshang] 抓取失败：{e}；写出空 RSS 兜底", file=sys.stderr)

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_rss(items), encoding="utf-8")
    print(f"[winshang] 已写出 {out}（{len(items)} 条）")


if __name__ == "__main__":
    main()
