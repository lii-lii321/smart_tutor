import client from "./client";
import type {
  AgentBoardResponse,
  BatchImportResponse,
  BatchParseResponse,
  BatchStatusUpdateResponse,
  OrderDetail,
  OrderListResponse,
  ParsedOrderItem,
  RecommendedTeacher,
  TeacherOrderRecommendationResponse,
} from "./types";

export const ordersApi = {
  batchParse: (rawText: string) =>
    client.post<BatchParseResponse>("/orders/batch-parse", { raw_text: rawText }).then((r) => r.data),

  batchImport: (items: ParsedOrderItem[]) =>
    client.post<BatchImportResponse>("/orders/batch-import", { items }).then((r) => r.data),

  listOrders: (page = 1, pageSize = 20, status?: string, q?: string) =>
    client
      .get<OrderListResponse>("/orders/", { params: { page, page_size: pageSize, status, q } })
      .then((r) => r.data),

  getOrder: (orderId: number) =>
    client.get<OrderDetail>(`/orders/${orderId}`).then((r) => r.data),

  // 订单找教员：匹配推荐 + 邀约（邀约走站内通知，不暴露家长联系方式）
  recommendedTeachers: (orderId: number, limit = 10) =>
    client
      .get<RecommendedTeacher[]>(`/orders/${orderId}/recommended-teachers`, { params: { limit } })
      .then((r) => r.data),

  inviteTeacher: (orderId: number, teacherId: number) =>
    client
      .post<{ detail: string }>(`/orders/${orderId}/invite-teacher`, { teacher_id: teacherId })
      .then((r) => r.data),

  batchStatus: (orderIds: number[], targetStatus: string) =>
    client
      .post<BatchStatusUpdateResponse>("/orders/batch-status", { order_ids: orderIds, target_status: targetStatus })
      .then((r) => r.data),

  // 按编号清单批量归档：中介线下整理好编号（raw_id/数字 id 混合，任意分隔符）粘贴一键下架
  archiveByCodes: (codes: string[]) =>
    client
      .post<{ archived: number; skipped: number; not_found: string[] }>("/orders/batch-archive-by-codes", { codes })
      .then((r) => r.data),

  // 按编号清单批量线下成交：线下撮合完成的单直达已完成入台账；
  // 有已收款投递（定金/试课/尾款）的编号会被后端拦截（blocked），需走投递审核
  completeByCodes: (codes: string[]) =>
    client
      .post<{ completed: number; skipped: number; not_found: string[]; blocked: string[] }>(
        "/orders/batch-complete-by-codes",
        { codes },
      )
      .then((r) => r.data),

  updateOrder: (orderId: number, data: Record<string, unknown>) =>
    client.patch<OrderDetail>(`/orders/${orderId}`, data).then((r) => r.data),

  // 线下成交录账：成交同时登记实际收到的信息费（金额由中介填，系统只回显应得值核对）。
  // 与 completeByCodes 的区别：那条只改状态、不产生财务流水，账目上看不到收入
  recordOfflineDeal: (
    orderId: number,
    payload: {
      amount: number;
      teacher_name?: string | null;
      remark?: string | null;
      /** 成交发生日期（ISO8601）：补录历史成交时按真实日期入账 */
      deal_at?: string | null;
    },
  ) =>
    client
      .post<{
        order_id: number;
        raw_id: string | null;
        amount: number;
        record_id: number;
        order_status: string;
        expected_fee: number;
      }>(`/orders/${orderId}/offline-deal`, payload)
      .then((r) => r.data),

  archive: (orderId: number) =>
    client.post<OrderDetail>(`/orders/${orderId}/archive`).then((r) => r.data),

  republish: (orderId: number) =>
    client.post<OrderDetail>(`/orders/${orderId}/republish`).then((r) => r.data),

  ordersExportUrl: (status?: string, q?: string) => {
    const params = new URLSearchParams();
    if (status) params.append("status", status);
    if (q) params.append("q", q);
    const qs = params.toString();
    return `/orders/export${qs ? `?${qs}` : ""}`;
  },
};

export const publicApi = {
  getBoard: (inviteCode: string) =>
    client.get<AgentBoardResponse>(`/public/agent/${inviteCode}/board`).then((r) => r.data),

  getRecommendations: (inviteCode: string, limit = 12) =>
    client
      .get<TeacherOrderRecommendationResponse>(`/recommendations/${inviteCode}`, { params: { limit } })
      .then((r) => r.data),
};
