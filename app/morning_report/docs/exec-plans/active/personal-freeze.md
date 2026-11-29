# 执行计划：T07 冻结输入与增量读取

范围见 [Issue #8](https://github.com/SunGuistar/Personal-Assistant/issues/8)与[设计文档](../design-docs/personal-freeze.md)。

## 步骤

- [x] 晨报库新增 `personal_context_cache` 表与迁移 v7。
- [x] 只读个人库按类别计算信号、复用或重读，并输出 `reuse` 元数据。
- [x] 生成接入增量读取，记录复用/重读类别；个人阶段摘要同步。
- [x] 回归：冻结、按类别重读、无 `updated_at` 始终重读、新报告日全量、历史依据不被补写。

## 验证记录

- `pytest -k "test_morning and not test_morning_stage3_rag"`：全部通过。
- 新增 `tests/test_morning_personal_freeze.py`（6 项）：首次全量、未变类别复用、只重读变化类别、新报告日全量、生成中冻结与下一轮增量、已发布依据不被补写。
- `vitest run` 114 项通过；`tsc --noEmit` 与 `npm run build` 通过。

## 遗留

- 缓存按报告日保留，暂不清理历史日期；后续可随数据保留策略统一处理。