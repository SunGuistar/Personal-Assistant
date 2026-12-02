# 合并晨报目标分析与行动建议

实施范围为主工作区的晨报生成、进度和兼容读取。依据[个人建议规格](../../product-specs/personal-review.md)与[个人建议设计](../../design-docs/personal-advice.md)。

## 进度

- [x] 确认昨日固定窗口仍作为本轮个人依据。排除资讯、社区资料、历史晨报、历史建议及更早的个人活动。
- [x] 合并候选生成阶段。保留独立评估、按需修正、旧报告和已保存的阶段进度。
- [x] 验证假模型请求范围、候选校验、发布、停止、恢复及前端进度。

## 决策

维持两次模型生成会重复发送个人上下文。合并后保留既有 `advice` 标识以沿用 Token 统计，生成用一个阶段状态呈现。旧 `goal_analysis` 行保留读取。新生成跳过社区请求，采集资讯仍供程序组装正文。无需数据库迁移。


## 验收结果

- 后端晨报回归执行了 `python -m pytest -k "test_morning and not test_morning_stage3_rag"`。首轮完成后，五个失败涉及阶段数和取消时机的旧断言。修正后，复跑相关场景、历史进度和输入隔离用例，共 8 项通过。
- `npm --prefix web test -- morning` 54 项通过，TypeScript 无输出检查和 `npm --prefix web run build` 通过。
- 沙箱内 Windows 本地回环的 `socketpair` 初始化挂起。后端用例在沙箱外用临时数据库和 Mock 跑通，关闭 LangSmith 跟踪。未运行 Qdrant 独立测试或 LIVE 模型测试。
