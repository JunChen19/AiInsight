# AiInsight

每日自动更新的 AI 资讯站：抓取模型发布、模型新技术（重点强化学习方向，含功能 / 性能 / 精度）相关新闻，AI 生成中英双语概括并翻译全文。

- 线上地址：`https://junchen19.github.io/AiInsight/`
- 架构：GitHub Actions 每日定时运行 Python 采集管道 → 生成 JSON 数据与图片并提交回仓库 → GitHub Pages 自动发布
- 概括与翻译由 DeepSeek API 生成（API key 存于仓库 Secrets，不出现在代码中）

## 目录结构

```
pipeline/   采集与处理管道（Python）
site/       纯静态前端（零构建）
data/       生成的数据（index.json / articles/ / images/）
.github/    定时任务与 Pages 部署工作流
```

## 首次部署

见 [docs/SETUP.md](docs/SETUP.md)，只需三步：配置 API Secret → 开启 Pages → 手动触发一次工作流。

## 手动运行（本地调试）

```bash
cd pipeline
pip install -r requirements.txt
DEEPSEEK_API_KEY=你的key python main.py
```

## 采集与排查

- 北京时间每天 00:17、02:43、07:37 请求运行 Daily digest，目标是在 09:00 前发布。GitHub 可能延迟或跳过定时任务。
- 实际在 06:30 前启动的定时任务只选近 48 小时内容，累计最多新增 6 篇，留出早间新闻名额。06:30 起或手动运行时可用完当天剩余额度。每轮入选后立即随该轮发布。
- 每次回看最近 7 天。按原文发布时间归档，论文使用 arXiv 首次提交时间，推荐日与抓取日不参与归档。
- 每个北京时间自然日最多新增 9 篇，重复运行共享额度。以本轮开始时间为准，先筛近 24 小时的原文，有空位再筛 24 至 48 小时的内容，最后才回看 48 小时至 7 天的历史文章。每档最多送审两轮，每轮默认 24 条。合格内容不足时允许少发。
- 同一档内优先官方模型发布、首次开放权重和高价值强化学习进展。候选阶段轮换新闻、论文和来源，最终按精筛分数和上述优先级排序。
- arXiv 分页检索 cs.AI、cs.LG、cs.CL，并从 Hugging Face Daily Papers 补充论文，按论文 ID 去重。模型权重上线、框架发布和官方公告独立采集。
- 在 Daily digest 的 Summary 或 `data/source_health.json` 查看每个来源的窗口内数量、筛选结果和异常。连续两次失败或七天未发现更新时提示。部分来源受限不影响其他来源。
- 手动运行 Daily digest 即可重新检查最近一周。达到当日额度时仍更新来源统计。离线测试运行 `python -m unittest discover -s tests`。
