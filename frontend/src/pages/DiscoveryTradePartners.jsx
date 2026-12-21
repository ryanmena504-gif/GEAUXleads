import React, { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import {
  ArrowLeft,
  Handshake,
  Mail,
  Phone,
  Lock,
  Globe,
  ExternalLink,
  Linkedin,
  User,
  MapPin,
} from "lucide-react";
import { api } from "@/lib/api";
import DiscoveryNav from "@/components/DiscoveryNav";

/**
 * DiscoveryTradePartners — businesses that hire or refer finish subs:
 * remodelers and GCs, interior designers, architects, tile/stone and
 * kitchen/bath showrooms. Reads the "Trade Partner Finder" table.
 *
 * Outreach rule (Ryan, Dec 2026): nothing here sends. Every record starts
 * locked. Only "Ready to pitch", which Ryan sets himself in Airtable,
 * shows Email and Call, and those only open a draft in his own apps. The
 * backend doesn't even return the email or phone while a record is locked.
 * LinkedIn links are searches Ryan opens himself.
 */

const STATUS_TABS = [
  { key: "all", label: "All" },
  { key: "ready", label: "Ready to pitch" },
  { key: "locked", label: "Waiting on you" },
];

const TYPE_ALL = "All types";

const digitsOnly = (v) => (v || "").toString().replace(/[^\d+]/g, "");

const domainFromUrl = (u) => {
  if (!u) return null;
  try {
    const url = new URL(u.startsWith("http") ? u : `https://${u}`);
    return url.hostname.replace(/^www\./, "");
  } catch {
    return u.replace(/^https?:\/\/(www\.)?/, "").split("/")[0];
  }
};

const hrefFor = (u) => (u && u.startsWith("http") ? u : `https://${u}`);

const FitDots = ({ fit, id }) => (
  <span
    className="inline-flex items-center gap-[3px]"
    title={`Fit ${fit || 0} of 5`}
    data-testid={`partner-fit-${id}`}
  >
    {[1, 2, 3, 4, 5].map((n) => (
      <span
        key={n}
        className="inline-block h-[6px] w-[6px] rounded-full"
        style={{ background: n <= (fit || 0) ? "var(--bh-brass)" : "var(--bh-hair-strong)" }}
      />
    ))}
  </span>
);

const GateChip = ({ ready, id }) => {
  const fg = ready ? "var(--bh-olive)" : "#8a5a45";
  const bg = ready ? "var(--bh-olive-mute)" : "rgba(138,90,69,0.10)";
  const border = ready ? "rgba(107,122,85,0.32)" : "rgba(138,90,69,0.28)";
  return (
    <span
      data-testid={`partner-gate-${ready ? "ready" : "locked"}-${id}`}
      className="inline-flex items-center gap-1 rounded-full border px-2 py-[1px] text-[10px] font-medium tracking-tight whitespace-nowrap"
      style={{ color: fg, background: bg, borderColor: border }}
    >
      {!ready && <Lock size={9} strokeWidth={2} />}
      {ready ? "Ready to pitch" : "Needs your yes"}
    </span>
  );
};

const chipStyle = {
  background: "var(--bh-surface)",
  color: "var(--bh-ink-2)",
  borderColor: "var(--bh-hair-strong)",
};

const LinkChip = ({ href, testId, icon: Icon, children }) => (
  <a
    href={href}
    target="_blank"
    rel="noopener noreferrer"
    data-testid={testId}
    className="inline-flex items-center gap-1.5 h-8 px-3 rounded-md text-[11.5px] font-medium border"
    style={chipStyle}
  >
    <Icon size={11} strokeWidth={2} /> {children}
  </a>
);

const Row = ({ partner }) => {
  const phone = partner.outreach_ready && partner.phone ? digitsOnly(partner.phone) : null;
  const domain = domainFromUrl(partner.website);
  return (
    <div
      data-testid={`partner-row-${partner.id}`}
      className="bh-surface rounded-md p-4"
      style={{ border: "1px solid var(--bh-hair)" }}
    >
      <div className="flex items-start justify-between gap-3 flex-wrap">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 flex-wrap">
            <Handshake size={13} className="text-[var(--bh-brass)] shrink-0" />
            <div className="font-display text-[16px] font-semibold text-[var(--bh-ink)] leading-tight">
              {partner.name || "Unnamed business"}
            </div>
            <FitDots fit={partner.fit} id={partner.id} />
          </div>
          <div className="mt-0.5 text-[12px] text-[var(--bh-ink-3)] flex items-center gap-2 flex-wrap">
            {partner.partner_type && <span>{partner.partner_type}</span>}
            {partner.area && (
              <span className="inline-flex items-center gap-1">
                <MapPin size={10} strokeWidth={1.75} /> {partner.area}
              </span>
            )}
          </div>
          <div className="mt-1 text-[12.5px] text-[var(--bh-ink-2)] flex items-center gap-1.5">
            <User size={11} strokeWidth={1.75} />
            {partner.decision_maker ? (
              <span data-testid={`partner-dm-${partner.id}`}>
                {partner.decision_maker}
                {partner.role && <span className="text-[var(--bh-ink-3)]">, {partner.role}</span>}
              </span>
            ) : (
              <span className="italic text-[var(--bh-ink-mute)]">Decision maker not confirmed yet</span>
            )}
          </div>
        </div>
        <div className="flex flex-col items-end gap-1">
          <GateChip ready={partner.outreach_ready} id={partner.id} />
          {partner.outreach_status && partner.outreach_status !== "Not contacted" && (
            <span className="text-[10.5px] text-[var(--bh-ink-3)]">{partner.outreach_status}</span>
          )}
        </div>
      </div>

      {partner.why_target && (
        <div className="mt-3 text-[12.5px] text-[var(--bh-ink-2)] leading-snug bh-surface-2 rounded-sm p-2.5">
          <span className="mono text-[9.5px] uppercase tracking-widest text-[var(--bh-ink-mute)] mr-1.5">
            Why:
          </span>
          {partner.why_target}
        </div>
      )}
      {partner.outreach_angle && (
        <div className="mt-2 text-[12.5px] text-[var(--bh-ink-2)] leading-snug">
          <span className="mono text-[9.5px] uppercase tracking-widest text-[var(--bh-brass)] mr-1.5">
            Angle:
          </span>
          {partner.outreach_angle}
        </div>
      )}
      {partner.notes && (
        <div className="mt-2 text-[11.5px] text-[var(--bh-ink-3)] leading-snug">{partner.notes}</div>
      )}

      <div className="mt-3 flex items-center gap-2 flex-wrap">
        {partner.linkedin_url && (
          <LinkChip href={partner.linkedin_url} testId={`partner-linkedin-${partner.id}`} icon={Linkedin}>
            Find on LinkedIn <ExternalLink size={9} />
          </LinkChip>
        )}
        {domain && (
          <LinkChip href={hrefFor(partner.website)} testId={`partner-web-${partner.id}`} icon={Globe}>
            {domain} <ExternalLink size={9} />
          </LinkChip>
        )}
        {partner.source_url && (
          <LinkChip href={partner.source_url} testId={`partner-source-${partner.id}`} icon={ExternalLink}>
            Source
          </LinkChip>
        )}
        {partner.outreach_ready && partner.email && (
          <a
            href={`mailto:${encodeURIComponent(partner.email)}`}
            data-testid={`partner-mailto-${partner.id}`}
            className="inline-flex items-center gap-1.5 h-8 px-3 rounded-md text-[11.5px] font-medium border"
            style={{ background: "var(--bh-brass)", color: "var(--bh-surface)", borderColor: "var(--bh-brass)" }}
          >
            <Mail size={11} strokeWidth={2} /> Draft email
          </a>
        )}
        {phone && (
          <a
            href={`tel:${phone}`}
            data-testid={`partner-call-${partner.id}`}
            className="inline-flex items-center gap-1.5 h-8 px-3 rounded-md text-[11.5px] font-medium border"
            style={chipStyle}
          >
            <Phone size={11} strokeWidth={2} /> Call {partner.phone}
          </a>
        )}
      </div>
      {!partner.outreach_ready && (partner.has_email || partner.has_phone) && (
        <div
          className="mt-2 flex items-center gap-1.5 text-[11px] text-[var(--bh-ink-3)]"
          data-testid={`partner-locked-note-${partner.id}`}
        >
          <Lock size={10} strokeWidth={1.75} />
          Public {[partner.has_email && "email", partner.has_phone && "phone"].filter(Boolean).join(" and ")} on
          file. Set Outreach Gate to “Ready to pitch” in Airtable to show them.
        </div>
      )}
    </div>
  );
};

const DiscoveryTradePartners = () => {
  const [status, setStatus] = useState("all");
  const [type, setType] = useState(TYPE_ALL);
  const [state, setState] = useState({ loading: true, items: [], counts: {} });

  useEffect(() => {
    let mounted = true;
    setState((s) => ({ ...s, loading: true }));
    api
      .discoveryTradePartners(status)
      .then(
        (r) =>
          mounted &&
          setState({ loading: false, items: r?.items || [], counts: r?.status_counts || {} }),
      )
      .catch(() => mounted && setState({ loading: false, items: [], counts: {} }));
    return () => {
      mounted = false;
    };
  }, [status]);

  const types = useMemo(() => {
    const seen = new Set(state.items.map((i) => i.partner_type).filter(Boolean));
    return [TYPE_ALL, ...Array.from(seen).sort()];
  }, [state.items]);

  const shown = useMemo(
    () => (type === TYPE_ALL ? state.items : state.items.filter((i) => i.partner_type === type)),
    [state.items, type],
  );

  return (
    <div className="px-4 lg:px-8 py-6" data-testid="discovery-trade-partners-page">
      <Link
        to="/"
        className="inline-flex items-center gap-1 text-[12px] text-[var(--bh-ink-mute)] hover:text-[var(--bh-ink)] mb-4"
      >
        <ArrowLeft size={13} /> Home
      </Link>

      <DiscoveryNav />

      <div className="mono text-[10px] uppercase tracking-widest text-[var(--bh-brass)]">
        Discovery · Trade Partners
      </div>
      <h1 className="mt-1 font-display text-[28px] font-bold text-[var(--bh-ink)] tracking-tight">
        Businesses that hire finish subs
      </h1>
      <p className="mt-1 text-[13px] text-[var(--bh-ink-3)] max-w-3xl">
        Remodelers, designers, architects and showrooms around New Orleans, best fit first, each
        with the person who decides. Nobody here gets contacted until you set their Outreach Gate to
        “Ready to pitch”, and even then the buttons only open a draft on your phone.
      </p>

      <div className="mt-5 flex items-center justify-between gap-3 flex-wrap">
        <div className="flex items-center gap-1.5 flex-wrap" data-testid="discovery-trade-partners-tabs">
          {STATUS_TABS.map((tab) => {
            const n = state.counts?.[tab.key] ?? 0;
            const active = status === tab.key;
            return (
              <button
                key={tab.key}
                type="button"
                onClick={() => setStatus(tab.key)}
                data-testid={`discovery-trade-partners-tab-${tab.key}`}
                className="inline-flex items-center gap-1.5 h-8 px-2.5 rounded-md text-[11.5px] font-medium border transition-colors"
                style={{
                  background: active ? "var(--bh-brass)" : "var(--bh-surface)",
                  color: active ? "var(--bh-surface)" : "var(--bh-ink-2)",
                  borderColor: active ? "var(--bh-brass)" : "var(--bh-hair-strong)",
                }}
              >
                {tab.label} <span className="tabular-nums opacity-70">{n}</span>
              </button>
            );
          })}
        </div>
        <select
          value={type}
          onChange={(e) => setType(e.target.value)}
          data-testid="discovery-trade-partners-type"
          className="h-8 px-2 rounded-md text-[11.5px] border bg-[var(--bh-surface)] text-[var(--bh-ink-2)] border-[var(--bh-hair-strong)]"
        >
          {types.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </select>
      </div>

      {state.loading ? (
        <div className="mt-6 text-[13px] text-[var(--bh-ink-3)]">Loading trade partners…</div>
      ) : shown.length === 0 ? (
        <div
          className="mt-6 bh-surface rounded-md p-6 text-[13px] text-[var(--bh-ink-3)] text-center"
          data-testid="discovery-trade-partners-empty"
        >
          No trade partners here yet.
        </div>
      ) : (
        <div className="mt-5 space-y-3">
          {shown.map((p) => (
            <Row key={p.id} partner={p} />
          ))}
        </div>
      )}
    </div>
  );
};

export default DiscoveryTradePartners;
