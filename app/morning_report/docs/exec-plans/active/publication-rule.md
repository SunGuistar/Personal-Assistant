# 执行计划：T10 按内容决定发布

范围见 [Issue #11](https://github.com/SunGuistar/Personal-Assistant/issues/11)与[设计文档](../design-docs/publication-rule.md)。

## 步骤

- [x] 发布节点按可读资讯或最终候选决定是否创建版本。
- [x] 无内容时不创建版本，发布阶段跳过并记录原因；运行终态保留。
- [x] 进度快照暴露 `unpublished_reason`，页面显示未发布。
- [x] 回归：仅资讯、仅候选（含评估提示）、两者皆无、未发布不覆盖旧版本、最新版本选择。

## 验证记录

- `pytest -k "test_morning and not test_morning_stage3_rag"`：全部通过。
- 新增 `tests/test_morning_publication.py`（5 项）；更新缺资讯与跨午夜用例以匹配新发布条件。
- 前端 `vitest run` 118 项通过；`tsc --noEmit` 与 `npm run build` 通过。

## 遗留

- Markdown 下载与历史版本展开依据由 T11 处理。