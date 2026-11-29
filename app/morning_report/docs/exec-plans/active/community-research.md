# 执行计划：T09 公开社区检索

范围见 [Issue #10](https://github.com/SunGuistar/Personal-Assistant/issues/10)与[设计文档](../design-docs/community-research.md)。

## 步骤

- [x] 公开主题概括与隐私清洗；资讯标题加入建议上下文。
- [x] 通用网页搜索适配器与配置项；同日按主题缓存（迁移 v9）。
- [x] 建议引用 `community_refs` 校验、链接快照与展开展示；评估核对引用与相关性。
- [x] 回归与文档。

## 验证记录

- `pytest -k "test_morning and not test_morning_stage3_rag"`：全部通过。
- 新增 `tests/test_morning_community_research.py`（9 项）：主题隐私、结果解析与跳转解包、同日复用与空结果重试、换日重查、检索失败仍出建议、社区引用展示、非法引用拒绝、评估上下文、端到端复用。
- 前端 `vitest run` 通过；`tsc --noEmit` 与 `npm run build` 通过。

## 遗留

- 搜索端点为通用 HTML 页面，站点结构变化时按「无结果/检索失败」降级；后续如需稳定接口可替换 `PH_MR_COMMUNITY_SEARCH_URL`。