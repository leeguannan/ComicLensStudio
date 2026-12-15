/**
 * ComicLens Studio M4 审核台 —— 类型安全 Fetch 封装与 SSE 订阅封装。
 */

import type {
  ApprovePlanRequest,
  CharacterRegistry,
  ComplianceStatusResponse,
  EditorialPlan,
  FocusedReviewCard,
  HitlStats,
  JobEvent,
  OutputsResponse,
  PlanResponse,
  PreviewTtsRequest,
  PreviewTtsResponse,
  ProjectConfig,
  ProjectScript,
  RenderJob,
  RenderRequest,
  ScriptResponse,
  SeriesSummary,
} from "../types/api";

export class ApiError extends Error {
  status: number;
  payload: unknown;

  constructor(status: number, message: string, payload?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.payload = payload;
  }
}

async function parseError(response: Response): Promise<ApiError> {
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    // 非 JSON 错误体
  }
  const detail =
    payload && typeof payload === "object" && "detail" in payload
      ? String((payload as { detail: unknown }).detail)
      : `请求失败（HTTP ${response.status}）`;
  return new ApiError(response.status, detail, payload);
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  if (init?.body !== undefined && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const response = await fetch(path, { ...init, headers });
  if (!response.ok) {
    throw await parseError(response);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

// ---------------------------------------------------------------------------
// 工作区 / 角色表
// ---------------------------------------------------------------------------

export const api = {
  listSeries: (): Promise<SeriesSummary[]> => request("/api/series"),

  getCharacters: (seriesId: string): Promise<CharacterRegistry> =>
    request(`/api/series/${encodeURIComponent(seriesId)}/characters`),

  saveCharacters: (seriesId: string, registry: CharacterRegistry): Promise<CharacterRegistry> =>
    request(`/api/series/${encodeURIComponent(seriesId)}/characters`, {
      method: "PUT",
      body: JSON.stringify(registry),
    }),

  createProject: (
    seriesId: string,
    payload: { project_id: string; source_episodes: number[]; mode?: "deep_commentary" },
  ): Promise<ProjectConfig> =>
    request(`/api/series/${encodeURIComponent(seriesId)}/projects`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  // -------------------------------------------------------------------------
  // 卡点 #1：编辑策划
  // -------------------------------------------------------------------------

  getPlan: (seriesId: string, projectId: string): Promise<PlanResponse> =>
    request(`/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/plan`),

  generatePlan: (seriesId: string, projectId: string): Promise<PlanResponse> =>
    request(
      `/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/plan/generate`,
      { method: "POST", body: JSON.stringify({}) },
    ),

  savePlan: (
    seriesId: string,
    projectId: string,
    editorialPlan: EditorialPlan,
  ): Promise<PlanResponse> =>
    request(`/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/plan`, {
      method: "PUT",
      body: JSON.stringify({ editorial_plan: editorialPlan }),
    }),

  approvePlan: (
    seriesId: string,
    projectId: string,
    payload: ApprovePlanRequest,
  ): Promise<PlanResponse> =>
    request(
      `/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/plan/approve`,
      { method: "POST", body: JSON.stringify(payload) },
    ),

  // -------------------------------------------------------------------------
  // 卡点 #2：双轨脚本
  // -------------------------------------------------------------------------

  getScript: (seriesId: string, projectId: string): Promise<ScriptResponse> =>
    request(`/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/script`),

  generateScript: (seriesId: string, projectId: string): Promise<ScriptResponse> =>
    request(
      `/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/script/generate`,
      { method: "POST", body: JSON.stringify({}) },
    ),

  saveScript: (
    seriesId: string,
    projectId: string,
    script: ProjectScript,
  ): Promise<ScriptResponse> =>
    request(`/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/script`, {
      method: "PUT",
      body: JSON.stringify({ script }),
    }),

  previewTts: (
    seriesId: string,
    projectId: string,
    beatId: string,
    payload: PreviewTtsRequest,
  ): Promise<PreviewTtsResponse> =>
    request(
      `/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/beats/${encodeURIComponent(beatId)}/preview-tts`,
      { method: "POST", body: JSON.stringify(payload) },
    ),

  // -------------------------------------------------------------------------
  // 卡点 #3：合规 / 渲染 / 产出
  // -------------------------------------------------------------------------

  getCompliance: (seriesId: string, projectId: string): Promise<ComplianceStatusResponse> =>
    request(
      `/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/compliance`,
    ),

  submitOverride: (
    seriesId: string,
    projectId: string,
    overrideReason: string,
  ): Promise<ComplianceStatusResponse> =>
    request(
      `/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/compliance/override`,
      { method: "POST", body: JSON.stringify({ override_reason: overrideReason }) },
    ),

  submitRender: (
    seriesId: string,
    projectId: string,
    payload: RenderRequest,
  ): Promise<RenderJob> =>
    request(`/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/render`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  getJob: (jobId: string): Promise<RenderJob> =>
    request(`/api/jobs/${encodeURIComponent(jobId)}`),

  getOutputs: (seriesId: string, projectId: string): Promise<OutputsResponse> =>
    request(
      `/api/projects/${encodeURIComponent(seriesId)}/${encodeURIComponent(projectId)}/outputs`,
    ),
};

// ---------------------------------------------------------------------------
// SSE 订阅封装：基于 fetch 流式读取 text/event-stream
// ---------------------------------------------------------------------------

export interface SseSubscribeOptions {
  onEvent: (event: JobEvent) => void;
  onError?: (error: Error) => void;
  onClose?: () => void;
  signal?: AbortSignal;
}

/**
 * 订阅 /api/jobs/{jobId}/events 的 SSE 流。
 * 返回一个 AbortController 供调用方取消订阅；流关闭/终态时自动结束。
 */
export function subscribeJobEvents(jobId: string, options: SseSubscribeOptions): AbortController {
  const controller = new AbortController();
  const { onEvent, onError, onClose, signal } = options;

  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", () => controller.abort(), { once: true });
  }

  void (async () => {
    try {
      const response = await fetch(`/api/jobs/${encodeURIComponent(jobId)}/events`, {
        headers: { Accept: "text/event-stream" },
        signal: controller.signal,
      });
      if (!response.ok || !response.body) {
        throw await parseError(response);
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";
      let eventType = "message";
      let dataLines: string[] = [];

      const dispatch = () => {
        if (dataLines.length === 0) {
          eventType = "message";
          return;
        }
        const raw = dataLines.join("\n");
        dataLines = [];
        try {
          const parsed = JSON.parse(raw) as JobEvent;
          if (!parsed.type) parsed.type = eventType;
          onEvent(parsed);
        } catch {
          // 忽略不可解析的帧
        }
        eventType = "message";
      };

      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let boundary = buffer.indexOf("\n\n");
        while (boundary !== -1) {
          const block = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          for (const line of block.split("\n")) {
            if (line.startsWith("event:")) {
              eventType = line.slice(6).trim();
            } else if (line.startsWith("data:")) {
              dataLines.push(line.slice(5).trimStart());
            }
          }
          dispatch();
          boundary = buffer.indexOf("\n\n");
        }
      }
      onClose?.();
    } catch (error) {
      if ((error as { name?: string }).name === "AbortError") {
        onClose?.();
        return;
      }
      onError?.(error instanceof Error ? error : new Error(String(error)));
    }
  })();

  return controller;
}

export type { FocusedReviewCard, HitlStats };
