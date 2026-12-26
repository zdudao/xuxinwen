# -*- coding: utf-8 -*-
"""V1 证据链回归测试：海口火灾案例（2026-12-18 第179期）。

用法（在仓库根目录或任意目录）：
    python tools/test_evidence_chain.py          # 纯本地，不发网络，23+ 项断言
    python tools/test_evidence_chain.py --live   # 额外跑真实 Bing 反查 + 正文抓取

样本固定为 tools/trendradar/output/html/2026-12-18/17-49.html 中的
「海口餐厅火灾致6死3伤事故调查报告」。该话题在原始 HTML 里只有百度搜索页，
没有原链、没有正文——是"输入决定输出"的典型案例，必须永久保留为回归样本。
"""
import sys
import os
import json
import copy
import importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
spec = importlib.util.spec_from_file_location("cd", os.path.join(HERE, "convert_daily.py"))
cd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cd)

RAW = os.path.join(ROOT, "tools", "trendradar", "output", "html", "2026-12-18", "17-49.html")
FIRE_TITLE_KWS = ("海口", "火灾")

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))


def load_data():
    with open(RAW, encoding="utf-8") as f:
        html = f.read()
    return cd.parse_trendradar(html)


def find_fire(data):
    items = [i for g in data["groups"] for i in g["items"]]
    hits = [i for i in items if all(k in i.get("title", "") for k in FIRE_TITLE_KWS)]
    return hits[0] if hits else None


def test_local():
    data = load_data()
    items = [i for g in data["groups"] for i in g["items"]]
    print(f"[info] date={data['date']} hh_mm={data['hh_mm']} items={len(items)}")

    h = find_fire(data)
    check("找到海口火灾样本", h is not None, (h or {}).get("title", ""))
    if h is None:
        return

    # V1-1 稳定 ID 与字段打底
    required = ["item_id", "event_id", "group_id", "discovery_source", "discovery_url",
                "original_link", "source_type", "evidence_status",
                "evidence_candidates", "risk_flags", "retrieved_at",
                "event_at", "published_at", "announced_at", "discovery_time", "trend_time"]
    check("V1-1 字段完整", not [k for k in required if k not in h],
          f"缺: {[k for k in required if k not in h]}")
    check("item_id 格式", h["item_id"].startswith("it-") and len(h["item_id"]) == 15, h["item_id"])
    check("源头判为话题", h["source_type"] == "topic", h["source_type"])
    check("高风险标记消防安全", "消防安全" in h["risk_flags"], str(h["risk_flags"]))
    check("默认证据状态=title_only", h["evidence_status"] == cd.EVIDENCE_TITLE_ONLY,
          h["evidence_status"])

    # V1-2 话题证据解析（关搜索 → 显式 no_candidate）
    stat = cd.resolve_topic_evidence(data, enable_search=False)
    check("话题解析统计", stat["topics"] >= 1 and stat["high_risk"] >= 1,
          json.dumps(stat, ensure_ascii=False))
    check("无原链→no_candidate", h["evidence_status"] == cd.EVIDENCE_NO_CANDIDATE,
          h["evidence_status"])

    # V1-3 抓不到正文时不用线索冒充正文
    bs = cd.enrich_briefs(data, enable_fetch=False)
    check("抓不到正文→显式线索标记",
          h.get("brief", "").startswith("【仅标题线索·无正文】"), h.get("brief", "")[:70])
    check("抓不到正文→无 full_text", not h.get("full_text"), str(h.get("full_text", ""))[:40])
    print(f"[info] 正文补给统计: {json.dumps(bs, ensure_ascii=False)}")

    # V1-4 prompt 携带证据状态与风险标记
    prompt = cd.build_ai_prompt(data)
    check("prompt 带材料等级", ("线索（无正文）" in prompt or "候选源正文" in prompt))
    check("prompt 带高风险约束", "高风险·未核实" in prompt and "不得给出具体经营指令" in prompt)
    check("prompt 带消防安全标记", "消防安全" in prompt)

    # V1-5 高风险闸门（负向 / 正向）
    ai_stub = {"stories": [], "actions": [], "insights": [], "signals": []}
    qa = cd.qa_report(data, ai_stub, [])
    gate = [c for c in qa["checks"] if c["name"] == "高风险证据闸门"]
    check("高风险闸门触发", bool(gate) and not gate[0]["ok"], json.dumps(gate, ensure_ascii=False))
    check("闸门列出海口火灾",
          any("海口" in x["title"] for x in qa["evidence"]["high_risk_unverified"]))
    check("证据链字段记录", qa["evidence"]["fields"]["total"] == len(items),
          json.dumps(qa["evidence"]["fields"], ensure_ascii=False)[:160])
    data2 = copy.deepcopy(data)
    for i in [x for g in data2["groups"] for x in g["items"] if x.get("risk_flags")]:
        i["evidence_status"] = cd.EVIDENCE_VERIFIED
    gate2 = [c for c in cd.qa_report(data2, ai_stub, [])["checks"]
             if c["name"] == "高风险证据闸门"]
    check("有可信正文则闸门放行", bool(gate2) and gate2[0]["ok"])

    # 候选正文路径：给材料就该让它用，但须标注来源、不给经营指令
    d3 = {"date": "2026-12-20", "groups": [{"name": "监管", "items": [{
        "title": "某地餐厅火灾事故调查报告", "source": "百度热搜",
        "full_text": "经调查认定，焊工在屋顶电焊，高温焊渣引燃可燃物，动火作业未审批。事故造成6死3伤。",
        "brief": "经调查认定，焊工在屋顶电焊，高温焊渣引燃可燃物，动火作业未审批。",
        "risk_flags": ["消防安全"], "evidence_status": cd.EVIDENCE_CANDIDATE}]}]}
    p3 = cd.build_ai_prompt(d3)
    check("候选正文高风险标注", "高风险·候选源正文" in p3 and "可引用但须注明" in p3)

    # full_text / brief 关键段提取（合成 HTML，证明不只取开头 240 字）
    synthetic = ("<html><body>" + "导航版权声明" * 30
                 + "<p>2026年9月3日，海口市一餐厅突发火灾。</p>"
                 + "<p>经调查认定，招牌安装工人在屋顶电焊，高温焊渣掉落引燃可燃物，动火作业未审批。</p>"
                 + "<p>事故造成6人死亡3人受伤，相关部门已立案查处。</p></body></html>")
    full = cd._extract_body(synthetic, max_len=cd._FULL_TEXT_MAX)
    brief = cd._brief_from_full(full)
    check("full_text 保留全文", "焊渣" in full and "未审批" in full, full[:110])
    check("brief 提取关键段", "焊渣" in brief, brief[:110])
    check("brief 长度受限", len(brief) <= cd._BRIEF_MAX, str(len(brief)))

    # 正常媒体文章抓到正文 → verified（桩替换，不发网络）
    d4 = {"date": "2026-12-20", "groups": [{"name": "test", "count": 1, "items": [{
        "title": "某品牌宣布降价", "link": "https://thepaper.cn/news/1", "source": "澎湃新闻",
        "source_type": "media", "evidence_status": cd.EVIDENCE_TITLE_ONLY,
        "risk_flags": [], "summary": "", "brief": "", "full_text": ""}]}]}
    orig = cd._fetch_article_brief
    cd._fetch_article_brief = lambda url, max_len=None: ("这是一段来自澎湃新闻的真实正文，讲的是某品牌宣布降价百分之二十。" * 6)
    cd.enrich_briefs(d4, enable_fetch=True)
    cd._fetch_article_brief = orig
    it4 = d4["groups"][0]["items"][0]
    check("媒体正文=verified", it4["evidence_status"] == cd.EVIDENCE_VERIFIED, it4["evidence_status"])
    check("媒体正文有 full_text", bool(it4.get("full_text")))
    check("媒体 brief 含关键信息", "降价" in it4.get("brief", ""))

    # 金十等正文只在 meta 的站点：改成 <p> 优先后不能把它改坏
    meta_only = ('<html><head><meta name="description" content="金十数据12月18日讯，日前某企业宣布召回部分车辆共计50191辆，'
                 '召回编号S2026M0156V，涉及泊车辅助系统软件控制策略，向监管部门备案了召回计划。"></head>'
                 '<body><p>导航</p></body></html>')
    mb = cd._extract_body(meta_only, max_len=cd._FULL_TEXT_MAX)
    check("meta-only 站点仍可提取正文", "50191" in mb and "S2026M0156V" in mb, mb[:110])

    # ── V2：full_text 完整度 + key_facts 结构化提取 + brief 优先 ──
    long_html = "<html><body>" + "".join(
        f"<p>第{i}段内容，涉及实体商业经营与监管的详细描述，长度足够触发提取。</p>"
        for i in range(120)) + "</body></html>"
    long_full = cd._extract_body(long_html, max_len=cd._FULL_TEXT_MAX)
    check("V2-1 长文不截断", len(long_full) > 4000, f"len={len(long_full)}")

    syn2 = ("<html><body>"
            "<p>2026年9月3日，海口市一餐厅突发火灾。</p>"
            "<p>经调查认定，招牌安装工人在屋顶电焊，高温焊渣掉落引燃可燃物，动火作业未审批。</p>"
            "<p>事故造成6人死亡3人受伤。</p>"
            "<p>相关部门已对涉事企业立案查处并责令停业整改。</p>"
            "</body></html>")
    f2 = cd._extract_body(syn2, max_len=cd._FULL_TEXT_MAX)
    kf = cd._extract_key_facts(f2)
    check("V2-2 cause 含焊渣/引燃", kf["cause"] and ("焊渣" in kf["cause"]["text"] or "引燃" in kf["cause"]["text"]),
          str(kf.get("cause")))
    check("V2-2 finding 含认定", kf["finding"] and "认定" in kf["finding"]["text"], str(kf.get("finding")))
    check("V2-2 penalty 含立案", kf["penalty"] and "立案" in kf["penalty"]["text"], str(kf.get("penalty")))
    check("V2-2 result 含伤亡", kf["result"] and ("死亡" in kf["result"]["text"] or "受伤" in kf["result"]["text"]),
          str(kf.get("result")))
    check("V2-2 dates 提取", any("9月3日" in d["text"] for d in kf["dates"]), str(kf["dates"]))
    check("V2-2 source_span 可回指",
          all(v["span_verified"] for v in [kf["cause"], kf["finding"]] if v), "")
    check("V2-2 impact 无则 None", kf["impact"] is None or kf["impact"].get("text"), "")

    b2 = cd._brief_from_full(f2, "测试", kf)
    check("V2-3 brief 含 key_facts 核心", "焊渣" in b2 or "认定" in b2, b2[:110])

    plain = "<html><body><p>某品牌宣布部分产品降价百分之二十，门店从下周起执行新价格。</p></body></html>"
    pf = cd._extract_body(plain, max_len=cd._FULL_TEXT_MAX)
    kfp = cd._extract_key_facts(pf)
    check("V2-2 无处罚字段→None", kfp["penalty"] is None, str(kfp.get("penalty")))

    # ── V3：时间结构化 + evidence_sources + 中间产物落盘 + event_id ──
    syn3 = ("<html><body><p>2026年9月3日，海口市一餐厅突发火灾。</p>"
            "<p>经调查认定，焊渣引燃可燃物。</p>"
            "<p>12月17日，官方通报了事故调查报告。</p></body></html>")
    f3 = cd._extract_body(syn3, max_len=cd._FULL_TEXT_MAX)
    t3 = cd._extract_times(f3)
    check("V3-1 event_at 提取", t3["event_at"]["value"]
          and "9月3日" in t3["event_at"]["value"], str(t3["event_at"]))
    check("V3-1 announced_at 提取", t3["announced_at"]["value"]
          and "17日" in t3["announced_at"]["value"], str(t3["announced_at"]))
    check("V3-1 auto_extracted 标注",
          t3["event_at"]["verification_status"] == "auto_extracted")
    check("V3-1 找不到→unknown", cd._extract_times("无日期文本")["event_at"]["value"] == "")

    d5 = {"date": "2026-12-20", "hh_mm": "10-00", "groups": [{"name": "监管", "items": [{
        "title": "测试", "discovery_source": "百度热搜", "discovery_url": "https://baidu.com/s?wd=x",
        "source_type": "topic", "evidence_candidates": [{
            "source_name": "澎湃", "source_type": "media", "url": "https://thepaper.cn/1",
            "verification_status": "media_domain"}],
        "resolved_link": "https://thepaper.cn/1"}]}]}
    es = cd._build_evidence_sources(d5["groups"][0]["items"][0])
    check("V3-2 含 discovery 源", any(s["role"] == "discovery" for s in es))
    check("V3-2 含 evidence 源",
          any(s["role"] == "evidence" and s["source_type"] == "media" for s in es))
    check("V3-2 resolved 标 selected", any(s.get("selected") for s in es))

    import tempfile
    tmp2 = tempfile.mkdtemp()
    lp = cd._dump_evidence_ledger(
        d5, {"stories": []}, {"passed": True, "summary": "通过", "evidence": {}}, 180, tmp2)
    check("V3-3 落盘文件存在", os.path.exists(lp))
    check("V3-3 含 item_id/anchor", "final_html_anchor" in open(lp, encoding="utf-8").read())

    check("V3-4 event_id 格式",
          h["event_id"].startswith("ev-") and len(h["event_id"]) == 15, h["event_id"])

    # ── V4-1：prompt 逐条带结构化材料（key_facts / 时间 / 来源）──
    d6 = {"date": "2026-12-20", "groups": [{"name": "监管", "count": 1, "items": [{
        "title": "海口餐厅火灾致6死3伤事故调查报告", "source": "百度热搜",
        "evidence_status": cd.EVIDENCE_CANDIDATE, "risk_flags": ["消防安全"],
        "brief": "调查认定焊渣引燃",
        "full_text": "2026年9月3日，海口市一餐厅突发火灾。经调查认定，焊渣引燃可燃物。",
        "key_facts": {
            "cause": {"text": "焊工在屋顶电焊，高温焊渣掉落引燃可燃物，动火作业未审批",
                      "source_span": "x", "span_verified": True},
            "finding": {"text": "经调查认定，招牌安装工人在屋顶电焊",
                        "source_span": "x", "span_verified": False},
            "penalty": None,
            "result": {"text": "事故造成6人死亡3人受伤", "source_span": "x", "span_verified": True},
            "rectification": None, "impact": None, "dates": []},
        "event_at": cd._t("2026年9月3日", "full_text", "auto_extracted"),
        "announced_at": cd._t("12月17日", "full_text", "auto_extracted"),
        "trend_time": cd._t("16:35~16:48", "trendradar_html", "verified"),
        "discovery_source": "百度热搜", "discovery_url": "https://baidu.com/s?wd=x",
        "evidence_candidates": [{"source_name": "澎湃", "source_type": "media",
                                 "url": "https://thepaper.cn/1",
                                 "verification_status": "media_domain"}],
        "resolved_link": "https://thepaper.cn/1",
    }]}]}
    p6 = cd.build_ai_prompt(d6)
    check("V4-1 关键事实行", "关键事实：cause=「焊工在屋顶电焊" in p6 and "(已回指)" in p6)
    check("V4-1 未回指标注", "finding=「经调查认定，招牌安装工人在屋顶电焊」(未回指)" in p6)
    check("V4-1 关键事实字段顺序", p6.index("cause=") < p6.index("finding=") < p6.index("result="))
    check("V4-1 时间行",
          "时间：事件=2026年9月3日(auto) / 公布=12月17日(auto) / 在榜=16:35~16:48(verified)" in p6)
    check("V4-1 来源行",
          "来源：发现=百度热搜；证据=澎湃(media_domain,selected)；候选1条" in p6)
    check("V4-1 空字段不输出", "penalty=" not in p6 and "impact=" not in p6)
    check("V4-1 高风险标注仍在", "高风险·候选源正文" in p6 and "可引用但须注明" in p6)


def test_live():
    """真实 Bing 反查 + 正文抓取：验证海口火灾终于拿到动火/焊渣材料。"""
    data = load_data()
    ev = cd.resolve_topic_evidence(data, enable_search=True)
    bs = cd.enrich_briefs(data, enable_fetch=True)
    print(f"[live] ev={json.dumps(ev, ensure_ascii=False)}")
    print(f"[live] bs={json.dumps(bs, ensure_ascii=False)}")
    h = find_fire(data)
    if h is None:
        check("live: 找到样本", False)
        return
    full = h.get("full_text", "")
    brief = h.get("brief", "")
    check("live: 反查拿到候选", len(h.get("evidence_candidates", [])) >= 1,
          str(len(h.get("evidence_candidates", []))))
    check("live: full_text 有动火细节", "动火" in full and "焊渣" in full and "电焊" in full,
          f"len={len(full)}")
    check("live: brief 带出因果事实", "焊渣" in brief or "电焊" in brief, brief[:110])
    check("live: 话题候选仍为 candidate_only（候选制不自动采信）",
          h["evidence_status"] == cd.EVIDENCE_CANDIDATE, h["evidence_status"])
    prompt = cd.build_ai_prompt(data)
    line = [x for x in prompt.splitlines() if "海口" in x][0]
    check("live: AI 输入含焊渣/电焊", "焊渣" in line and "电焊" in line, line[:160])
    check("live: AI 输入标注候选源", "候选源正文" in line)
    qa = cd.qa_report(data, {"stories": [], "actions": [], "insights": [], "signals": []}, [])
    gate = [c for c in qa["checks"] if c["name"] == "高风险证据闸门"]
    check("live: 4条高风险均取得正文（海口火灾=候选源，不拖整期降级）",
          bool(gate) and gate[0]["ok"] and "其中 1 条为候选源正文" in gate[0]["detail"]
          and not qa["evidence"]["high_risk_unverified"],
          json.dumps(gate, ensure_ascii=False))
    cand_titles = [x["title"] for x in qa["evidence"]["high_risk_candidate"]]
    check("live: QA 候选源列表含海口火灾",
          any("海口" in t for t in cand_titles), str(cand_titles))
    evt_t = h.get("event_at") or {}
    ann_t = h.get("announced_at") or {}
    check("live: event_at=9月3日(auto_extracted)",
          "9月3日" in evt_t.get("value", "")
          and evt_t.get("verification_status") == "auto_extracted", str(evt_t))
    check("live: announced_at=12月17日", "17日" in ann_t.get("value", ""), str(ann_t))
    check("live: evidence_sources 已构建", bool(h.get("evidence_sources")),
          str(len(h.get("evidence_sources") or [])))
    check("live: trend_time 来自原始 HTML",
          bool((h.get("trend_time") or {}).get("value")), str(h.get("trend_time")))


def test_degraded_render():
    """闸门两级降级版：
    hard（无正文）→ 整期横幅 + 逐条「高风险·待核实」，页面无运营词；
    candidate（候选源已有正文）→ 不进整期横幅，只逐条「高风险·候选源·待核实」；
    正常期 → 两种元素都不出现。QA 同步记录 high_risk_unverified / high_risk_candidate。
    """
    import tempfile
    tmp = tempfile.mkdtemp()
    base = {"date": "2026-12-20", "hh_mm": "10-00", "rss_items": [],
            "ai_blocks": [], "degraded": False, "total": 1, "filtered": 1}
    ai = {"stories": [], "signals": [], "actions": [], "insights": [], "headline": "测试头条"}
    risk = {"title": "海口餐厅火灾致6死3伤事故调查报告",
            "link": "https://www.baidu.com/s?wd=x", "source": "百度热搜",
            "source_type": "media",
            "risk_flags": ["消防安全"], "evidence_status": cd.EVIDENCE_NO_CANDIDATE}
    d = dict(base)
    d["groups"] = [{"name": "监管", "count": 1, "items": [risk]}]
    h = cd.render_daily(d, ai, 180, tmp)
    for s in ('<div class="review-note"', '<div class="risk-badge"',
              "高风险·待核实", "本期 1 条高风险新闻待核实", "相关结论以官方通报为准"):
        check("降级版渲染含 " + s, s in h)
    for s in ("待人工确认版", "请人工确认后再发布", "人工确认后再发布"):
        check("读者页不出现运营词 " + s, s not in h)

    # 候选源已有正文：海口火灾反查到澎湃 2865 字 → 不拖整期降级
    cand = {"title": "海口餐厅火灾致6死3伤事故调查报告",
            "link": "https://www.baidu.com/s?wd=x", "source": "百度热搜",
            "source_type": "media",
            "risk_flags": ["消防安全"], "evidence_status": cd.EVIDENCE_CANDIDATE,
            "resolved_link": "https://www.thepaper.cn/newsDetail_forward_xxx",
            "full_text": "调查认定起火原因为焊渣引燃可燃物，动火作业未经审批……" * 40,
            "brief": "据报道，调查认定动火作业焊渣引燃，相关审批手续缺失"}
    d3 = dict(base)
    d3["groups"] = [{"name": "监管", "count": 1, "items": [cand]}]
    h3 = cd.render_daily(d3, ai, 180, tmp)
    check("候选源不触发整期待确认横幅", '<div class="review-note"' not in h3)
    check("候选源仍逐条标注", '<div class="risk-badge"' in h3
          and "高风险·候选源·待核实" in h3 and "以官方通报为准" in h3)
    check("候选源读者页不出现运营词", "人工确认" not in h3 and "再发布" not in h3)

    ok = {"title": "某品牌宣布降价", "link": "https://thepaper.cn/news/1",
          "source": "澎湃新闻", "source_type": "media",
          "risk_flags": [], "evidence_status": cd.EVIDENCE_VERIFIED}
    d2 = dict(base)
    d2["groups"] = [{"name": "市场", "count": 1, "items": [ok]}]
    h2 = cd.render_daily(d2, ai, 180, tmp)
    check("正常期不出现待确认横幅", '<div class="review-note"' not in h2)
    check("正常期不出现风险标记", '<div class="risk-badge"' not in h2)

    # QA 两级记录：stories 与新闻数对齐，隔离其他硬检查，单独验证闸门
    def _ai_one(title):
        return {"stories": [{"title": title, "fact": "事实", "read": "影响", "act": "动作"}],
                "signals": [], "actions": [], "insights": [], "headline": "测试头条"}

    qa = cd.qa_report(d, _ai_one(risk["title"]), [])
    check("QA(D1): 硬未核实归材料不足不阻断",
          qa["passed"] is True and qa["publish_gate"]["block"] is False
          and any(x["code"] == "high_risk_no_body" for x in qa["soft_warnings"]))
    check("QA: 硬未核实进 high_risk_unverified",
          len(qa["evidence"]["high_risk_unverified"]) == 1
          and len(qa["evidence"]["high_risk_candidate"]) == 0)
    check("QA(D1): 材料不足 summary 如实提示", qa["summary"] == "通过（含材料不足提示）")
    qa3 = cd.qa_report(d3, _ai_one(cand["title"]), [])
    check("QA: 候选源不触发整期失败", qa3["passed"] is True)
    check("QA: 候选源进 high_risk_candidate",
          len(qa3["evidence"]["high_risk_candidate"]) == 1
          and len(qa3["evidence"]["high_risk_unverified"]) == 0)
    check("QA(D1): 候选源 summary 不误报硬故障", qa3["summary"].startswith("通过"))


def test_v4_qa():
    """V4-4 生成层检查：FACT 复述标题(记录项，阈值待校准) / ACT 万能句(硬) / 记录项。
    以及 V4-5 full_text 分文件落盘。"""
    import tempfile
    tmp = tempfile.mkdtemp()

    def _data_with(title, kf=None, evidence_status=None):
        it = {"title": title, "source": "百度热搜", "source_type": "media",
              "risk_flags": [],
              "evidence_status": evidence_status or cd.EVIDENCE_VERIFIED}
        if kf is not None:
            it["key_facts"] = kf
        return {"date": "2026-12-20", "hh_mm": "10-00", "rss_items": [],
                "ai_blocks": [], "degraded": False, "total": 1, "filtered": 1,
                "groups": [{"name": "监管", "count": 1, "items": [it]}]}

    # (a) FACT 复述标题：已降为记录项 → ok 恒 True，但 detail 会记录复述条数；passed 不受影响
    kf_full = {"cause": {"text": "焊工在屋顶电焊，高温焊渣引燃可燃物", "source_span": "x", "span_verified": True}}
    d = _data_with("某地餐厅火灾调查报告", kf=kf_full)
    ai_copy = {"stories": [{"fact": "某地餐厅火灾调查报告", "read": "影响", "act": "动作",
                            "fact_basis": ["cause"]}],
               "signals": [], "actions": [], "insights": [], "headline": "测试"}
    q = cd.qa_report(d, ai_copy, [])
    fr = [c for c in q["checks"] if c["name"] == "FACT 复述标题"]
    check("V4-4 FACT 复述标题降为记录项(ok=True)", bool(fr) and fr[0]["ok"] is True, str(fr))
    check("V4-4 记录项 detail 含复述条数", "1 条 fact 与标题高度重合" in fr[0]["detail"], fr[0]["detail"])
    check("V4-4 复述不阻断 passed", q["passed"] is True)

    # 无材料时复述标题 → 豁免（护栏①允许「仅标题线索」）
    d0 = _data_with("某地餐厅火灾调查报告", kf={})
    ai0 = {"stories": [{"fact": "某地餐厅火灾调查报告", "read": "影响", "act": "动作",
                        "fact_basis": []}],
           "signals": [], "actions": [], "insights": [], "headline": "测试"}
    q0 = cd.qa_report(d0, ai0, [])
    fr0 = [c for c in q0["checks"] if c["name"] == "FACT 复述标题"]
    check("V4-4 无材料复述标题豁免", bool(fr0) and fr0[0]["ok"], str(fr0))

    # (b) ACT 万能句：硬检查
    ai_blk = {"stories": [{"fact": "某地餐厅火灾调查报告", "read": "影响",
                           "act": "建议持续观察动向", "fact_basis": []}],
              "signals": [], "actions": [], "insights": [], "headline": "测试"}
    qb = cd.qa_report(d0, ai_blk, [])
    ab = [c for c in qb["checks"] if c["name"] == "ACT 万能句"]
    check("V4-4 ACT 万能句硬检查触发", bool(ab) and not ab[0]["ok"], str(ab))
    check("V4-4 万能句命中记录落 evidence", bool(qb["evidence"].get("act_blacklist_hits")))

    # (c) fact_basis 有效性（记录项）
    ai_fb = {"stories": [{"fact": "焊工电焊引燃可燃物", "read": "影响", "act": "动作",
                          "fact_basis": ["cause", "result"]}],
             "signals": [], "actions": [], "insights": [], "headline": "测试"}
    qf = cd.qa_report(d, ai_fb, [])
    fbc = [c for c in qf["checks"] if c["name"] == "fact_basis 有效性"]
    check("V4-4 fact_basis 记录项", bool(fbc) and "1/2" in fbc[0]["detail"], str(fbc))

    # (d) 深度阅读理由 / next_watch 记录项
    ai_more = {"stories": [{"fact": "焊工电焊引燃可燃物", "read": "影响", "act": "动作",
                            "fact_basis": ["cause"]}],
               "signals": [], "actions": [],
               "depth_reading": [{"title": "x", "source": "y", "recommendation_reason": "值得读"}],
               "insights": [{"title": "核心热点态势", "content": "事实\n影响\n信号",
                             "trend_type": "合流", "next_watch": ["指标1"]}],
               "headline": "测试"}
    qm = cd.qa_report(d, ai_more, [])
    nm = [c["name"] for c in qm["checks"]]
    check("V4-4 深度阅读/next_watch 记录项存在",
          "深度阅读理由完整性" in nm and "研判 next_watch 完整性" in nm)

    # (e) V4-5 full_text 分文件落盘
    d_ft = _data_with("某地餐厅火灾调查报告", kf=kf_full)
    d_ft["groups"][0]["items"][0]["full_text"] = "焊工在屋顶电焊，高温焊渣引燃可燃物。"
    d_ft["groups"][0]["items"][0]["item_id"] = "it-abc123def456"
    p = cd._dump_full_texts(d_ft, tmp)
    f = os.path.join(p, "it-abc123def456.txt")
    check("V4-5 full_text 分文件落盘", os.path.exists(f) and "焊渣" in open(f, encoding="utf-8").read())
    check("V4-5 目录命名", os.path.basename(p) == "2026-12-20-10-00", os.path.basename(p))


def test_period_resolve():
    """期数按日期唯一（修复：同日不同 HH-MM.html 重复递增期数）+ index 同日归档去重。"""
    import tempfile
    import pathlib
    tmp = tempfile.mkdtemp()

    # (1) 同日已有日报 → 复用该日期已落盘期数，不因文件名不同而 +1
    d = pathlib.Path(tmp) / "html" / "2026-12-20"
    d.mkdir(parents=True)
    (d / "05-03.html").write_text("<div>第 181 期</div>", encoding="utf-8")
    p1 = cd._resolve_period("2026-12-20", "第 180 期 第 181 期", tmp)
    check("同日不同文件名复用期数", p1 == 181, str(p1))

    # (1b) 同日多文件取最大（= 该日最后落盘编号），不回退到当日早期编号
    (d / "09-00.html").write_text("<div>第 182 期</div>", encoding="utf-8")
    p1b = cd._resolve_period("2026-12-20", "第 182 期", tmp)
    check("同日多文件取最新期数", p1b == 182, str(p1b))

    # (2) 次日无日报 → index 最大期数 +1
    p2 = cd._resolve_period("2026-12-21", "第 181 期", tmp)
    check("次日无日报则 +1", p2 == 182, str(p2))

    # (3) 无当天目录时回退 index max+1
    p3 = cd._resolve_period("2026-12-19", "第 180 期", tmp)
    check("无目录时回退 index max+1", p3 == 181, str(p3))

    # (4) index 同日归档去重：update_index 同日换文件只保留一条，不追加
    mini_idx = os.path.join(tmp, "index.html")
    open(mini_idx, "w", encoding="utf-8").write(
        '<html><body>\n'
        '<div class="edition">第 179 期　·　2026年12月19日　·　每日更新</div>\n'
        '<a class="lead reveal" href="html/2026-12-19/15-17.html" target="_blank" rel="noopener">'
        '<div class="lead-label">今日头条 · TODAY</div><div class="lead-title">旧</div>'
        '<div class="lead-meta">x</div><span class="lead-cta">y</span></a>\n'
        '<div class="sec-label">往期归档</div>\n'
        '<div class="month-sep"><span>2026年12月</span></div><div class="list">\n'
        '        <a class="item" href="html/2026-12-19/15-17.html" target="_blank" rel="noopener">\n'
        '            <span class="item-date">2026.12.19</span>\n'
        '            <span class="item-title">旧</span>\n'
        '            <span class="item-arrow">→</span>\n'
        '        </a>\n'
        '</div>\n'
        '<div class="f-copy">每天 5 分钟　·　最后更新 2026年12月19日　·　共 179 期</div>\n'
        '</body></html>\n')
    data_1220 = {"date": "2026-12-20", "hh_mm": "05-03"}
    ai_1220 = {"headline": "今日A"}
    cd.update_index(mini_idx, data_1220, ai_1220, 180, "html/2026-12-20/05-03.html")
    content = open(mini_idx, encoding="utf-8").read()
    n20 = content.count('item-date">2026.12.20<')
    check("index 同日插入唯一", n20 == 1, f"n20={n20}")
    # 同日重跑、换新文件 → 替换旧条目，不新增
    cd.update_index(mini_idx, data_1220, ai_1220, 180, "html/2026-12-20/09-00.html")
    content = open(mini_idx, encoding="utf-8").read()
    n20 = content.count('item-date">2026.12.20<')
    check("index 同日重跑替换不重复", n20 == 1, f"n20={n20}")
    check("index 同日归档指向新文件", 'html/2026-12-20/09-00.html' in content)


def test_reader_layer():
    """读者页术语净化 + 原链优先 resolved_link + find_prev_daily 路径行为。"""
    # (a) _reader_text：系统术语转读者表述
    check("净化: 仅标题线索+无正文",
          cd._reader_text("某店开业，仅标题线索，无正文。") == "某店开业，仅标题信息，细节待核实。",
          cd._reader_text("某店开业，仅标题线索，无正文。"))
    check("净化: 裸「无正文」兜底",
          "无正文" not in cd._reader_text("细节：无正文") and "细节待核实" in cd._reader_text("细节：无正文"))
    check("净化: 正常文本不动",
          cd._reader_text("调查认定焊渣引燃") == "调查认定焊渣引燃")
    # (b) _href_of：resolved_link 优先，无则退 link
    check("原链优先 resolved_link",
          cd._href_of({"resolved_link": "https://thepaper.cn/x", "link": "https://baidu.com/s?wd=x"})
          == "https://thepaper.cn/x")
    check("无 resolved_link 退 link",
          cd._href_of({"link": "https://baidu.com/s?wd=x"}) == "https://baidu.com/s?wd=x")
    check("两者皆无返回空", cd._href_of({}) == "")
    # (c) find_prev_daily：output_dir 里有历史才返回（生产=仓库根；隔离跑目录为空属正常）
    import tempfile, pathlib
    tmp = tempfile.mkdtemp()
    prev = pathlib.Path(tmp) / "html" / "2026-12-20"
    prev.mkdir(parents=True)
    (prev / "05-03.html").write_text("<div>第 180 期</div>", encoding="utf-8")
    check("find_prev_daily 找到上一期",
          cd.find_prev_daily("2026-12-21", tmp) == "../2026-12-20/05-03.html",
          cd.find_prev_daily("2026-12-21", tmp))
    check("find_prev_daily 无历史返回空",
          cd.find_prev_daily("2026-12-21", tempfile.mkdtemp()) == "")


def test_evidence_trust_and_order():
    """P0 来源可信度 + 留痕 + 研判术语净化 + 采集脚本边界回归。"""
    # (a) 域名与三段白名单
    check("主域: com.cn 二级后缀取三段",
          cd._domain_of("https://www.people.com.cn/n1/1.html") == "people.com.cn",
          cd._domain_of("https://www.people.com.cn/n1/1.html"))
    check("白名单: people.com.cn 命中官方",
          cd._domain_in("https://www.people.com.cn/n1/1.html", cd._OFFICIAL_DOMAINS))
    check("白名单: news.qq.com 命中媒体",
          cd._domain_in("https://news.qq.com/rain/a/1", cd._MEDIA_DOMAINS))
    check("白名单: samr.gov.cn 命中官方",
          cd._domain_in("https://www.samr.gov.cn/zw/1.html", cd._OFFICIAL_DOMAINS))
    check("白名单: 防子串误伤 evilpeople.com.cn",
          not cd._domain_in("https://evilpeople.com.cn/a", cd._OFFICIAL_DOMAINS))
    check("未知域名不再默认 media",
          cd._source_type("", "https://unknown-news.example.org/a") == "unverified",
          cd._source_type("", "https://unknown-news.example.org/a"))

    # (b) 抓到正文 ≠ 来源可信
    orig = cd._fetch_article_brief
    body = "这是一段测试正文，讲的是某企业宣布调整门店价格策略并且连续七天开展客流统计。" * 4
    cd._fetch_article_brief = lambda url, max_len=None: body
    try:
        d_unk = {"date": "2026-12-23", "groups": [{"name": "t", "count": 1, "items": [{
            "title": "某品牌调整价格", "link": "https://unknown-news.example.org/a/1",
            "source": "某未知站点", "source_type": "unverified",
            "discovery_source": "某未知站点", "discovery_url": "https://unknown-news.example.org/a/1",
            "evidence_status": cd.EVIDENCE_TITLE_ONLY, "risk_flags": [],
            "summary": "", "brief": "", "full_text": ""}]}]}
        cd.enrich_briefs(d_unk, enable_fetch=True)
        it_u = d_unk["groups"][0]["items"][0]
        check("未知域名正文= candidate_only(不升 verified)",
              it_u["evidence_status"] == cd.EVIDENCE_CANDIDATE, it_u["evidence_status"])
        check("未知域名 body_fetched=True / source_verified=False",
              it_u.get("body_fetched") is True and it_u.get("source_verified") is False)
        check("未知域名证据数组含 role=evidence 且 selected",
              any(s.get("role") == "evidence" and s.get("selected")
                  for s in it_u.get("evidence_sources", [])))

        d_off = {"date": "2026-12-23", "groups": [{"name": "t", "count": 1, "items": [{
            "title": "某监管发布通告", "link": "https://www.people.com.cn/n1/1.html",
            "source": "人民网", "source_type": "official",
            "discovery_source": "人民网", "discovery_url": "https://www.people.com.cn/n1/1.html",
            "evidence_status": cd.EVIDENCE_TITLE_ONLY, "risk_flags": [],
            "summary": "", "brief": "", "full_text": ""}]}]}
        cd.enrich_briefs(d_off, enable_fetch=True)
        it_o = d_off["groups"][0]["items"][0]
        check("三段官方域名正文= verified",
              it_o["evidence_status"] == cd.EVIDENCE_VERIFIED, it_o["evidence_status"])
        check("三段官方域名 source_verified=True", it_o.get("source_verified") is True)
        check("直接抓取媒体文章新增 role=evidence",
              any(s.get("role") == "evidence" and s.get("selected")
                  for s in it_o.get("evidence_sources", [])))
    finally:
        cd._fetch_article_brief = orig

    # (c) insights 渲染过 _reader_text
    import tempfile
    d_r = {"date": "2026-12-23", "hh_mm": "10-00", "degraded": False, "total": 1,
           "groups": [{"name": "t", "count": 1, "items": [{
               "title": "某店开业调查", "link": "https://thepaper.cn/1",
               "source": "澎湃", "evidence_status": cd.EVIDENCE_VERIFIED,
               "risk_flags": [], "full_text": "某店开业调查。"}]}],
           "rss_items": []}
    ai_r = {"headline": "某店开业", "signals": [], "actions": [], "stories": [],
            "insights": [{"title": "核心热点态势", "content": "某店开业，只有标题线索，细节待核实。",
                          "trend_type": "单点推演", "next_watch": ["开业客流"]}]}
    out = cd.render_daily(d_r, ai_r, 183, tempfile.mkdtemp(), {})
    check("研判渲染不再输出内部术语",
          "只有标题线索" not in out and "仅标题信息，细节待核实" in out)

    # (d) 采集脚本边界
    sp = open(os.path.join(os.path.dirname(cd.__file__), "vertical_spider.py"),
              encoding="utf-8").read()
    check("vertical_spider 缺依赖非零退出", "sys.exit(1)" in sp)
    check("vertical_spider CDATA 防 ]]> 断裂", "]]]]><![CDATA[>" in sp)


def test_d10_number_provenance():
    """D10：数字出处按字段绑定语料逐条回查，杜绝跨条误匹配与事实字段白名单放行。"""
    d = {"date": "2026-12-23", "hh_mm": "10-00",
         "groups": [{"name": "g", "count": 2, "items": [
             {"title": "甲店开业，投资120万元", "summary": "占地800平方米",
              "source_type": "media", "brief": "", "key_facts": {}, "alts": []},
             {"title": "乙店关停，涉及350名员工", "summary": "补偿款2000万元",
              "source_type": "media", "brief": "", "key_facts": {}, "alts": []},
         ]}],
         "rss_items": []}
    base = {"headline": "", "signals": [], "actions": [], "insights": [],
            "stories": [{"fact": "甲店投资120万元", "read": "占地800平方米", "act": "核对3条台账"},
                        {"fact": "乙店涉及350名员工", "read": "补偿款2000万元",
                         "act": "核对资质"}]}
    # 基线：本条数字 + 判断字段结构性个位数，全部有出处
    check("D10 本条数字与结构个位数通过", cd.check_number_provenance(d, base) == [])

    # (a) 跨条误用：stories[0].fact 引用第 2 条的数字 → 必须报「本条」
    a = copy.deepcopy(base)
    a["stories"][0]["fact"] = "甲店涉及350名员工"
    iss = cd.check_number_provenance(d, a)
    check("D10 fact 跨条数字被抓", any(i["field"] == "stories[0].fact" and
                                      i["token"] == "350" and i["scope"] == "本条" for i in iss))

    # (b) 事实字段零白名单：fact 里「3条」即使输入没有也必须报
    b = copy.deepcopy(base)
    b["stories"][0]["fact"] = "甲店推出3条新规"
    iss = cd.check_number_provenance(d, b)
    check("D10 fact 不放行结构性个位", any(i["field"] == "stories[0].fact" and
                                          i["token"] == "3条" for i in iss))

    # (c) 判断字段仅豁免结构性个位数，真实金额/比例仍须有出处
    c = copy.deepcopy(base)
    c["stories"][0]["read"] = "预计影响88万元"
    iss = cd.check_number_provenance(d, c)
    check("D10 read 无出处金额被抓", any(i["field"] == "stories[0].read" and
                                        i["token"] == "88万元" for i in iss))

    # (d) 跨条综合字段（signals.desc / insights.content）仍用全局语料
    e = copy.deepcopy(base)
    e["signals"] = [{"desc": "乙店350名员工受影响"}]
    e["insights"] = [{"content": "甲店120万元与乙店2000万元形成对比"}]
    check("D10 全局字段合法引用跨条数字", cd.check_number_provenance(d, e) == [])

    # (e) phenomenon 属事实字段，零白名单
    f = copy.deepcopy(base)
    f["actions"] = [{"phenomenon": "门店推出3条措施", "judgment": "需核对3条台账",
                     "action": "核对营业执照"}]
    iss = cd.check_number_provenance(d, f)
    check("D10 phenomenon 不放行结构性个位", any(i["field"] == "actions[0].phenomenon" and
                                                i["token"] == "3条" for i in iss))
    check("D10 action 判断字段放行结构性个位",
          not any(i["field"] == "actions[0].action" for i in iss))

    # (e2) act/action 豁免作者设定的动作阈值/时间窗，但不豁免无出处金额
    e2 = copy.deepcopy(base)
    e2["stories"][0]["act"] = "租售比超过20%或流水不足3倍月租的门店核对近30天流水，延长10到15分钟出餐"
    e2["actions"] = [{"phenomenon": "甲店投资120万元", "judgment": "需关注3条变化",
                      "action": "近12个月逐项比对，损失超88万元的报警"}]
    iss = cd.check_number_provenance(d, e2)
    check("D10 act/action 放行动作阈值与时间窗", not any(
        i["token"] in ("20%", "3倍", "30天", "10", "12个") for i in iss))
    check("D10 act/action 无出处金额仍被抓", any(
        i["field"] == "actions[0].action" and i["token"] == "88万元" for i in iss))

    # (f) 编号逐条回查
    d2 = copy.deepcopy(d)
    d2["groups"][0]["items"][1]["title"] = "乙店召回 S2026M0156V 型号"
    g = copy.deepcopy(base)
    g["stories"][0]["fact"] = "甲店涉及 S2026M0156V"
    iss = cd.check_number_provenance(d2, g)
    check("D10 fact 跨条编号被抓", any(i.get("kind") == "编号无出处" and
                                     i["token"] == "S2026M0156V" for i in iss))

    # (g) 背景年份状语：判断/动作字段豁免硬故障（转人工复核），事实字段零豁免
    h = copy.deepcopy(base)
    h["stories"][0]["read"] = "背景上，麦当劳中国股权自2017年以来历经多轮调整，预计影响88万元"
    iss = cd.check_number_provenance(d, h)
    check("D10 read 背景年份状语豁免硬故障", not any(
        i["token"] in ("2017年", "2017") for i in iss))
    check("D10 read 无出处金额仍被抓", any(
        i["field"] == "stories[0].read" and i["token"] == "88万元" for i in iss))
    h2 = copy.deepcopy(base)
    h2["stories"][0]["fact"] = "股权自2017年以来调整"
    iss = cd.check_number_provenance(d, h2)
    check("D10 fact 背景年份零豁免", any(
        i["field"] == "stories[0].fact" and i["token"] == "2017年" for i in iss))

    # QA 联动：本条无背景年份但全局有时，不得误判硬故障，须进 background_year 人工复核
    d_bg = copy.deepcopy(d)
    d_bg["groups"][0]["items"][1]["summary"] = "补偿款2000万元，2017年曾有同名门店"
    a_bg = {"headline": "测试", "stories": [
        {"title": "甲店开业，投资120万元", "fact": "甲店投资120万元",
         "read": "股权自2017年以来调整", "act": "核对3条台账"},
        {"title": "乙店关停，涉及350名员工", "fact": "乙店涉及350名员工",
         "read": "补偿款2000万元", "act": "核对资质"}],
        "signals": [], "actions": [], "insights": []}
    iss_bg = cd.check_number_provenance(d_bg, a_bg)
    q_bg = cd.qa_report(d_bg, a_bg, iss_bg)
    check("D10 背景年份不进硬故障", iss_bg == [] and
          not any(x["code"] == "number_provenance" for x in q_bg["hard_failures"]))
    check("D10 背景年份进人工复核",
          "background_year" in [x["code"] for x in q_bg["manual_review"]]
          and q_bg["publish_gate"]["block"] is False)


def test_d11_candidate_relevance():
    """D11：候选证据主题相关性校验，剔除 Bing 跑题页面、不误伤换说法报道。"""
    bad1 = ("保定277平房120万就卖",
            "教育部关于印发《普通高等学校本科教育教学审核评估实施方案（2021—2025年）》的通知")
    bad2 = ("到底是谁设计这种停车位啊",
            "网易邮箱大师登陆公司邮箱显示服务器验证失败? - 知乎")
    good1 = ("追觅部分产品在京东近半价清仓",
             "注资纾困后，京东火速上线追觅全产品包销放价专区_腾讯新闻")
    good2 = ("外资集体出手上海“扫楼”？更多外资“正积极寻找机会”",
             "外资集体出手上海扫楼 更多外资正积极寻找机会")
    check("D11 剔除房屋话题→教育部错配", not cd._candidate_relevance(*bad1)["relevant"])
    check("D11 剔除停车位→网易邮箱错配", not cd._candidate_relevance(*bad2)["relevant"])
    check("D11 保留追觅/京东换说法报道", cd._candidate_relevance(*good1)["relevant"])
    check("D11 保留同题报道", cd._candidate_relevance(*good2)["relevant"])

    # 用桩 HTML 验证 _search_candidates 实际过滤与统计
    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, _n=None):
            return (b'<li class="b_algo"><h2><a href="https://www.moe.gov.cn/1">'
                    + bad1[1].encode("utf-8")
                    + b'</a></h2></li>'
                    + b'<li class="b_algo"><h2><a href="https://news.qq.com/2">'
                    + "保定277平房120万就卖，引发本地热议".encode("utf-8")
                    + b'</a></h2></li>')
    orig = cd.urllib.request.urlopen
    cd.urllib.request.urlopen = lambda *a, **kw: _Resp()
    try:
        st = {}
        cands = cd._search_candidates(bad1[0], stat=st)
        check("D11 搜索候选只留相关项", len(cands) == 1 and "保定" in cands[0]["source_name"])
        check("D11 统计剔除跑题数", st.get("mismatch") == 1)
        check("D11 候选留痕相关性理由", cands[0].get("relevance_reason") == "字面重合")
    finally:
        cd.urllib.request.urlopen = orig


def test_d12_insight_blocks():
    """D12：五块研判固定栏目，护栏清空或 AI 漏块时补显式占位、不编造事实。"""
    import re
    import tempfile
    d = {"date": "2026-12-23", "hh_mm": "10-00", "degraded": False, "total": 1,
         "groups": [{"name": "g", "count": 1, "items": [{
             "title": "甲店开业调查", "link": "https://thepaper.cn/1", "source": "澎湃",
             "evidence_status": cd.EVIDENCE_VERIFIED, "risk_flags": [],
             "full_text": "甲店开业调查，客流较上周增长。"}]}],
         "rss_items": []}
    full = [{"title": t, "content": "甲店开业调查，客流增长，影响周边门店，接下来看续租率。",
             "trend_type": "单点推演", "next_watch": ["续租率"]}
            for t in cd._INSIGHT_TITLES]
    ai = {"headline": "甲店开业", "signals": [], "actions": [], "stories": [],
          "insights": full}
    out = cd.render_daily(d, ai, 183, tempfile.mkdtemp(), {})
    check("D12 五块齐全时渲染 5 块", len(re.findall(r'<div class="insight-block', out)) == 5)
    check("D12 五块齐全无占位", "本期该维度缺乏足够的正文材料支撑" not in out)
    check("D12 无占位记录", d.get("insight_placeholder_titles") == [])

    # AI 漏块且无上游 ai_blocks → 补 3 块显式占位
    ai2 = dict(ai, insights=full[:2])
    d2 = copy.deepcopy(d)
    out2 = cd.render_daily(d2, ai2, 183, tempfile.mkdtemp(), {})
    check("D12 漏块仍渲染 5 块", len(re.findall(r'<div class="insight-block', out2)) == 5)
    check("D12 补显式占位文案", out2.count("本期该维度缺乏足够的正文材料支撑") == 3)
    check("D12 占位标题留痕", d2.get("insight_placeholder_titles") == list(cd._INSIGHT_TITLES[2:]))
    titles = re.findall(r'<div class="insight-block[^>]*>\s*<h3>([^<]+)', out2)
    check("D12 栏目顺序固定", titles == list(cd._INSIGHT_TITLES))

    q = cd.qa_report(d, ai2, [])
    c = next((x for x in q["checks"] if x["name"] == "研判五块完整性"), {})
    check("D12 QA 记录缺块与补占位",
          c.get("ok") is False and "渲染补占位" in c.get("detail", ""))


def test_d1_gate_classification():
    """D1 分级发布闸门：硬故障 / 材料不足 / 人工复核分类与 publish_gate 独立性。"""
    def _mk(item=None, ai=None, issues=None, degraded=False):
        it = {"title": "甲店开业，投资120万元", "link": "https://thepaper.cn/1",
              "source": "澎湃新闻", "source_type": "media", "risk_flags": [],
              "evidence_status": cd.EVIDENCE_VERIFIED}
        for f in ("event_at", "published_at", "announced_at",
                  "discovery_time", "trend_time"):
            it[f] = {"value": "2026-12-23", "verification_status": "verified"}
        if item:
            it.update(item)
        d = {"date": "2026-12-23", "hh_mm": "16-07", "rss_items": [],
             "groups": [{"name": "市场", "count": 1, "items": [it]}],
             "degraded": degraded}
        a = {"headline": "测试头条",
             "stories": [{"title": it["title"], "fact": "事实", "read": "影响",
                          "act": "动作"}],
             "signals": [], "actions": [],
             "insights": [{"title": t, "content": "研判内容"}
                          for t in cd._INSIGHT_TITLES]}
        if ai:
            a.update(ai)
        return d, a, (issues or [])

    def _codes(bucket):
        return {x["code"] for x in bucket}

    # (a) 合规基线：三类均为空，不阻断
    d, a, iss = _mk()
    q = cd.qa_report(d, a, iss)
    check("D1 基线无硬故障", q["hard_failures"] == [] and q["publish_gate"]["block"] is False)
    check("D1 基线无材料不足/人工复核", q["soft_warnings"] == [] and q["manual_review"] == [])
    check("D1 基线 summary=通过", q["summary"] == "通过")
    check("D1 publish_gate 以 hard_failures 为依据", q["publish_gate"]["basis"] == "hard_failures")

    # (b) 五类硬故障：数字无出处 / 空字段 / 条数不一致 / 乱码 / 降级版 + 结构损坏 + ACT 万能句
    hard_cases = [
        ("number_provenance", _mk(issues=[{"field": "stories[0].fact", "token": "999万",
                                           "context": "测试"}])),
        ("empty_fields", _mk(ai={"stories": [{"title": "甲店", "fact": "事实",
                                              "read": "影响", "act": ""}]})),
        ("count_mismatch", _mk(ai={"stories": []})),
        ("garbled_text", _mk(ai={"headline": "测试\ufffd头条"})),
        ("degraded_output", _mk(degraded=True)),
        ("act_blacklist", _mk(ai={"stories": [{"title": "甲店", "fact": "事实",
                                               "read": "影响", "act": "保持关注"}]})),
    ]
    for code, args in hard_cases:
        qh = cd.qa_report(*args)
        check("D1 硬故障 " + code + " 阻断",
              code in _codes(qh["hard_failures"]) and qh["publish_gate"]["block"] is True
              and qh["passed"] is False and qh["summary"] == "待人工确认")

    # 结构损坏应安全早退（不抛异常）
    d_bad = dict(d)
    d_bad["groups"] = "not-a-list"
    qb = cd.qa_report(d_bad, a, [])
    check("D1 结构损坏早退并阻断", "structure_damage" in _codes(qb["hard_failures"])
          and qb["publish_gate"]["block"] is True)

    # (c) 材料不足三类：高风险缺正文 / 时间字段缺失 / 候选来源未验证
    hr = {"risk_flags": ["消防安全"], "evidence_status": cd.EVIDENCE_NO_CANDIDATE}
    q_hr = cd.qa_report(*_mk(item=hr))
    check("D1 高风险缺正文→材料不足不阻断",
          "high_risk_no_body" in _codes(q_hr["soft_warnings"])
          and q_hr["hard_failures"] == [] and q_hr["publish_gate"]["block"] is False
          and q_hr["passed"] is True
          and any(c["name"] == "高风险证据闸门" and not c["ok"] for c in q_hr["checks"]))
    q_tm = cd.qa_report(*_mk(item={"event_at": {"value": "", "verification_status": "unknown"}}))
    check("D1 时间字段缺失→材料不足不阻断",
          "time_missing" in _codes(q_tm["soft_warnings"])
          and q_tm["publish_gate"]["block"] is False)
    q_uv = cd.qa_report(*_mk(item={"evidence_sources": [
        {"role": "evidence", "verification_status": "unverified_domain",
         "url": "https://example.com/1"}]}))
    check("D1 候选来源未验证→材料不足不阻断",
          "candidate_unverified" in _codes(q_uv["soft_warnings"])
          and q_uv["publish_gate"]["block"] is False)

    # (d) 人工复核：背景年份 / 候选源正文
    q_by = cd.qa_report(*_mk(ai={"insights": [
        {"title": "趋势", "content": "麦当劳股权自2017年以来多次调整"}]}))
    check("D1 背景年份→人工复核不阻断",
          "background_year" in _codes(q_by["manual_review"])
          and q_by["publish_gate"]["block"] is False)
    hc = {"risk_flags": ["食品安全"], "evidence_status": cd.EVIDENCE_CANDIDATE,
          "resolved_link": "https://thepaper.cn/2", "full_text": "正文材料" * 100}
    q_hc = cd.qa_report(*_mk(item=hc))
    check("D1 候选源正文→人工复核不阻断",
          "high_risk_candidate" in _codes(q_hc["manual_review"])
          and q_hc["publish_gate"]["block"] is False)

    # (e) 两条核心原则：数字 QA 通过≠可发布；passed=False 可能仅材料不足
    q_e1 = cd.qa_report(*_mk(ai={"stories": [{"title": "甲店", "fact": "事实",
                                              "read": "影响", "act": ""}]}))
    check("D1 数字QA通过但有空字段仍阻断", q_e1["publish_gate"]["block"] is True)
    check("D1 单项checks[].ok=False 不等于阻断",
          any(not c["ok"] for c in q_hr["checks"]) and q_hr["publish_gate"]["block"] is False)

    # (f) 渲染后 HTML 层检查
    good_html = ('<!DOCTYPE html><html><head><title>x</title></head><body>'
                 '<header class="masthead">实体头条</header></body></html>')
    check("D1 正常 HTML 无硬故障", cd.check_html_structure(good_html) == [])
    check("D1 HTML 缺关键结构→硬故障",
          "structure_damage" in _codes(cd.check_html_structure("<html><body>x</body></html>")))
    check("D1 HTML 缺报头→硬故障",
          "structure_damage" in _codes(cd.check_html_structure(
              "<!DOCTYPE html><html><head></head><body>空</body></html>")))
    check("D1 HTML 乱码→硬故障",
          "garbled_text" in _codes(cd.check_html_structure(good_html.replace("实体头条", "实体\ufffd头条"))))


def test_a_news_hot_split():
    """A 方案（2026-12-25 调整）：要闻只放新闻；信号速览只放 AI 信号卡；热点另成「热议话题」板块；不再渲染行动建议。"""
    import tempfile
    # 归类：白名单来源=新闻，热榜/未验证=热点
    check("A 归类 media→news", cd._editorial_kind({"source_type": "media"}) == "news")
    check("A 归类 official→news", cd._editorial_kind({"source_type": "official"}) == "news")
    check("A 归类 topic→hot", cd._editorial_kind({"source_type": "topic"}) == "hot")
    check("A 归类 unverified→hot", cd._editorial_kind({"source_type": "unverified"}) == "hot")

    tmp = tempfile.mkdtemp()
    base = {"date": "2026-12-20", "hh_mm": "10-00", "rss_items": [],
            "ai_blocks": [], "degraded": False, "total": 2, "filtered": 2}
    news = {"title": "周大福回应内地门店数量减少", "link": "https://thepaper.cn/n1",
            "source": "澎湃新闻", "source_type": "media", "risk_flags": [],
            "evidence_status": cd.EVIDENCE_TITLE_ONLY}
    hot = {"title": "雪天点外卖 答案不在消费者的愧疚里", "link": "https://www.baidu.com/s?wd=x",
           "source": "百度热搜", "source_type": "topic", "risk_flags": [],
           "evidence_status": cd.EVIDENCE_NO_CANDIDATE}
    d = dict(base)
    d["groups"] = [{"name": "市场", "count": 2, "items": [news, hot]}]
    ai = {"headline": "测试头条",
          "signals": [{"tag": "信号", "title": "测试信号标题", "desc": "测试信号说明"}],
          "actions": [{"num": "01", "title": "不该出现的旧行动卡",
                       "phenomenon": "现象", "judgment": "判断", "action": "动作"}],
          "insights": [],
          "stories": [{"fact": "周大福回应门店减少", "read": "判断", "act": "动作"}],
          "hot": [{"title": "雪天点外卖 答案不在消费者的愧疚里",
                   "why_hot": "雪天骑手与消费者的情绪对立点燃讨论",
                   "focus": "消费者该不该愧疚、平台是否免责",
                   "evolution": "盯平台恶劣天气免责是否扩展到商家"}]}
    h = cd.render_daily(d, ai, 180, tmp)
    check("A 新闻板块标题按新闻条数", "今日 1 条要闻" in h)
    check("A 信号速览板块出现", '<h2>信号速览</h2>' in h and 'class="signals reveal"' in h)
    check("A AI 信号卡在信号速览内", "测试信号标题" in h and "测试信号说明" in h)
    check("A 信号速览不含热点卡", "signal-hot" not in h and 'id="h01"' in h)
    check("A 热点独立「热议话题」板块", '<h2>热议话题</h2>' in h and 'class="hot reveal" id="h01"' in h)
    check("A 板块顺序 信号速览→要闻→热议话题",
          h.find("<h2>信号速览</h2>") < h.find("今日 1 条要闻") < h.find("<h2>热议话题</h2>"))
    check("A 不再有旧「热点观察」栏", "热点观察" not in h)
    check("A 热点写为什么火/关注点/演化追踪",
          "为什么火" in h and "关注点" in h and "演化追踪" in h)
    check("A 热点正文取自 AI hot 字段", "雪天骑手与消费者的情绪对立点燃讨论" in h)
    # 热点不进要闻栏：要闻区域（「今日 1 条要闻」到下一个 sec-head）内不出现热点标题
    _ns = h.find("今日 1 条要闻")
    _ne = h.find('class="sec-head', _ns + 10)
    _news_zone = h[_ns:_ne if _ne > _ns else len(h)]
    check("A 热点不进要闻栏", "雪天点外卖" not in _news_zone and "周大福" in _news_zone)
    # 热点不套 FACT/READ/ACT：热点卡片内不应出现 field sec / 核心事件
    _hs = h.find('class="hot reveal" id="h01"')
    _he = h.find('</article>', _hs)
    _hot_zone = h[_hs:_he if _he > _hs else len(h)]
    check("A 热点不套 FACT/READ/ACT",
          'class="field sec"' not in _hot_zone and "核心事件" not in _hot_zone)
    check("A 热点卡带标题链接与来源原链",
          'class="h-title" href=' in _hot_zone and 'class="h-src"' in _hot_zone)
    # 行动建议板块已删除：即使旧 JSON 里还有 actions 也不渲染
    check("A 不再渲染今日行动建议",
          "今日行动建议" not in h and "action-card" not in h and "不该出现的旧行动卡" not in h)
    # 旧 JSON 无 hot 字段时降级为说明，不报错
    ai2 = {"headline": "测试头条", "signals": [], "actions": [], "insights": [],
           "stories": [{"fact": "f", "read": "r", "act": "a"}]}
    h2 = cd.render_daily(d, ai2, 180, tmp)
    check("A 无 hot 字段时热点降级为说明", "仅为热榜议题" in h2)
    # 全部热点时新闻板块不出现，但热议话题板块仍有热点
    d3 = dict(base)
    d3["groups"] = [{"name": "市场", "count": 1, "items": [hot]}]
    h3 = cd.render_daily(d3, ai, 180, tmp)
    check("A 全是热点时无要闻板块但热议话题有热点",
          "条要闻" not in h3 and "<h2>热议话题</h2>" in h3 and 'id="h01"' in h3)
    # 契约统一：提示词 / QA / D10 / 渲染均以「stories 只含新闻、按新闻顺序」为准
    check("A 契约 stories 只写新闻",
          len(cd.news_items_of(d)) == 1 and len(ai["stories"]) == 1)
    check("A 契约 QA 条数一致无硬故障", cd.qa_report(d, ai, [])["hard_failures"] == [])

    import re as _re2
    n1 = {"title": "甲店开业投资120万元", "source_type": "media", "source": "澎湃新闻",
          "link": "https://thepaper.cn/a", "risk_flags": [],
          "evidence_status": cd.EVIDENCE_TITLE_ONLY}
    n2 = {"title": "乙店关停涉及350名员工", "source_type": "official", "source": "商务部",
          "link": "https://gov.cn/b", "risk_flags": [],
          "evidence_status": cd.EVIDENCE_TITLE_ONLY}
    n3 = {"title": "丙店扩店新增80个岗位", "source_type": "media", "source": "IT之家",
          "link": "https://ithome.com/c", "risk_flags": [],
          "evidence_status": cd.EVIDENCE_TITLE_ONLY}
    h1 = dict(hot, title="热搜话题一")
    h2 = dict(hot, title="热搜话题二", link="https://www.baidu.com/s?wd=x2")
    d4 = dict(base)
    d4["groups"] = [{"name": "混合", "count": 5, "items": [h1, n1, h2, n2, n3]}]
    ai4 = {"headline": "测试", "signals": [], "insights": [],
           "stories": [{"fact": "甲店投资120万元", "read": "判断一", "act": "动作一"},
                       {"fact": "乙店涉及350名员工", "read": "判断二", "act": "动作二"},
                       {"fact": "丙店新增80个岗位", "read": "判断三", "act": "动作三"}],
           "hot": [{"title": "热搜话题一", "why_hot": "w1", "focus": "f1", "evolution": "e1"},
                   {"title": "热搜话题二", "why_hot": "w2", "focus": "f2", "evolution": "e2"}]}
    check("A 契约 news_items_of 按新闻顺序",
          [x["title"] for x in cd.news_items_of(d4)] == [n1["title"], n2["title"], n3["title"]])
    check("A 契约 QA 条数一致（多新闻+热点穿插）",
          "count_mismatch" not in [x["code"] for x in cd.qa_report(d4, ai4, [])["hard_failures"]])
    check("A 契约 D10 只按新闻绑定语料", cd.check_number_provenance(d4, ai4) == [])
    bad = copy.deepcopy(ai4)
    bad["stories"][0]["fact"] = "甲店涉及350名员工"
    check("A 契约 D10 跨新闻仍抓本条",
          any(i["field"] == "stories[0].fact" and i["token"] == "350"
              for i in cd.check_number_provenance(d4, bad)))
    h4 = cd.render_daily(d4, ai4, 180, tmp)
    facts = [_re2.sub(r"<.*?>", "", x) for x in
             _re2.findall(r'<div class="field sec">.*?<p class="f-body">(.*?)</p>', h4, _re2.S)]
    check("A 契约 要闻按新闻顺序取段不串行",
          facts == ["甲店投资120万元", "乙店涉及350名员工", "丙店新增80个岗位"], str(facts))
    check("A 契约 热点卡两条齐全",
          'id="h01"' in h4 and 'id="h02"' in h4 and "w1" in h4 and "w2" in h4)


def test_round1_structure_rules():
    """第一轮修复：按新闻类型自动触发的通用结构规则与全局模板约束（仅验证，不新增工程风控）。"""
    import tempfile
    # 1) 通用类型识别：按内容语义，不绑定具体新闻/城市/品牌
    p_macro = cd._content_type({"title": "国家部委印发促消费指导意见，部署行业监管", "source_type": "official"})
    p_local = cd._content_type({"title": "城东新区商圈开展门店专项调查，商场调整招商标准", "source_type": "media"})
    p_weak = cd._content_type({"title": "某话题登上热搜引发讨论", "source_type": "topic"})
    p_general = cd._content_type({"title": "某品类门店更新冬季陈列方案", "source_type": "media"})
    check("R1 宏观政策自动识别", p_macro == "macro", p_macro)
    check("R1 区域案例自动识别", p_local == "local", p_local)
    check("R1 弱信号自动识别", p_weak == "weak", p_weak)
    check("R1 常规新闻不误触发", p_general == "general", p_general)

    # 2) 提示词按类型逐条触发，换日期/标题同样成立
    def _mk_data(date, titles):
        return {"date": date, "hh_mm": "10-00", "rss_items": [], "ai_blocks": [],
                "degraded": False, "total": len(titles), "filtered": len(titles),
                "groups": [{"name": "g", "count": len(titles), "items": [
                    {"title": t, "link": "https://thepaper.cn/x", "source": "测试来源",
                     "source_type": st, "risk_flags": [],
                     "evidence_status": cd.EVIDENCE_VERIFIED}
                    for t, st in titles]}]}

    d1 = _mk_data("2026-09-01", [("国家部委印发行业监管办法", "official"),
                                  ("城东新区商场调整招商门槛", "media")])
    pr1 = cd.build_ai_prompt(d1)
    check("R1 宏观触发本地10分钟核对清单",
          pr1.count("写作类型：宏观政策类") == 1 and "本地10分钟核对清单" in cd.AI_SYSTEM_PROMPT)
    check("R1 区域触发本地迁移提示",
          pr1.count("写作类型：区域案例类") == 1 and "其他城市老板可替换为：本地XX渠道" in cd.AI_SYSTEM_PROMPT)
    d2 = _mk_data("2027-03-15", [("全国部署民营经济金融支持措施", "official"),
                                  ("某市开展地方品牌门店调查", "media")])
    pr2 = cd.build_ai_prompt(d2)
    check("R1 跨期跨标题同样触发类型规则",
          pr2.count("写作类型：宏观政策类") == 1 and pr2.count("写作类型：区域案例类") == 1)
    check("R1 研判三要素与弱信号边界入提示词",
          all(k in cd.AI_SYSTEM_PROMPT for k in ("倾向判断", "成立条件", "证伪指标",
                                                  "不得进 headline 与 signals",
                                                  "以官方公示/本地细则为准")))
    check("R1 首屏与三段式写入系统提示词",
          "今日最该做 1 件事" in cd.AI_SYSTEM_PROMPT
          and "不改变 FACT/READ/ACT 三段式" in cd.build_ai_prompt(d2))

    # 3) 页面模板全局约束
    ai = {"headline": "测试头条",
          "signals": [{"tag": "信号", "title": "信号一", "desc": "说明一"}],
          "stories": [{"fact": "核心事实", "read": "背景判断", "act": "今日先核对本店证照与进货台账"}],
          "insights": [{"title": t, "content": "国家部委印发行业监管办法，部署行业监管\n影响城东新区商场招商门槛\n证伪指标：核查通知",
                        "trend_type": "单点推演", "next_watch": ["核查通知"]}
                       for t in cd._INSIGHT_TITLES]}
    d1["rss_items"] = [{"title": "深度文章一", "source": "测试源", "link": "https://thepaper.cn/r"}]
    h = cd.render_daily(d1, ai, 190, tempfile.mkdtemp(), {})
    check("R1 首屏30秒速览标注", "30 秒速览" in h and "<h2>信号速览</h2>" in h)
    check("R1 首屏今日最该做1件事", "今日最该做 1 件事" in h and "今日先核对本店证照与进货台账" in h)
    check("R1 深度阅读默认折叠", '<details class="fold reveal"><summary>共 1 篇' in h and "深度文章一" in h)
    check("R1 研判细项默认折叠", h.count('<details class="fold"><summary>点击展开研判细项</summary>') == 5)
    check("R1 证伪指标标签", "<b>证伪指标</b>" in h)
    check("R1 幸存者偏差警示保留", "幸存者偏差警示" in h and "异动与弱信号" in h)
    check("R1 三段式与信源标注保留",
          "核心事件" in h and "背景判断" in h and "行动参考" in h and "测试来源" in h)


def test_round2_anti_fabrication():
    """第二轮：AI 防胡编与空结果机制（枚举锁定、空结果、弱信号隔离、最小后置校验）。"""
    import tempfile
    items = [
        {"title": "国家层面印发促消费指导意见，具体补贴标准由各地自行制定",
         "brief": "明确具体实施细则、适用范围与补贴标准由各地方结合实际另行制定，目前未见地方配套公示。",
         "source": "澎湃新闻", "source_type": "official", "risk_flags": [],
         "evidence_status": cd.EVIDENCE_VERIFIED},
        {"title": "有自媒体发文称某摊主靠夜市摆摊月入三十万引发热议",
         "brief": "网帖自述，无核验材料。", "source": "微博热搜", "source_type": "topic",
         "risk_flags": [], "evidence_status": cd.EVIDENCE_TITLE_ONLY},
        {"title": "某连锁餐饮品牌被立案调查，涉嫌使用过期原料，尚未作出处罚决定",
         "brief": "监管部门已立案调查，尚未形成最终处罚结论，未公布涉及门店数量。",
         "source": "澎湃新闻", "source_type": "media", "risk_flags": [],
         "evidence_status": cd.EVIDENCE_VERIFIED},
        {"title": "多地商超更新冬季食品安全进货查验流程",
         "brief": "部分商超核对供货方资质与批次凭证。", "source": "澎湃新闻",
         "source_type": "media", "risk_flags": [], "evidence_status": cd.EVIDENCE_VERIFIED},
    ]
    d = {"date": "2026-12-26", "hh_mm": "15-00", "degraded": False,
         "total": len(items), "filtered": len(items),
         "rss_items": [], "ai_blocks": [],
         "groups": [{"name": "g", "count": len(items), "items": items}]}
    pr = cd.build_ai_prompt(d)
    check("R2 五档证据等级与三档空结果入提示词",
          all(k in cd.AI_SYSTEM_PROMPT for k in cd.EVIDENCE_GRADES)
          and all(k in cd.AI_SYSTEM_PROMPT for k in ("insufficient_evidence", "pending",
                                                     "content", "reason_if_empty", "next_check"))
          and "stories 允许少于 8 条" in pr)
    check("R2 输入逐条带证据等级建议",
          pr.count("证据等级建议：NOISE_CASE") == 1
          and pr.count("证据等级建议：INVESTIGATING") == 1)

    # 1) 无本地细则政策：即使模型硬编了本地渠道，也转空结果且收敛渠道
    ai = {"headline": "促消费意见与自媒体爆富个案", "signals": [
              {"tag": "噪音", "title": "自媒体爆富", "desc": "某摊主月入三十万"}],
          "stories": [
              {"evidence_grade": "FACT_OFFICIAL", "status": "ok",
               "fact": "国家层面印发促消费指导意见", "read": "本地细则未公示",
               "act": "今天打开本地商务部门官网查补贴标准，未公示就先不动"},
              {"evidence_grade": "INVESTIGATING", "status": "ok",
               "fact": "某连锁品牌被立案调查，涉嫌使用过期原料",
               "read": "已被处罚并确认违法", "act": "立刻加盟该品牌进货"},
              {"evidence_grade": "FACT_MEDIA", "status": "ok",
               "fact": "商超核对批次凭证", "read": "凭证前置",
               "act": "本周核对进货台账与供货方资质，缺凭证就暂停采购"},
          ],
          "hot": [{"title": items[1]["title"], "why_hot": "单一自述",
                   "focus": "真假存疑", "evolution": "不建议跟进"}],
          "insights": [{"title": t, "content": "老许判断：偏谨慎；该判断成立的条件是细则落地；若未见公示则判断不成立，需回退。",
                        "trend_type": "单点推演", "next_watch": ["官方公示"]}
                       for t in cd._INSIGHT_TITLES]}
    cd.normalize_round2_json(d, ai)
    st = cd.round2_postcheck(d, ai)
    check("R2 枚举非法值收敛为五档内",
          all(s["evidence_grade"] in cd.EVIDENCE_GRADES for s in ai["stories"]))
    check("R2 无本地细则政策转空结果", ai["stories"][0]["content"] is None
          and ai["stories"][0]["status"] == "insufficient_evidence"
          and "证据不足" in ai["stories"][0]["reason_if_empty"]
          and any("以本地官方细则公示为准" in x for x in ai["stories"][0]["next_check"])
          and not any(any(ch in x for ch in cd._R2_CHANNEL_SPECIFIC)
                      for x in ai["stories"][0]["next_check"]))
    check("R2 未处罚品牌绝对化降级为涉嫌/风险提示+暂缓签约",
          ai["stories"][1]["content"] is None
          and "涉嫌" in ai["stories"][1]["reason_if_empty"]
          and "风险提示" in ai["stories"][1]["reason_if_empty"]
          and "暂缓签约" in ai["stories"][1]["reason_if_empty"]
          and "已处罚" not in ai["stories"][1]["reason_if_empty"])
    check("R2 弱信号不进头条与信号卡",
          "月入三十万" not in ai["headline"]
          and not any("月入三十万" in str(x) for x in ai["signals"]))
    check("R2 最小后置校验记录命中",
          len(st["no_local_detail"]) == 1 and len(st["absolute_brand"]) == 1
          and len(st["weak_in_headline"]) >= 1)
    # 2) 否定句不应误判为绝对化
    check("R2 否定句不误判绝对化",
          cd._has_absolute_claim("调查阶段不能当已定性，也尚未作出处罚") == [])
    # 3) 空结果 + 条数不足 + 噪音区 + 幸存者偏差 + 第一轮折叠/三段式
    h = cd.render_daily(d, ai, 190, tempfile.mkdtemp(), {})
    check("R2 条数不足显示已过滤弱信号",
          "有效要闻不足，已过滤" in h and "条弱信号" in h)
    check("R2 空结果写证据不足与下一步查什么",
          "证据不足" in h and "下一步查什么" in h)
    check("R2 噪音区不建议跟进与幸存者偏差警示",
          "噪音区" in h and "不建议跟进" in h and "幸存者偏差警示" in h)
    check("R2 第一轮折叠与三段式与信源保留",
          h.count('<details class="fold"><summary>点击展开研判细项</summary>') == 5
          and "核心事件" in h and "背景判断" in h and "行动参考" in h
          and "澎湃新闻" in h)
    qa = cd.qa_report(d, ai, cd.check_number_provenance(d, ai))
    check("R2 空结果不触发空字段硬故障",
          not any(x["code"] == "empty_fields" for x in qa["hard_failures"]))


if __name__ == "__main__":
    test_local()
    test_degraded_render()
    test_v4_qa()
    test_period_resolve()
    test_reader_layer()
    test_evidence_trust_and_order()
    test_d10_number_provenance()
    test_d11_candidate_relevance()
    test_d12_insight_blocks()
    test_d1_gate_classification()
    test_a_news_hot_split()
    test_round1_structure_rules()
    test_round2_anti_fabrication()
    if "--live" in sys.argv:
        test_live()
    print("\n===== 回归测试结果 =====")
    fails = []
    for name, ok, detail in results:
        print(("PASS" if ok else "FAIL") + " | " + name + ((" | " + detail) if detail else ""))
        if not ok:
            fails.append(name)
    print(f"\n合计 {len(results)} 项，通过 {len(results) - len(fails)}，失败 {len(fails)}")
    if fails:
        print("失败项: " + ", ".join(fails))
        sys.exit(1)
    print("ALL_PASS")
