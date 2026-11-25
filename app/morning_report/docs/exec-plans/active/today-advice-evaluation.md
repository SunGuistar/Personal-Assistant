# 执行计划：T06 今日建议与轻档评估

范围见 [Issue #7](https://github.com/SunGuistar/Personal-Assistant/issues/7)与[设计文档](../design-docs/personal-advice.md)。使用隔离个人库、假模型和 FastAPI TestClient 验证。

## 步骤

- [x] 提示词：建议契约（0–3 条、唯一去向）与评估契约。
- [x] 工作流：`node_advice` 校验/排序/依据快照/零条原因；新增 `evaluate` 节点；正文只保留今日建议。
- [x] 发布：`sections.advice` 带评估结论与依据快照，`sections.evaluation`，新报告不再写 `yesterday_content`。
- [x] 冲突提示：只读读取搁置长期计划，与今日待办做保守关联并加入决策上下文。
- [x] 退役 `GET /personal_context`。
- [x] 前端：去向、评估结论与可展开依据；旧报告兼容。
- [x] 回归：新增 TestClient 用例，更新受影响的旧契约测试。

## 验证记录

- `pytest -k "test_morning and not test_morning_stage3_rag"`：全部通过（隔离临时库、假模型、模拟外部请求）。
- 新增 `tests/test_morning_today_advice.py`：去向与排序、重要信息不能作为去向、冲突建议与依据快照、三类零条原因、逐条评估结论、评估失败与 JSON mode 拒绝、新报告仅今日建议、旧报告可读、退役入口 404。
- `vitest run` 22 个文件 114 项通过；`tsc --noEmit` 与 `npm run build` 通过。

## 遗留

- 建议档位选择、事实错误追加评估与修正复评由 T08 处理。
- 目标分析仍生成内部 `yesterday_report` 供旧报告兼容，新报告不展示；后续可评估是否简化该输出。