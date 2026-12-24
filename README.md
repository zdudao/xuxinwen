# 老许聊实体 · 每日实体生意日报

> 面向实体商业的自动化资讯采集、筛选与发布系统（编辑部/报刊内参风格）。

- 线上站点：https://zdudao.github.io/xuxinwen/
- 作者：许杨（抖音 `@老许聊实体` / 微信 `xuyang2946`）

## 项目现状（2026-12）

本项目已从“手工复制日报”升级为 **GitHub Actions 全自动链路**：定时采集 → AI 筛选/研判 → 生成日报页面 → 自动提交并由 GitHub Pages 部署。

### 自动化流程

```
GitHub Actions (daily-news.yml，cron: 0 2 * * * UTC / 北京 10:00)
  ├─ vertical_spider.py          刷新 10 个垂直媒体本地 RSS（data/*.xml）
  ├─ TrendRadar (python -m trendradar)
  │    ├─ 热榜源抓取（NewsNow API）
  │    ├─ RSS 拉取（含 file:// 本地 RSS）
  │    ├─ AI 兴趣筛选（filter.method: ai）
  │    └─ 生成原始报告 output/html/YYYY-MM-DD/HH-MM.html
  ├─ convert_daily.py            转换为报纸风日报 + AI 三段式研判
  │    ├─ 头条标题 / 信号速览（AI 信号卡）/ 今日要闻（仅新闻）/ 热议话题 / 深度阅读
  │    ├─ 跨期去重（.xuxinwen-state/last_report.json，7天）
  │    └─ 同事件聚合（相似标题合并为“同一事件·N个来源”）
  └─ git commit & push main      → GitHub Pages 自动部署
```

> 注：GitHub 免费额度下定时任务常排队，实际出报时间可能晚于 10:00。

## 信息源与筛选

### 热榜源（16 个）
`toutiao`、`baidu`、`wallstreetcn-hot`、`thepaper`、`bilibili-hot-search`、`cls-hot`、`ifeng`、`tieba`、`weibo`、`douyin`、`zhihu`、`jin10`、`gelonghui`、`xueqiu`、`ithome`、`zaobao`

### RSS / 深度源（17 个）
- 直接 RSS：`36kr`、`tmtpost`、`sspai`、`huxiu-moment`、`woshipm`、`jiemian`、`yunyingpai`
- 网页转本地 RSS（`vertical_spider.py` 生成）：`winshang`（赢商网）、`linkshop`（联商网）、`canyin88`（餐饮老板内参）、`ccfa`（中国连锁经营协会）、`guandian`（观点网）、`meadin`（迈点网）、`dsb`（电商报）、`iheima`（i黑马）、`ebrun`（亿邦动力）、`adquan`（广告门）

### AI 兴趣筛选
- 配置：`tools/trendradar/config/ai_interests.txt`（17 个实体商业方向，按优先级排序）+ `config.yaml` 中 `filter.method: ai`
- 方向示例：选址/商业地产、店铺经营状态、招商加盟连锁、实体创业开店、县域下沉、用工社保、营销活动、平台规则/外卖佣金等（详见配置文件）

### 采集质量机制（已落地）
- **增量时间窗**：RSS 采集以上次实际采集批次时间为下界（带缓冲），避免跨天漏报/重复报。
- **真实发布时间过滤**：RSS 时效判断使用 `published_at`（发布时间），解析器显式标注 UTC；无法确认发布时间的条目按规则处理。
- **跨期去重**：按规范化链接/标题去重，状态保存在 `.xuxinwen-state/last_report.json`（7 天 TTL）。
- **同事件聚合**：同一天多来源报道同一事件时，合并展示为主条目 +「同一事件 · N 个来源」徽标（Jaccard 相似度聚类）。

## 目录结构（仓库内）

```
.
├── index.html                          # 首页（当期头条 + 往期归档）
├── atom.xml                            # 订阅源
├── html/YYYY-MM-DD/HH-MM.html          # 日报归档（正式产物）
├── .xuxinwen-state/last_report.json    # 跨期去重状态（自动维护）
├── tools/
│   ├── vertical_spider.py              # 垂直媒体网页转 RSS
│   ├── convert_daily.py                # 原始报告 -> 报纸风日报/AI研判/去重聚合
│   └── trendradar/                     # TrendRadar 引擎（含 config/、crawler/、ai/）
└── .github/workflows/daily-news.yml    # 定时自动出报工作流
```

## 本地手动补跑（排障/补漏时）

> 生产环境以 GitHub Actions 为准；本地仅用于排障或手动补跑。

```bash
cd tools/trendradar

# 1) 刷新垂直源本地 RSS
python ../vertical_spider.py --output-dir data

# 2) 采集 + AI 筛选（需要可用的 AI 环境变量）
#    AI_API_KEY / AI_MODEL 必填；如使用 OpenAI 兼容自建端点，可额外设置 AI_API_BASE
python -m trendradar

# 3) 转换为日报（从 trendradar/output/html/... 取最新原始报告）
cd ../..
python tools/convert_daily.py \
  --input tools/trendradar/output/html/YYYY-MM-DD/HH-MM.html \
  --output-dir . --index index.html
```

本地素材生成（抖音图文/公众号文案，产物在 `publish/`，不入库）：

```bash
# Windows
生成今日素材.bat
# 或
uv run python scripts/local_build.py YYYY-MM-DD
```

## 配置入口

- `tools/trendradar/config/config.yaml`：平台/RSS/AI/报告等主配置
- `tools/trendradar/config/ai_interests.txt`：AI 兴趣方向（优先级从上到下）
- `.github/workflows/daily-news.yml`：定时与自动提交流程

## 注意事项

- 不要提交密钥（`AI_API_KEY` 等）；本地排障后如在对话/终端暴露过密钥，建议轮换。
- `publish/`、`scripts/`、本地 `.bat` 等素材/工具文件默认不作为网站发布内容（按 `.gitignore` 管理）。
- 生产改动应提交到仓库内 `tools/trendradar` / `tools/convert_daily.py`，不要只改本地遗留目录。

## 联系方式

- 抖音：`@老许聊实体`
- 微信：`xuyang2946`

## 许可证

AGPL-3.0