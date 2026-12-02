import { NavLink, useLocation } from "react-router-dom";
import {
  BookOpen,
  CalendarCheck,
  BrainCircuit,
  Database,
  NotebookPen,
  Sunrise,
} from "lucide-react";
import { cn } from "../../lib/utils";

// 计划管理始终首项；新增模块放在其后。
const NAV_ITEMS = [
  { to: "/plans", label: "计划管理", icon: CalendarCheck, tone: "sand" },
  { to: "/knowledge", label: "问答复习", icon: BrainCircuit, tone: "sage" },
  { to: "/experiences", label: "经验库", icon: NotebookPen, tone: "sky" },
  { to: "/morning", label: "今日晨报", icon: Sunrise, tone: "rose" },
  { to: "/reading", label: "阅读管理", icon: BookOpen, tone: "lilac" },
  { to: "/storage", label: "数据管理", icon: Database, tone: "ivory" },
];

function navLinkClass(active: boolean) {
  return cn(
    "paper-tab paper-nav-link flex items-center gap-2 px-3 py-2 font-display text-sm font-semibold text-neutral-900",
    active && "paper-tab-active"
  );
}

/**
 * PC 浏览器两栏工作台（本版本仅面向 PC，不做移动端适配）：
 * 左侧导航（192px）+ 中央业务区（flex 自适应 ≥650px，独立滚动）。
 * 重要信息与随手备忘已从全局右栏移入计划管理页面，不在其他页面展示。
 */
export function AppLayout({ children }: { children: React.ReactNode }) {
  const { pathname } = useLocation();
  return (
    <div className="paper-canvas flex h-screen w-full overflow-hidden">
      {/* 左栏：导航（计划管理为默认入口） */}
      <aside className="paper-sidebar flex w-48 shrink-0 flex-col">
        <div className="paper-brand px-4 pb-2 pt-4 text-base">个人助手</div>
        <nav className="flex flex-col gap-2 px-3 py-2">
          {NAV_ITEMS.map(({ to, label, icon: Icon, tone }) => (
            <NavLink key={to} to={to} data-tone={tone} className={({ isActive }) => navLinkClass(isActive || (to === "/storage" && ["/wechat", "/cleanup", "/github"].includes(pathname)) || (to === "/plans" && pathname === "/"))}>
              <Icon className="h-4 w-4 shrink-0" />
              <span className="whitespace-nowrap">{label}</span>
            </NavLink>
          ))}
        </nav>
      </aside>

      {/* 中央：业务工作区（独立纵向滚动） */}
      <main className={cn("flex-1 overflow-y-auto p-4", pathname === "/storage" ? "min-w-0" : "min-w-[650px]")}>{children}</main>
    </div>
  );
}
