import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError, api } from "../lib/api";

export interface Report {
  id: number;
  report_date: string;
  version_no: number;
  is_primary: boolean;
  status: string;
  title: string;
  sections: Record<string, unknown>;
  content_md: string;
  window_start: string;
  window_end: string;
  snapshot_id: string;
  generation_mode: string;
  created_at: string;
}

export interface HistoryItem {
  id: number;
  report_date: string;
  version_no: number;
  is_primary: boolean;
  status: string;
  created_at: string;
}

export interface StatusOut {
  db_ok: boolean;
  mr_schema_version: number;
  schedule_enabled: boolean;
  today: string;
  today_run: {
    id: number;
    status: string;
    error: string | null;
    started_at: string | null;
    finished_at: string | null;
  } | null;
  news_counts: { domestic: number; international: number; ai: number };
}

export const useMorningStatus = () =>
  useQuery({ queryKey: ["morning", "status"], queryFn: () => api<StatusOut>("/morning/status"), refetchInterval: 15000 });

const beijingDateFormat = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" });
const dayMs = 24 * 60 * 60 * 1000;
const beijingOffsetMs = 8 * 60 * 60 * 1000;

export function beijingReportDate(now = Date.now()) {
  return beijingDateFormat.format(now);
}

function useBeijingReportDate(enabled: boolean) {
  const [date, setDate] = useState(beijingReportDate);
  useEffect(() => {
    if (!enabled) return;
    let timer: number;
    const update = () => {
      const now = Date.now();
      setDate(beijingReportDate(now));
      window.clearTimeout(timer);
      timer = window.setTimeout(update, dayMs - ((now + beijingOffsetMs) % dayMs));
    };
    update();
    document.addEventListener("visibilitychange", update);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", update);
    };
  }, [enabled]);
  return date;
}

export function useMorningReport(reportDate?: string, versionNo?: number) {
  const isToday = reportDate === undefined && versionNo === undefined;
  const today = useBeijingReportDate(isToday);
  return useQuery({
    queryKey: ["morning", "report", isToday ? `today:${today}` : reportDate, versionNo ?? 0],
    queryFn: () => {
      const qs = [
        reportDate && `report_date=${reportDate}`,
        versionNo && `version_no=${versionNo}`,
        isToday && "scope=today",
      ].filter(Boolean).join("&");
      return api<Report | null>(`/morning/report${qs ? `?${qs}` : ""}`);
    },
    retry: false,
    refetchInterval: 20000,
  });
}

export const useMorningHistory = () =>
  useQuery({ queryKey: ["morning", "history"], queryFn: () => api<{ items: HistoryItem[] }>("/morning/history") });

export type EvaluationTier = "light" | "medium" | "heavy";

const PENDING_SUBMISSION_KEY = "morning.pending-submission";
let pendingSubmissionId: string | null = null;

function newSubmissionId(): string {
  return globalThis.crypto?.randomUUID?.()
    ?? `mr-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function readPendingSubmissionId(): string | null {
  try {
    return window.sessionStorage.getItem(PENDING_SUBMISSION_KEY) ?? pendingSubmissionId;
  } catch {
    return pendingSubmissionId;
  }
}

function writePendingSubmissionId(id: string | null): void {
  pendingSubmissionId = id;
  try {
    if (id) window.sessionStorage.setItem(PENDING_SUBMISSION_KEY, id);
    else window.sessionStorage.removeItem(PENDING_SUBMISSION_KEY);
  } catch {
    // 存储不可用：本次页面内仍用模块变量保持同一次提交的标识。
  }
}

export function useRegenerate() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (args: { report_date?: string; evaluation_tier?: EvaluationTier; skip_agent?: boolean } = {}) => {
      const clientRequestId = readPendingSubmissionId() ?? newSubmissionId();
      writePendingSubmissionId(clientRequestId);
      try {
        const result = await api<{ run_id: number }>("/morning/regenerate", {
          method: "POST", json: { ...args, client_request_id: clientRequestId },
        });
        writePendingSubmissionId(null);
        return result;
      } catch (error) {
        // 4xx 是明确拒绝（如占用冲突），下一次点击属于新的独立提交。
        if (error instanceof ApiError && error.status >= 400 && error.status < 500) {
          writePendingSubmissionId(null);
        }
        throw error;
      }
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["morning"] });
    },
  });
}

// ---------- 进度面板 ----------

export type StageStatus =
  | "pending" | "running" | "success" | "warning"
  | "failed" | "skipped" | "interrupted" | "cancelled";

export interface StageInfo {
  stage: string;
  title: string;
  group: string | null;
  status: StageStatus;
  summary: string;
  reason: string;
  started_at: string | null;
  finished_at: string | null;
  elapsed_ms: number | null;
  attempts: number;
  last_event_at: string | null;
  data: Record<string, unknown> | null;
}

export interface RecentEvent {
  id: number;
  at: string;
  stage: string;
  level: string;
  message: string;
}

export interface ProgressSnapshot {
  run: {
    id: number;
    run_date: string;
    kind: string;
    status: string;
    evaluation_tier?: string | null;
    error: string | null;
    started_at: string | null;
    finished_at: string | null;
    version_id?: number | null;
    unpublished_reason?: string | null;
  } | null;
  stages: StageInfo[];
  recent: RecentEvent[];
  done_count: number;
  total_count: number;
  server_now: string;
  stall_seconds: number;
  seq: number;
  active?: boolean;
}

export const fetchProgress = (runId: number) =>
  api<ProgressSnapshot>(`/morning/progress?run_id=${runId}`);

export const fetchActiveProgress = (reportDate?: string) =>
  api<ProgressSnapshot>(`/morning/progress/active${reportDate ? `?report_date=${reportDate}` : ""}`);

export const stopRun = (runId: number) =>
  api<{ run_id: number; status: string; note?: string; version_id?: number | null }>(`/morning/runs/${runId}/stop`, {
    method: "POST",
  });

export interface TokenUsageItem {
  node: string;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_hit_tokens?: number | null;
  cache_miss_tokens?: number | null;
}

export const useMorningUsage = (runId: number, active: boolean) =>
  useQuery({
    queryKey: ["morning", "usage", runId],
    queryFn: () => api<{ items: TokenUsageItem[] }>(`/morning/usage?run_id=${runId}`),
    refetchInterval: active ? 5000 : false,
  });

export interface NewsReference {
  id: number;
  title: string;
  source_url: string | null;
  content_hash: string | null;
  entry_key?: string | null;
  category: string;
  is_important: boolean;
}

export const useReportNews = (versionId: number) => useQuery({
  queryKey: ["morning", "report-news", versionId],
  queryFn: () => api<{ items: NewsReference[] }>(`/morning/report/${versionId}/news`),
});

export function useNewsImportance() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, is_important }: { id: number; is_important: boolean }) =>
      api<NewsReference>(`/morning/news/${id}/importance`, { method: "PATCH", json: { is_important } }),
    onSuccess: (updated) => {
      qc.setQueriesData<{ items: NewsReference[] }>({ queryKey: ["morning", "report-news"] }, (old) =>
        old ? { items: old.items.map((item) => item.id === updated.id ||
          (updated.entry_key && item.entry_key === updated.entry_key)
          ? { ...item, is_important: updated.is_important } : item) } : old);
      void qc.invalidateQueries({ queryKey: ["morning", "report-news"] });
      void qc.invalidateQueries({ queryKey: ["morning", "favorites"] });
    },
  });
}

export interface FavoriteNews extends NewsReference {
  summary: string | null;
  note: string;
  is_highlighted: boolean;
}

export const useFavoriteNews = () => useQuery({
  queryKey: ["morning", "favorites"],
  queryFn: () => api<{ items: FavoriteNews[] }>("/morning/favorites"),
  refetchInterval: 20000,
});

export function useUpdateFavoriteNews() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...changes }: { id: number; note?: string; is_highlighted?: boolean }) =>
      api<FavoriteNews>(`/morning/favorites/${id}`, { method: "PATCH", json: changes }),
    onSuccess: () => { void qc.invalidateQueries({ queryKey: ["morning", "favorites"] }); },
  });
}
