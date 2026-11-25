import { render, screen } from "@testing-library/react";
import { MorningReportBody } from "../components/MorningReportBody";

it("今日建议展示全部条目、去向和可展开依据，昨日注解保留灰色", () => {
  const { container } = render(<MorningReportBody text={`**一、开篇速览**
速览
## 二、重要资讯
新闻
## 三、我的昨日
- **已完成**：整理项目方案。补充具体完成情况。
- 跟进待办。尚待确认。
## 四、今日建议
1. **推进方案**（去向：每日计划）
  - 依据：当前待办
  - 下一步：检查方案
  - 评估：通过

2. **记录想法**（去向：随手备忘）
  - 依据：备忘
  - 评估：未取得通过结论 — 评估失败
## 五、信息说明
来源`} />);
  expect(screen.getByRole("heading", { name: /已完成：整理项目方案/ })).toHaveClass("font-bold", "text-[18px]");
  expect(screen.getByRole("heading", { name: /推进方案/ })).toHaveClass("text-[20px]");
  expect(screen.getByRole("heading", { name: /记录想法/ })).toHaveClass("text-[20px]");
  expect(screen.getByText("每日计划")).toBeInTheDocument();
  expect(screen.getByText("随手备忘")).toBeInTheDocument();
  for (const title of ["一、开篇速览", "二、重要资讯", "三、我的昨日", "四、今日建议"]) {
    expect(screen.getByRole("heading", { name: title })).toHaveClass("text-[24px]");
  }
  const lists = container.querySelectorAll("[data-advice-list]");
  expect(lists).toHaveLength(1);
  expect(lists[0].children).toHaveLength(2);
  expect(screen.getAllByText("展开依据")).toHaveLength(2);
  expect(screen.getByText(/依据：当前待办/)).toBeInTheDocument();
  expect(screen.getByText(/评估发现事实错误|评估：通过/)).toBeInTheDocument();
  expect(screen.getByText("补充具体完成情况。").parentElement).toHaveClass("text-[#c7c7c7]");
});