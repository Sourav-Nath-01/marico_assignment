// Typed client for the demo API (backend/app/api). Same origin: Vite proxies /api and /health.

export type Mode = "SIMULATED" | "LIVE";

export interface ProviderReadiness {
  ready: boolean;
  provider: string;
  model: string;
}

export interface Health {
  status: string;
  voice: string;
  modes: {
    SIMULATED: { available: boolean };
    LIVE: {
      available: boolean;
      enabled_by: string;
      anthropic_credential_in_environment: boolean;
      anthropic_credential_resolvable?: boolean;
      sarvam_api_key_configured: boolean;
      providers?: { llm: ProviderReadiness; stt: ProviderReadiness; tts: ProviderReadiness };
    };
  };
  voice_limits?: { max_audio_seconds: number; min_audio_seconds: number; max_audio_bytes: number };
}

export interface Retailer {
  retailer_id: string;
  retailer_name: string;
  city: string;
  state: string;
  preferred_language: string;
  distributor_id: string;
  outlet_type: string;
  segment: string;
  do_not_call: boolean;
  do_not_call_sources: string[];
  calling_window: string | null;
  voice_language_supported: boolean;
}

export interface DemoScenario {
  number?: number;
  title: string;
  scenario_id: string;
  retailer_id: string;
  highlights?: string;
  setup?: string;
  turns: number;
}

export interface ProviderInfo {
  role: "llm" | "stt" | "tts";
  label: "SIMULATED" | "LIVE" | "UNAVAILABLE" | "OFF";
  provider: string | null;
  model: string | null;
  detail: string;
}

export interface AgentAudio {
  media_type: string;
  base64: string;
  provider: string;
  model: string;
  voice: string;
  language_code: string;
  simulated: boolean;
  duration_seconds: number | null;
  latency_ms: number;
}

export interface ErrorBody {
  code: string;
  message: string;
  retryable: boolean;
  text_fallback: boolean;
  details: Record<string, unknown>;
}

export interface Transcription {
  transcript: string;
  selected_language: string;
  language: string | null;
  language_code: string | null;
  language_probability: number | null;
  confidence: number | null;
  confidence_basis: string;
  low_confidence: boolean;
  provider: string;
  model: string;
  simulated: boolean;
  latency_ms: number;
  audio_seconds: number | null;
  audio_bytes: number;
}

export interface Latency {
  stt_ms: number | null;
  llm_ms: number | null;
  agent_ms: number | null;
  tts_ms: number | null;
  total_ms: number;
  llm_requests: number;
}

export interface TranscriptEntry {
  speaker: "agent" | "retailer";
  turn: number;
  text: string;
  channel: "text" | "voice";
  status?: string;
  transcription?: Transcription | null;
  audio?: Omit<AgentAudio, "base64"> | null;
  audio_error?: ErrorBody | null;
  notices?: string[];
  latency?: Latency;
}

export interface OrderLine {
  sku_id: string;
  product_name: string;
  pack_size: string;
  selling_unit: string;
  quantity_units: number;
  unit_billing_price_inr: number;
  line_total_inr: number;
}

export interface Order {
  order_id: string;
  status: string;
  confirmation_status: string;
  integration_status: string;
  integration_detail: string;
  distributor_id: string;
  cart_version: number;
  inventory_reserved: boolean;
  confirmed_at: string | null;
  total_value_inr: number;
  lines: OrderLine[];
  /** The ORDER_CONFIRMED outbox event (null before confirmation). Only "ACKNOWLEDGED" means the mock OMS received it. */
  structured_record: StructuredOrderRecord | null;
}

export interface StructuredOrderRecord {
  event_id: string;
  event_type: string;
  delivery_status: "PENDING" | "FAILED" | "ACKNOWLEDGED";
  delivery_detail: string;
  attempts: number;
  payload_sha256: string;
  payload: Record<string, unknown>;
}

export interface ToolCall {
  turn: number;
  name: string;
  code: string;
  ok: boolean;
  duplicate: boolean;
  state_after: string;
  duration_ms: number;
}

export interface Suggestion {
  rank: number;
  sku_id: string;
  product: string;
  suggested_quantity_units: number;
  stock_band: string;
  unit_billing_price_inr: number;
  reason: string;
}

export interface HistoryRow {
  sku_id: string;
  product: string;
  last_order_date: string;
  days_since_last_order: number;
  last_order_quantity_units: number;
  average_monthly_quantity_units: number;
}

export interface Intelligence {
  retailer_context: {
    retailer: { name: string; city: string; outlet_type: string; segment: string };
    preferred_language: string;
    preferred_brands: string[];
    purchase_frequency_days: number;
    typical_order_value_inr: number;
    purchase_history: HistoryRow[];
  } | null;
  recommendations: { message: string; suggestions: Suggestion[] } | null;
  sku_resolution: {
    turn: number;
    text: string | null;
    code: string;
    matched_sku_id: string | null;
    candidates: { sku_id: string; product: string }[];
    clarify: string | null;
    message: string | null;
  }[];
  quantity_checks: { turn: number; arguments: Record<string, unknown>; code: string; message: string | null }[];
  inventory_checks: {
    turn: number;
    sku_id: string;
    product: string | null;
    requested_units: number | null;
    available_to_reserve_units: number | null;
    stock_band: string | null;
    outcome: string | null;
    code: string;
  }[];
  alternatives: { turn: number; sku_id: string; code: string; alternatives: { sku_id: string; product: string }[] }[];
  tool_calls: ToolCall[];
}

export type RecordRow = Record<string, string | number | boolean | null>;

export interface CallState {
  call_id: string;
  mode: Mode;
  status: "IN_PROGRESS" | "ENDED" | "BLOCKED";
  retailer: { retailer_id: string; retailer_name: string; city: string; preferred_language: string; distributor_id: string } | null;
  providers: ProviderInfo[];
  conversation: {
    state: string | null;
    language: string | null;
    identity_status: string | null;
    consent_status: string | null;
    turns: number;
    outcome: string | null;
    language_history: { turn: number; from: string; to: string; reason: string }[];
  };
  script: {
    scenario_id: string;
    title: string;
    setup: string;
    position: number;
    total: number;
    next_line: string | null;
    next_confidence: number | null;
  } | null;
  transcript: TranscriptEntry[];
  intelligence: Intelligence;
  orders: Order[];
  current_order: Order | null;
  pending_readback: { order_id: string; cart_version: number; language: string; valid_until: string; delivered: boolean } | null;
  exceptions: {
    do_not_call_block: { blocked: boolean; reasons: string[] } | null;
    do_not_call_requests: RecordRow[];
    callbacks: RecordRow[];
    complaints: RecordRow[];
    escalations: RecordRow[];
    market_insights: RecordRow[];
  };
  metrics: { llm_requests: number; input_tokens: number; output_tokens: number; tool_calls: number } | null;
}

export interface StartResponse {
  call_id: string;
  blocked: boolean;
  block_reasons: string[];
  opening_line: string | null;
  audio: AgentAudio | null;
  audio_error: ErrorBody | null;
  notices: string[];
  state: CallState;
}

export interface TurnResponse {
  call_id: string;
  turn: number;
  status: "OK" | "NO_SPEECH" | "UNSUPPORTED_LANGUAGE";
  channel: "text" | "voice";
  retailer_text: string;
  transcription: Transcription | null;
  agent_text: string;
  agent_language: string;
  audio: AgentAudio | null;
  audio_error: ErrorBody | null;
  notices: string[];
  latency: Latency;
  state: CallState;
}

export class ApiFailure extends Error {
  constructor(public status: number, public body: ErrorBody) {
    super(body.message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, init);
  } catch {
    throw new ApiFailure(0, {
      code: "NETWORK", message: "The demo API is not reachable. Is python -m app.api.server running?",
      retryable: true, text_fallback: false, details: {},
    });
  }
  const payload = await response.json().catch(() => null);
  if (!response.ok) {
    const body: ErrorBody = payload?.error ?? {
      code: `HTTP_${response.status}`, message: response.statusText, retryable: false, text_fallback: false, details: {},
    };
    throw new ApiFailure(response.status, body);
  }
  return payload as T;
}

const json = (body: unknown): RequestInit => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

export const api = {
  health: () => request<Health>("/health"),
  retailers: () => request<{ retailers: Retailer[] }>("/api/retailers"),
  scenarios: () => request<{ featured: DemoScenario[]; more: DemoScenario[] }>("/api/demo/scenarios"),
  start: (retailer_id: string, mode: Mode, scenario_id: string | null, voice_output: boolean) =>
    request<StartResponse>("/api/calls/start", json({ retailer_id, mode, scenario_id, voice_output })),
  text: (callId: string, text: string) => request<TurnResponse>(`/api/calls/${callId}/turn/text`, json({ text })),
  audio: (callId: string, wav: Blob, language: string) => {
    const form = new FormData();
    form.append("audio", wav, "utterance.wav");
    form.append("language", language);
    return request<TurnResponse>(`/api/calls/${callId}/turn/audio`, { method: "POST", body: form });
  },
  end: (callId: string) => request<CallState>(`/api/calls/${callId}/end`, { method: "POST" }),
  state: (callId: string) => request<CallState>(`/api/calls/${callId}/state`),
};
