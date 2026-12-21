import axios from "axios";
import { getPassword, noteUnauthorized } from "@/lib/password";

const BASE = process.env.REACT_APP_BACKEND_URL;
export const API = `${BASE}/api`;

const client = axios.create({ baseURL: API, timeout: 30000 });

client.interceptors.request.use((config) => {
  const password = getPassword();
  if (password) {
    config.headers["X-App-Password"] = password;
  }
  return config;
});

client.interceptors.response.use(
  (response) => response,
  (error) => {
    const status = error?.response?.status;
    const body = error?.response?.data;
    if (status) noteUnauthorized(status, body);
    return Promise.reject(error);
  },
);

export const api = {
  post: (path, data = {}) => client.post(path, data).then((r) => r.data),
  sendIntakeLink: (id) => client.post("/intake/lead/" + encodeURIComponent(id) + "/send").then((r) => r.data),
  intakeAvailability: () => client.get("/intake/admin/availability").then((r) => r.data),
  saveIntakeAvailability: (schedule) => client.put("/intake/admin/availability", schedule).then((r) => r.data),
  quoteOptions: () => client.get("/quotes/options").then((r) => r.data),
  quoteLead: (id) => client.get("/quotes/lead/" + encodeURIComponent(id)).then((r) => r.data),
  quotePhoto: (url, signal) => client.get(new URL(url).pathname.replace(/^\/api/, ""), { responseType: "blob", signal }).then((r) => r.data),
  listQuotes: () => client.get("/quotes").then((r) => r.data),
  getQuote: (id) => client.get("/quotes/" + id).then((r) => r.data),
  estimateQuote: (data) => client.post("/quotes/estimate", data).then((r) => r.data),
  saveQuote: (id, data) => (id ? client.put("/quotes/" + id, data) : client.post("/quotes", data)).then((r) => r.data),
  sendQuote: (id, data) => client.post("/quotes/" + id + "/send", data).then((r) => r.data),
  confirmQuoteDeposit: (id, data) => client.post("/quotes/" + id + "/deposit", data).then((r) => r.data),
  listOpportunities: (params = {}) =>
    client.get("/opportunities", { params }).then((r) => r.data),
  getOpportunity: (id, { fresh = false } = {}) =>
    client
      .get(`/opportunities/${id}`, { params: fresh ? { fresh: true } : {} })
      .then((r) => r.data),
  summary: () => client.get("/opportunities/summary").then((r) => r.data),
  missions: () => client.get("/opportunities/missions").then((r) => r.data),
  pipeline: () => client.get("/opportunities/pipeline").then((r) => r.data),
  recent: (limit = 10) =>
    client.get("/opportunities/recent", { params: { limit } }).then((r) => r.data),
  top: (limit = 10) =>
    client.get("/opportunities/top", { params: { limit } }).then((r) => r.data),
  updateStatus: (id, status) =>
    client.patch(`/opportunities/${id}/status`, { status }).then((r) => r.data),
  updateMission: (id, daily_mission) =>
    client
      .patch(`/opportunities/${id}/mission`, { daily_mission })
      .then((r) => r.data),
  updateFields: (id, patch) =>
    client.patch(`/opportunities/${id}/fields`, patch).then((r) => r.data),
  recordResult: (id, payload) =>
    client.post(`/opportunities/${id}/result`, payload).then((r) => r.data),
  // One-tap pass: Status → Disqualified + Rejection reason + Activity Log line.
  rejectionReasons: () => client.get("/rejection-reasons").then((r) => r.data),
  passBacklog: (limit = 200) =>
    client.get("/pass-backlog", { params: { limit } }).then((r) => r.data),
  passOpportunity: (id, reason, note) =>
    client.post(`/opportunities/${id}/pass`, { reason, note }).then((r) => r.data),
  undoPass: (id, previous_status) =>
    client.post(`/opportunities/${id}/pass/undo`, { previous_status }).then((r) => r.data),
  // AI-approved permits that never reached Leads (promotion automation stalled).
  pipelineWaiting: () => client.get("/pipeline/waiting").then((r) => r.data),
  promoteSignal: (rawId) =>
    client.post(`/pipeline/waiting/${rawId}/promote`).then((r) => r.data),
  passSignal: (rawId, reason, note) =>
    client.post(`/pipeline/waiting/${rawId}/pass`, { reason, note }).then((r) => r.data),
  addActivity: (id, type, note) =>
    client
      .post(`/opportunities/${id}/activity`, { type, note })
      .then((r) => r.data),
  config: () => client.get("/config").then((r) => r.data),
  schema: () => client.get("/schema").then((r) => r.data),
  cacheStatus: () => client.get("/cache-status").then((r) => r.data),
  refreshCache: () => client.post("/cache-refresh").then((r) => r.data),
  laneBreakdown: () =>
    client.get("/opportunities/lanes").then((r) => r.data),
  topByLane: (limit = 4) =>
    client.get("/opportunities/top-by-lane", { params: { limit } }).then((r) => r.data),
  leadsNextBestAction: () =>
    client.get("/leads/next-best-action").then((r) => r.data),
  leadsAction: (id, body) =>
    client.post(`/leads/${id}/action`, body).then((r) => r.data),
  leadsUpdateMessage: (id, message) =>
    client.patch(`/leads/${id}/message`, { message }).then((r) => r.data),

  // Perplexity research (feature-flagged; returns 503 when key missing)
  research: (payload) =>
    client.post("/research", payload).then((r) => r.data),
  researchStatus: () =>
    client.get("/research/status").then((r) => r.data),

  // Twilio Number Lookup — read-only carrier / line type / caller name.
  // Feature-flagged; returns 503 when TWILIO_ACCOUNT_SID / TOKEN missing.
  twilioLookup: (number) =>
    client
      .get(`/lookup/twilio/${encodeURIComponent(number)}`)
      .then((r) => r.data),
  twilioLookupStatus: () =>
    client.get("/lookup/twilio/status").then((r) => r.data),

  // On-demand portfolio check (Make webhook; returns 503 when not configured)
  portfolioCheck: (id) =>
    client.post(`/opportunities/${id}/portfolio-check`).then((r) => r.data),

  // On-demand outreach writer (Make webhook; returns 503 when not configured)
  outreachWrite: (id) =>
    client.post(`/opportunities/${id}/outreach-write`).then((r) => r.data),

  // On-demand Contact Finder (Make webhook; 503 when not configured)
  findContact: (id) =>
    client.post(`/opportunities/${id}/find-contact`).then((r) => r.data),

  // On-demand Lead Re-check for new public info (Make webhook; 503 when not configured)
  recheckLead: (id) =>
    client.post(`/opportunities/${id}/recheck`).then((r) => r.data),

  // Fresh Intel digest — leads the daily review agent flagged with new info
  freshIntel: (limit = 20) =>
    client.get("/digest/fresh-intel", { params: { limit } }).then((r) => r.data),

  // Daily outreach queue — top N ready leads not yet contacted today
  outreachQueue: (target) =>
    client.get("/outreach/queue", { params: target ? { target } : {} }).then((r) => r.data),

  // Morning prep — fire outreach writer for queued leads missing a message
  outreachPrepare: (target) =>
    client.post("/outreach/prepare", null, { params: target ? { target } : {} }).then((r) => r.data),

  // Warm-up scoreboard — reply rate per touch + booked estimates per lead
  warmingScoreboard: () =>
    client.get("/scoreboard/warming").then((r) => r.data),

  // Draft a Note — playbooks (read-only Airtable) + drafts (Mongo-backed)
  listPlaybooks: () =>
    client.get("/message-playbooks").then((r) => r.data),
  updatePlaybook: (id, patch) =>
    client.patch(`/message-playbooks/${id}`, patch).then((r) => r.data),
  listDrafts: (opportunity_id) =>
    client.get("/drafts", { params: { opportunity_id } }).then((r) => r.data),
  listDraftQueue: (status = "Ready for Ryan review", limit = 200) =>
    client
      .get("/drafts/queue", { params: { status, limit } })
      .then((r) => r.data),
  createDraft: (payload) =>
    client.post("/drafts", payload).then((r) => r.data),
  getDraft: (id) => client.get(`/drafts/${id}`).then((r) => r.data),
  updateDraft: (id, patch) =>
    client.patch(`/drafts/${id}`, patch).then((r) => r.data),
  deleteDraft: (id) => client.delete(`/drafts/${id}`).then((r) => r.data),

  logHandoff: (opp_id, payload) =>
    client
      .post(`/opportunities/${opp_id}/handoff`, payload)
      .then((r) => r.data),
  // Shop-number call. Bridge rings Ryan first, then the lead.
  callLead: (id, mode = "bridge") =>
    client.post(`/opportunities/${id}/call`, { mode }).then((r) => r.data),
  // Shop-number text. The server adds the STOP line if body omits it.
  textLead: (id, body) =>
    client.post(`/opportunities/${id}/text`, { body }).then((r) => r.data),
  listHandoffs: (opp_id, limit = 50) =>
    client
      .get(`/opportunities/${opp_id}/handoffs`, { params: { limit } })
      .then((r) => r.data),

  // Follow-ups + monthly KPIs — surface the leads Ryan touched but never
  // nudged, and show how the pipeline is trending.
  dueFollowUps: (limit = 20) =>
    client.get("/follow-ups/due", { params: { limit } }).then((r) => r.data),
  monthlyKpis: () => client.get("/kpis/monthly").then((r) => r.data),

  // Learning loop — top patterns the app has learned from Ryan's confirmed
  // outcomes. Read-only. Silent if there aren't enough observations yet.
  learningInsights: (limit = 3) =>
    client.get("/learning/insights", { params: { limit } }).then((r) => r.data),

  // Reverse Lookup — matches an inbound call/text number back to a lead.
  lookupByPhone: (number) =>
    client.get(`/opportunities/by-phone/${encodeURIComponent(number)}`).then((r) => r.data),

  // Landlord Portfolio Roll-Up — sibling properties owned by the same
  // landlord (matched by shared email > phone tail > name). Returns
  // { portfolio: [], match_key, count } — safe to call on non-landlord
  // records (returns empty).
  landlordPortfolio: (opp_id) =>
    client.get(`/opportunities/${opp_id}/portfolio`).then((r) => r.data),

  // Morning brief — same content that ships in the 7am email. Used by the
  // in-app MorningBrief panel and by Settings' "test send" button.
  morningBrief: () =>
    client.get("/morning-brief/preview").then((r) => r.data),
  sendMorningBriefNow: () =>
    client.post("/morning-brief/send-now").then((r) => r.data),

  // User preferences — sender email that appears on mailto: drafts, etc.
  getUserSettings: () =>
    client.get("/settings/user").then((r) => r.data),
  updateUserSettings: (patch) =>
    client.patch("/settings/user", patch).then((r) => r.data),

  // Property Manager Discovery Queue — Claude owns Review Status on the
  // Airtable side. GEAUXleads is a strictly-read viewer. Default filter
  // is "worth_a_look"; pass status: "all" to see every record.
  discoveryPropertyManagers: (status = "worth_a_look") =>
    client.get("/discovery/property-managers", { params: { status } }).then((r) => r.data),

  // Real Estate Agent Outreach — 10 curated agents for the pre-listing
  // "photo-ready bathroom" pitch. Outreach Gate on the Airtable side
  // controls whether a mailto/sms can render — if Locked, the app shows
  // the pitch as read-only preview.
  discoveryRealEstateAgents: (status = "all") =>
    client.get("/discovery/real-estate-agents", { params: { status } }).then((r) => r.data),

  // Auto-fill contact — the ONE Discovery-side write in the app.
  // Writes verified email/phone to the Real Estate Agent Outreach table.
  // Never touches governed fields (Outreach Gate is still Claude's).
  enrichRealEstateAgentContact: (recordId, payload) =>
    client
      .post(`/discovery/real-estate-agents/${encodeURIComponent(recordId)}/enrich`, payload)
      .then((r) => r.data),

  // GEAUXleads-local archive (UI hide only — never mutates Airtable/Make)
  listLocalArchive: (feed) =>
    client.get(`/local-state/${feed}/archived`).then((r) => r.data),
  archiveLocal: (feed, recordIds) =>
    client.post(`/local-state/${feed}/archive`, { record_ids: recordIds }).then((r) => r.data),
  unarchiveLocal: (feed, recordIds) =>
    client.post(`/local-state/${feed}/unarchive`, { record_ids: recordIds }).then((r) => r.data),

  // CSV exports (server-generated; whitelist per feed; formula-injection safe)
  // Accepts an optional URLSearchParams / plain object so the export matches
  // the filters currently applied on-screen.
  csvOpportunitiesUrl: (params) => {
    const base = `${BASE}/api/exports/opportunities.csv`;
    if (!params) return base;
    const qs = params instanceof URLSearchParams
      ? params.toString()
      : new URLSearchParams(params).toString();
    return qs ? `${base}?${qs}` : base;
  },
  csvDiscoveryUrl: (feed) => `${BASE}/api/exports/discovery/${feed}.csv`,

  // Landlords — 63 STR-license property owners, no phone/email yet.
  // GEAUXleads generates printable letters for USPS drop; ids param
  // (comma-separated) pulls an exact batch for the print view.
  discoveryLandlords: ({ status = "not_contacted", ids = null } = {}) =>
    client.get("/discovery/landlords", {
      params: { status, ids: ids ? ids.join(",") : undefined },
    }).then((r) => r.data),



  // Investor Intelligence — real estate investors / LLC entities tracking
  // multi-property portfolios. GEAUXleads is a read-only viewer.
  discoveryInvestors: (status = "all") =>
    client.get("/discovery/investors", { params: { status } }).then((r) => r.data),

  // Trade Partner Finder — remodelers, designers, architects and showrooms
  // that hire finish subs. Read-only; contact details arrive only after
  // Ryan sets "Ready to pitch".
  discoveryTradePartners: (status = "all") =>
    client.get("/discovery/trade-partners", { params: { status } }).then((r) => r.data),
};
