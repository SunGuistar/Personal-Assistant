# 执行计划：T11 版本 Markdown 下载

范围见 [Issue #12](https://github.com/SunGuistar/Personal-Assistant/issues/12)与[设计文档](../design-docs/markdown-download.md)。

## 步骤

- [x] 新增 `GET /api/morning/report/{version_id}/markdown`，仅返回已发布版本原文。
- [x] 历史弹窗改为请求该接口并保存文件。
- [x] 回归：指定版本、依据/链接/评估原因、旧版原文、404、历史最新版与指定版本读取。
- [x] 文档同步。

## 验证记录

- `pytest -k "test_morning and not test_morning_stage3_rag"`：全部通过。
- 新增 `tests/test_morning_download.py`（4 项）。
- 前端 `vitest run` 通过；`tsc --noEmit` 与 `npm run build` 通过。

## 遗留

- 历史页面暂不提供版本选择器；指定旧版仍可通过报告日与版本号接口读取和下载。