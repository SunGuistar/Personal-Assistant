# 今日晨报架构

## 系统概览

今日晨报是个人助手的可选模块，页面入口为 `/morning`。它采集国内、国际和 AI 资讯，用个人助手数据库中的记录生成今日建议（最多三条，含去向、依据与评估结论），并发布可查看的报告版本。页面还提供历史报告、新闻收藏和生成进度。后端由 FastAPI 路由、进程内任务执行器、业务服务、外部适配器和 LangGraph 工作流组成，运行数据保存在晨报自己的 SQLite 中。

## 整体架构

- 宿主通过 `app/main.py` 的 `_init_morning_report` 初始化数据库、任务执行器和路由。可选模块的就绪状态控制页面和 API 的访问时机。
- React 页面通过 `/api/morning/*` 查询报告、新闻与进度，通过 `/api/morning/regenerate` 提交手动生成。`MorningRunner` 执行长任务，生成逻辑集中在 `run_generate`。
- 生成服务从新闻适配器和个人库准备输入。LangGraph 按顺序运行资料整理、个人决策分析、正文组装和发布。个人分析与建议、独立评估和按需修正调用 DashScope，其余环节由程序处理。
- 用户可在生成或重新生成时选择「仅采集新闻」。生成服务完成同日采集和资讯快照后，只运行资讯整理、正文组装和发布节点，跳过个人数据准备、建议和评估。纯新闻报告使用 `news_only` 标记版本，展示资讯和采集说明。

## 代码地图

| 要查找的功能 | 阅读入口 |
| --- | --- |
| 页面、正文渲染与前端请求 | `web/src/pages/MorningReportPage.tsx`、`web/src/components/MorningReportBody.tsx`、`web/src/api/morning.ts` |
| API 与数据契约 | `api/__init__.py` 聚合路由，`api/runs.py` 处理运行详情与停止，`api/report.py` 处理版本查询与生成，`api/news.py` 处理星标和收藏。接口模型见 `schemas.py` 与对应路由。 |
| 执行和进度 | `services/runner.py` 管理运行状态和取消，`services/progress.py` 记录阶段，`api/progress.py` 对外提供快照与事件流。 |
| 资讯接入与个人数据 | `services/news_pipeline.py` 调用 `adapters/chinanews.py` 和 `adapters/aihot.py`，保存采集结果。个人证据从 `services/hub_readonly.py` 进入；公开社区检索见 `services/community_research.py` 与 `adapters/community.py`。 |
| 分析、正文与发布 | `services/report_service.py` 准备输入并调用 `graph/workflow.py`。合并后的建议 Agent、评估及工具见 `graph/subagents.py`、`services/decision_tools.py`。正文与结构化内容见 `services/report_assembly.py`、`services/report_news_content.py`。 |
| 存储与配置 | `db.py` 管理晨报 SQLite 和迁移，`models.py` 定义运行、资讯、报告版本和收藏等持久化模型，`config.py` 定义模块设置。 |

## 核心流程与数据流

1. **触发与采集。** 首次生成和重新生成均由用户提交。生成会复用符合当前采集策略且覆盖完整的当期采集结果，缺失或不符合时按类别复用同日已完整取得的资讯，只补查缺失或失效的来源；外部材料不跨报告日复用。中新网取国内、国际官方热点榜各前 10 条，保留榜单顺序且不对资讯去重；AI 资讯按 AIHOT 日报归属日期收录并保留主题与顺序。正文与速览不标注原文发布时间。任务跨过北京时间午夜后不再获取新的外部材料，只沿用原报告日已取得的结果，缺失时说明「已换日」。采集批次、新闻与覆盖缺口写入晨报库。提交可带客户端请求标识：同一标识的重试返回原任务及其版本，独立提交在生成占用时返回冲突；活动任务查询优先于当日查询，跨午夜后页面仍能找回原任务。
2. **准备个人证据并分析。** 生成服务从配置指定的个人库读取任务、长期计划、重要信息、备忘和阅读记录。个人回顾窗口为请求受理时固定的北京时间 `[前一天 00:00, 当天 00:00)`，部分证据以快照随任务保存。同一报告日再次生成时按类别复用冻结记录，只重读 `updated_at` 信号变化或无法确认变化的类别，缓存保存在 `personal_context_cache`。合并后的「目标分析与行动建议」Agent 使用本轮个人记录和冲突提示生成 0–3 条候选。生成、独立评估、按需修正和个人检索工具共用筛选后的冻结输入。范围和评估规则见[个人建议设计](docs/design-docs/personal-advice.md)与[评估档位](docs/design-docs/evaluation-tiers.md)。候选和评估每次重新生成。
3. **组装、发布和读取。** 新报告的正文只包含开篇速览、重要资讯、今日建议和信息说明；个人部分不再渲染「我的昨日」。主编节点将当期资讯、建议与依据快照组装成 Markdown，发布节点按受理时的报告日保存版本、结构化内容、评估结论与建议依据快照。发布条件为至少一条可读资讯或一个最终候选（含带评估提示的候选）；两者皆无时不创建版本，发布阶段跳过并记录「未发布」原因，进度返回 `unpublished_reason`，既有版本保持不变。资讯缺失会显示原因，个人分析、建议或评估失败可产生降级结果。当日正文通过 `GET /api/morning/report?scope=today` 查询最新已发布版本，历史列表按天显示最新发布版本，旧版本仍可查询；`GET /api/morning/report/{version_id}/markdown` 按版本返回已发布的 Markdown 原文（含已保存的依据、链接与评估原因），旧版按原文下载、不补写。新闻星标与收藏备注、重点状态由晨报库独立持久化，按资讯条目的 `entry_key` 归属：复用副本共享状态，独立收录的同标题/同链接条目互不影响；旧共享收藏在迁移 v10 按条目拆分并继承备注与重点。旧的 `GET /api/morning/personal_context` 已退役为 404，生成仍通过只读个人库取得输入。

## 架构边界与约束

- **数据归属。** 晨报写入宿主数据目录下的 `morning_report.db`，由模块自己的迁移器管理。生成路径用 SQLite `mode=ro` 和 `query_only` 打开配置的个人库，读取失败会记录缺口，不回退到其他数据库。独立的 `/personal_context` 查询通过宿主注入的会话执行只读查询，与生成路径使用不同的读取入口。
- **分析与正文。** 决策工具只检索本轮允许的个人记录。正文资讯、社区检索缓存和历史报告独立于模型输入。旧报告保存的依据按原版本读取。各代理的请求均使用原生 JSON mode 和原生工具协议，消费端解析并校验结果。模型拒绝 JSON mode 时转换为领域错误，由节点显式降级。建议的去向、条数与依据快照由程序校验，评估结论逐条附加；正文采用程序组装，DeepSeek 备用客户端未接入当前流程。
- **保留实现。** Qdrant、Embedding 和通用 RAG 实现仍在 `services/{qdrant_store,index_sync,rag_tool}.py` 与 `adapters/embedding.py`，这些是历史实现，仅保留兼容和独立测试用途。生成和发布均不连接 Qdrant。宿主存储浏览仅展示历史向量库条目，未连接服务端查询占用。旧新闻适配器也仍在代码树中，实际采集来源以 `run_collect` 为准。旧晨报助手与 Memory API 已停用，`Memory` 模型保留用于兼容历史 Schema。

## 横切关注点与文档导航

- **配置。** 晨报继承宿主加载的环境变量，模块设置使用 `PH_MR_` 前缀。个人库路径由 `PH_MR_PERSONAL_DB_PATH` 控制。DashScope 模型通过 `PH_MR_DASHSCOPE_MODEL` 配置，可按各模型免费额度调整。能力兼容和切换规则见[晨报开发规范](AGENTS.md)。
- **任务与诊断。** 执行器通过进程内线程池运行任务，阻止同类任务并发提交，停止请求由执行路径在检查点协作处理。正式发布版本、任务终态和发布阶段在同一事务提交。运行记录保存客户端提交标识并建唯一索引，重试按标识回读原任务。启动时按正式版本恢复遗留任务，未发布的待执行、运行中和停止中任务标为运行中断并释放占用。阶段进度、运行日志和用量保存在晨报库，页面通过快照和 SSE（服务器发送事件）获取进度。已发布任务的快照和停止结果关联报告版本。LangGraph 检查点使用单独的 SQLite 文件。采集 HTTP 和模型调用各自配置超时及有限重试。
- **文档与验证入口。** 宿主装配见[项目架构](../../ARCHITECTURE.md)，业务规则见[产品需求 §7](../../Docs/PRD.md#7-今日晨报v2-已完成能力)，详细设计及历史演进见[技术架构](../../Docs/Architecture.md)，开发约束见[晨报开发规范](AGENTS.md)。回归场景见 `tests/test_morning_*.py` 与 `web/src/test/morning*.test.tsx`。
