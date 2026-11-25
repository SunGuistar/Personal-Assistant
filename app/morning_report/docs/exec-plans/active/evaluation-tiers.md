# 执行计划：T08 评估档位与修正循环

范围见 [Issue #9](https://github.com/SunGuistar/Personal-Assistant/issues/9)与[设计文档](../design-docs/evaluation-tiers.md)。

## 步骤

- [x] `run_records.evaluation_tier` 与迁移 v8；提交接口、响应、进度回显档位。
- [x] 评估节点按档位执行基础次数；事实错误触发修正与追加评估，上限 3 次、总上限 15 次。
- [x] 修正校验复用候选校验；修正不可用或复评失败时的最终结论。
- [x] 前端档位选择、提交、生成期间锁定与结束恢复轻档。
- [x] 回归与文档。

## 验证记录

- `pytest -k "test_morning and not test_morning_stage3_rag"`：全部通过。
- 新增 `tests/test_morning_evaluation_tiers.py`（13 项）：档位锁定与重放、默认轻档、非法档位、三档基础次数、修正后复评、无法解决的事实错误、重档上限、非法修正、复评失败未取得结论、中档继续评估。
- 前端 `vitest run` 通过；`tsc --noEmit` 与 `npm run build` 通过。

## 遗留

- 社区检索与相关性说明由 T09 处理。