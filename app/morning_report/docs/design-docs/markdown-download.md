# T11 下载指定历史版本及其展开依据

状态：设计已确认。实施范围见 [Issue #12](https://github.com/SunGuistar/Personal-Assistant/issues/12)，业务依据见[历史晨报与新闻收藏](../product-specs/history-and-favorites.md)。

## 版本读取与下载

- `GET /api/morning/report/{version_id}/markdown` 返回指定**已发布**版本的 Markdown 原文，`Content-Type: text/markdown`，`Content-Disposition` 使用 `morning-report-<报告日>-v<版本号>.md`。
- 版本不存在或非 `published` 时返回 404，与报告读取一致。
- 返回内容直接取版本保存的 `content_md`，不重新组装：新版本已包含逐条依据摘要、依据记录、社区参考链接和评估原因（页面上展开可见的内容同样在 Markdown 中）；旧版本按发布时内容下载，缺失的旧依据不以当前个人记录或新格式补写。
- 历史列表仍每个报告日只展示最新已发布版本；指定版本通过 `GET /report?report_date=…&version_no=…` 读取，下载接口以版本 ID 精确定位，两者互不替代。

## 页面

- 历史弹窗打开所选版本后，「下载 Markdown」请求上述接口，拿到文本后以文件形式保存；失败时保持弹窗，不影响阅读。
- 下载文件名包含报告日与版本号，便于离线区分同一日的多个版本。

## 验证

- TestClient：下载指定版本的正文与文件头；正文包含已保存的依据、社区链接和评估原因；同日两个版本分别下载各自内容；旧版无依据时按原文下载；未知或未发布版本 404；历史仍只列每日最新版本且可按版本号读取旧版。
- React：历史弹窗下载请求对应版本的下载地址并触发文件保存。