# 执行计划：T12 按条目收藏

范围见 [Issue #13](https://github.com/SunGuistar/Personal-Assistant/issues/13)与[设计文档](../design-docs/entry-favorites.md)。

## 步骤

- [x] `news_items.entry_key` 与迁移 v10；采集新建/复用复制维护条目身份。
- [x] 星标与收藏按 `entry_key` 共享/隔离；旧共享收藏按行拆分。
- [x] 前端星标乐观更新按条目身份；收藏列表分别展示独立条目。
- [x] 回归与文档。

## 验证记录

- `pytest -k "test_morning and not test_morning_stage3_rag"`：全部通过。
- 新增 `tests/test_morning_entry_favorites.py`（4 项）；更新收藏与星标的旧共享行为用例。
- 前端 `vitest run` 120 项通过；`tsc --noEmit` 与 `npm run build` 通过。

## 遗留

- 旧 `hash:`/`id:` 设置行保留不删除，避免未经审核的数据清理；新代码只读取 `entry:` 键。