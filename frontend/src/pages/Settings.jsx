import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import TopHeader from "@/components/TopHeader";
import PlaybookEditor from "@/components/PlaybookEditor";
import { api } from "@/lib/api";
import { LOCK_EVENT, authHeaders, clearPassword } from "@/lib/password";
import { Database, Zap, ShieldCheck, Radio, RefreshCw, Command, BookMarked, Mail, Save, Phone, Tags } from "lucide-react";
import { SOURCES } from "@/lib/constants";
import { sourceLabel } from "@/lib/formatters";
import { toast } from "sonner";
import { fetchUserSettings, saveUserSettings } from "@/hooks/useUserSettings";

/**
 * Sender identity block — Ryan can point mailto: drafts at whichever email
 * address he wants to appear as the sender. This is a display-only value
 * (mailto: cannot force a specific From account on iPhone / Mac Mail), but
 * having the right address visible in the composed body keeps him from
 * hitting Send on the wrong account.
 */
const SenderIdentitySection = () => {
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [phone, setPhone] = useState("");
  const [mailingAddress, setMailingAddress] = useState("");
  const [recentArea, setRecentArea] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    fetchUserSettings().then((s) => {
      if (!s) return;
      setEmail(s.sender_email || "");
      setName(s.sender_name || "");
      setPhone(s.sender_phone || "");
      setMailingAddress(s.sender_mailing_address || "");
      setRecentArea(s.recent_job_area || "");
      setLoaded(true);
    });
  }, []);

  const save = async () => {
    const trimmed = email.trim();
    if (trimmed && (!trimmed.includes("@") || !trimmed.split("@")[1]?.includes("."))) {
      toast.error("That doesn't look like an email address");
      return;
    }
    setSaving(true);
    try {
      await saveUserSettings({
        sender_email: trimmed,
        sender_name: name.trim(),
        sender_phone: phone.trim(),
        sender_mailing_address: mailingAddress.trim(),
        recent_job_area: recentArea.trim(),
      });
      toast.success("Sender identity saved");
    } catch (err) {
      const msg = err?.response?.data?.detail || "Save failed";
      toast.error(msg);
    } finally {
      setSaving(false);
    }
  };

  return (
    <section data-testid="section-sender-identity">
      <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-3 inline-flex items-center gap-1.5">
        <Mail size={11} /> Your sender identity
      </div>
      <div className="bh-surface rounded p-5 space-y-4">
        <p className="text-sm text-neutral-400 leading-relaxed">
          Every email draft is signed with this name, phone, and email so
          recipients always see the same contact info from The Shirtless
          Handyman. Change it here if you ever need a different one.
        </p>
        <p className="text-[12px] text-neutral-500 leading-relaxed">
          Note: iPhone and Mac Mail always send from whichever account is set
          as default on your device, and text messages always come from your
          iPhone&rsquo;s own number. GEAUXleads cannot pick either one — this
          value just makes sure the right info appears inside the draft
          before you press Send.
        </p>
        <div className="grid sm:grid-cols-3 gap-3">
          <div>
            <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-1">
              Your name
            </div>
            <input
              value={name}
              onChange={(e) => setName(e.target.value)}
              data-testid="settings-sender-name"
              placeholder="Ryan Mena"
              disabled={!loaded}
              className="w-full bg-transparent border bh-hairline rounded h-10 px-3 text-sm text-[var(--bh-ink)] focus:border-[var(--bh-brass)]/60 outline-none disabled:opacity-50"
            />
          </div>
          <div>
            <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-1">
              Sender email
            </div>
            <input
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              data-testid="settings-sender-email"
              placeholder="ryanmena@theshirtlesshandyman.com"
              disabled={!loaded}
              type="email"
              className="w-full bg-transparent border bh-hairline rounded h-10 px-3 text-sm text-[var(--bh-ink)] focus:border-[var(--bh-brass)]/60 outline-none disabled:opacity-50"
            />
          </div>
          <div>
            <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-1">
              Sender phone
            </div>
            <input
              value={phone}
              onChange={(e) => setPhone(e.target.value)}
              data-testid="settings-sender-phone"
              placeholder="(504) 264-4919"
              disabled={!loaded}
              type="tel"
              className="w-full bg-transparent border bh-hairline rounded h-10 px-3 text-sm text-[var(--bh-ink)] focus:border-[var(--bh-brass)]/60 outline-none disabled:opacity-50"
            />
          </div>
        </div>
        <div>
          <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-1">
            Return mailing address
          </div>
          <textarea
            value={mailingAddress}
            onChange={(e) => setMailingAddress(e.target.value)}
            data-testid="settings-sender-mailing-address"
            placeholder={"The Shirtless Handyman\n1234 Magazine St\nNew Orleans, LA 70115"}
            disabled={!loaded}
            rows={3}
            className="w-full bg-transparent border bh-hairline rounded p-3 text-sm text-[var(--bh-ink)] focus:border-[var(--bh-brass)]/60 outline-none disabled:opacity-50 font-body leading-snug resize-none"
          />
          <p className="text-[11px] text-neutral-500 mt-1.5 leading-snug">
            Printed on landlord letters as the return address block. One line
            per address line. Leave blank to fall back to &ldquo;The Shirtless
            Handyman · New Orleans, LA&rdquo;.
          </p>
        </div>
        <div>
          <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-1">
            Where was your last finished shower?
          </div>
          <input
            value={recentArea}
            onChange={(e) => setRecentArea(e.target.value)}
            data-testid="settings-recent-job-area"
            placeholder="Metairie"
            disabled={!loaded}
            className="w-full bg-transparent border bh-hairline rounded h-10 px-3 text-sm text-[var(--bh-ink)] focus:border-[var(--bh-brass)]/60 outline-none disabled:opacity-50"
          />
          <p className="text-[11px] text-neutral-500 mt-1.5 leading-snug">
            Follow-up drafts say &ldquo;Finished a seamless microcement shower in
            this area last week.&rdquo; Leave it blank when there isn&rsquo;t a
            recent one and the draft won&rsquo;t claim one.
          </p>
        </div>
        <div className="flex items-center justify-end">
          <button
            onClick={save}
            disabled={!loaded || saving}
            data-testid="settings-sender-save"
            className="text-[13px] h-9 px-4 rounded-md font-medium inline-flex items-center gap-1.5 disabled:opacity-50"
            style={{
              background: "var(--bh-brass)",
              color: "var(--bh-surface)",
            }}
          >
            <Save size={13} />
            {saving ? "Saving…" : "Save sender identity"}
          </button>
        </div>
      </div>
    </section>
  );
};

/**
 * Daily outreach target — how many leads Ryan wants to contact per day.
 * Drives the "Today's outreach" queue on Home and the morning prep job.
 * Needs the settings store (Mongo) attached to persist; otherwise the app
 * runs on the default of 10 and the input saves nothing.
 */
const DailyOutreachSection = () => {
  const [target, setTarget] = useState("10");
  const [persisted, setPersisted] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    api.getUserSettings().then((r) => {
      const s = r?.settings || {};
      if (s.daily_outreach_target != null) setTarget(String(s.daily_outreach_target));
      setPersisted(r?.persisted !== false);
      setLoaded(true);
    }).catch(() => setLoaded(true));
  }, []);

  const save = async () => {
    const n = parseInt(target, 10);
    if (!Number.isFinite(n) || n < 1 || n > 50) {
      toast.error("Pick a number between 1 and 50");
      return;
    }
    setSaving(true);
    try {
      await saveUserSettings({ daily_outreach_target: n });
      toast.success("Daily outreach target saved");
    } catch (err) {
      const msg = err?.response?.data?.detail || "Save failed";
      toast.error(msg);
    } finally {
      setSaving(false);
    }
  };

  return (
    <section data-testid="section-daily-outreach">
      <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-3 inline-flex items-center gap-1.5">
        <Phone size={11} /> Daily outreach
      </div>
      <div className="bh-surface rounded p-5 space-y-3">
        <p className="text-[13px] text-[var(--bh-ink-2)]">
          How many leads you want to contact each day. Every morning the app lines
          up that many ready-to-contact leads on Home and makes sure each one has
          a message written.
        </p>
        <div className="flex items-center gap-3">
          <input
            type="number"
            min={1}
            max={50}
            value={target}
            onChange={(e) => setTarget(e.target.value)}
            disabled={!loaded}
            data-testid="settings-daily-outreach-target"
            className="bh-input w-24"
          />
          <span className="text-[13px] text-[var(--bh-ink-mute)]">leads per day</span>
          <button
            type="button"
            onClick={save}
            disabled={saving || !loaded}
            data-testid="settings-daily-outreach-save"
            className="btn-gold inline-flex items-center gap-2 disabled:opacity-60 disabled:cursor-not-allowed"
          >
            {saving ? <RefreshCw size={13} className="animate-spin" /> : <Save size={13} />}
            {saving ? "Saving…" : "Save"}
          </button>
        </div>
        {!persisted && (
          <p className="text-[12px] text-amber-300/90" data-testid="settings-store-unavailable">
            Settings store isn&apos;t connected right now, so this won&apos;t stick yet —
            the app is running on 10 a day until it is.
          </p>
        )}
      </div>
    </section>
  );
};

/**
 * AI call pause — how long the AI closer waits after the caller stops talking
 * before it answers. Twilio takes "auto" (answers at the first pause, fastest)
 * or whole seconds. Read once when a call starts, so a change applies to the
 * next call with no redeploy.
 */
const SPEECH_WAIT_CHOICES = [
  { value: "auto", label: "Auto (fastest)" },
  { value: "1", label: "1 second" },
  { value: "2", label: "2 seconds" },
  { value: "3", label: "3 seconds" },
  { value: "4", label: "4 seconds" },
  { value: "5", label: "5 seconds" },
];

const VOICE_ENGINE_CHOICES = [
  { value: "relay", label: "ConversationRelay (fast, natural voice)" },
  { value: "classic", label: "Classic Gather (old)" },
];

const AiCallPauseSection = () => {
  const [wait, setWait] = useState("auto");
  const [current, setCurrent] = useState("auto");
  const [engine, setEngine] = useState("relay");
  const [currentEngine, setCurrentEngine] = useState("relay");
  const [persisted, setPersisted] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    api.getUserSettings().then((r) => {
      const v = String(r?.settings?.ai_call_speech_wait || "auto");
      setWait(v);
      setCurrent(v);
      const e = r?.settings?.ai_call_voice_engine === "classic" ? "classic" : "relay";
      setEngine(e);
      setCurrentEngine(e);
      setPersisted(r?.persisted !== false);
      setLoaded(true);
    }).catch(() => setLoaded(true));
  }, []);

  const engineLabel = (v) => (VOICE_ENGINE_CHOICES.find((c) => c.value === v) || VOICE_ENGINE_CHOICES[0]).label;
  const label = (v) => (SPEECH_WAIT_CHOICES.find((c) => c.value === v) || SPEECH_WAIT_CHOICES[0]).label;

  const save = async () => {
    setSaving(true);
    try {
      const saved = await saveUserSettings({ ai_call_speech_wait: wait, ai_call_voice_engine: engine });
      const v = String(saved?.ai_call_speech_wait || wait);
      setCurrent(v);
      setCurrentEngine(saved?.ai_call_voice_engine === "classic" ? "classic" : engine);
      toast.success("AI call settings saved. They apply to the next call.");
    } catch (err) {
      toast.error(err?.response?.data?.detail || "Save failed");
    } finally {
      setSaving(false);
    }
  };

  return (
    <section data-testid="section-ai-call-pause">
      <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-3 inline-flex items-center gap-1.5">
        <Phone size={11} /> AI call voice &amp; pause
      </div>
      <div className="bh-surface rounded p-5 space-y-3">
        <p className="text-[13px] text-[var(--bh-ink-2)]">
          How long the AI closer waits after the caller stops talking before it answers.
          Auto answers at the first pause, which is the quickest. A longer wait lets people
          finish a thought but adds that many seconds before every reply. It applies to the
          next call. The pause applies to Classic Gather only; ConversationRelay detects the
          end of each sentence itself.
        </p>
        <div className="flex items-center gap-3 flex-wrap">
          <label className="text-[12px] text-[var(--bh-ink-mute)]" htmlFor="settings-ai-call-engine">Voice engine</label>
          <select
            id="settings-ai-call-engine"
            value={engine}
            onChange={(e) => setEngine(e.target.value)}
            disabled={!loaded}
            data-testid="settings-ai-call-engine"
            className="bh-input w-72"
          >
            {VOICE_ENGINE_CHOICES.map((c) => (
              <option key={c.value} value={c.value}>{c.label}</option>
            ))}
          </select>
          <span className="text-[12px] text-[var(--bh-ink-mute)]" data-testid="settings-ai-call-engine-current">
            Current: {engineLabel(currentEngine)}
          </span>
        </div>
        <div className="flex items-center gap-3 flex-wrap">
          <label className="text-[12px] text-[var(--bh-ink-mute)]">Pause</label>
          <select
            value={wait}
            onChange={(e) => setWait(e.target.value)}
            disabled={!loaded}
            data-testid="settings-ai-call-pause"
            className="bh-input w-44"
          >
            {SPEECH_WAIT_CHOICES.map((c) => (
              <option key={c.value} value={c.value}>{c.label}</option>
            ))}
          </select>
          <button
            type="button"
            onClick={save}
            disabled={saving || !loaded || (wait === current && engine === currentEngine)}
            data-testid="settings-ai-call-pause-save"
            className="btn-gold inline-flex items-center gap-2 disabled:opacity-60 disabled:cursor-not-allowed"
          >
            {saving ? <RefreshCw size={13} className="animate-spin" /> : <Save size={13} />}
            {saving ? "Saving…" : "Save"}
          </button>
          <span className="text-[12px] text-[var(--bh-ink-mute)]" data-testid="settings-ai-call-pause-current">
            Current: {label(current)}
          </span>
        </div>
        {!persisted && (
          <p className="text-[12px] text-amber-300/90">
            Settings store isn&apos;t connected right now, so this won&apos;t stick yet.
            Calls run on Auto until it is.
          </p>
        )}
      </div>
    </section>
  );
};

const Row = ({ icon: Icon, title, subtitle, right }) => (
  <div className="bh-surface rounded p-4 flex items-center gap-4">
    <div className="w-10 h-10 rounded bh-surface-2 flex items-center justify-center">
      <Icon size={16} className="text-amber-400" />
    </div>
    <div className="flex-1">
      <div className="font-medium text-neutral-100">{title}</div>
      <div className="text-xs text-neutral-500 mt-0.5">{subtitle}</div>
    </div>
    {right}
  </div>
);

const Pill = ({ tone, children, ...rest }) => (
  <span
    {...rest}
    className={
      "mono text-[10px] uppercase tracking-widest px-2 py-1 rounded border " +
      (tone === "on"
        ? "bg-emerald-500/10 text-emerald-400 border-emerald-500/25"
        : tone === "warn"
          ? "bg-amber-500/10 text-amber-300 border-amber-500/25"
          : "bg-neutral-500/10 text-neutral-400 border-neutral-500/25")
    }
  >
    {children}
  </span>
);

const Settings = () => {
  const [cfg, setCfg] = useState(null);
  const [schema, setSchema] = useState(null);
  const [reloading, setReloading] = useState(false);

  const load = () => {
    api.config().then(setCfg);
    api.schema().then(setSchema).catch(() => setSchema(null));
  };

  useEffect(() => {
    load();
  }, []);

  const reload = async () => {
    setReloading(true);
    try {
      const res = await fetch(`${process.env.REACT_APP_BACKEND_URL}/api/admin/reload`, {
        method: "POST",
        headers: authHeaders(),
      });
      const data = await res.json();
      toast.success(`Backend reloaded — now on ${data.backend}`);
      load();
    } catch {
      toast.error("Reload failed");
    } finally {
      setReloading(false);
    }
  };

  const isLive = cfg?.backend === "airtable";
  const tone = isLive ? "on" : cfg?.airtable_configured ? "warn" : "off";
  const label = isLive
    ? "Live"
    : cfg?.airtable_configured
      ? "Configured · not enabled"
      : "Sample";

  const mapped = schema?.mapped_fields || [];
  const unmapped = schema?.unmapped_expected || [];
  const editable = schema?.editable_allowlist || [];

  return (
    <>
      <TopHeader pageTitle="Settings" subtitle="Configure your account preferences" />
      <div className="px-4 lg:px-8 py-6 space-y-6 max-w-5xl">
        <Link className="underline" to="/settings/intake-availability">Manage walkthrough availability</Link>
        <section>
          <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-3">
            Data sources
          </div>
          <div className="flex items-baseline justify-end mb-3">
            <button
              type="button"
              onClick={() => {
                clearPassword();
                window.dispatchEvent(new CustomEvent(LOCK_EVENT, { detail: { code: "unauthorized" } }));
              }}
              data-testid="settings-sign-out"
              className="mono text-[10px] uppercase tracking-widest text-[var(--bh-ink-3)] hover:text-[var(--bh-ink)] mr-4"
            >
              Sign out of this phone
            </button>
            <button
              onClick={reload}
              disabled={reloading}
              data-testid="settings-reload"
              className="mono text-[10px] uppercase tracking-widest text-amber-400 hover:text-amber-300 inline-flex items-center gap-1.5 disabled:opacity-50"
            >
              <RefreshCw size={11} className={reloading ? "animate-spin" : ""} />
              Reload service
            </button>
          </div>
          <div className="space-y-2">
            <Row
              icon={Database}
              title="Airtable"
              subtitle={
                isLive
                  ? `Connected · reading from base ${schema?.base_id?.slice(0, 8) ?? ""}… / ${schema?.table_name ?? ""}`
                  : cfg?.airtable_configured
                    ? "Credentials present but AIRTABLE_ENABLED is not true"
                    : "Not activated. GEAUXleads is running on sample data."
              }
              right={<Pill tone={tone} data-testid="airtable-pill">{label}</Pill>}
            />
            <Row
              icon={Radio}
              title="New Orleans Permits"
              subtitle="Primary discovery source · daily refresh via Make.com"
              right={<Pill tone="on">Live</Pill>}
            />
            <Row
              icon={Tags}
              title="Lead sources"
              subtitle={
                <span data-testid="settings-lead-sources">
                  Recognized values of the Airtable Leads &ldquo;Source&rdquo; field:{" "}
                  {SOURCES.map(sourceLabel).join(" · ")}
                </span>
              }
              right={<Pill tone="on">{SOURCES.length} sources</Pill>}
            />
            <Row
              icon={Zap}
              title="OpenAI Analysis"
              subtitle="Prioritization, evidence summary, next best action"
              right={<Pill tone="on">Active</Pill>}
            />
            <Row
              icon={Command}
              title="Command Palette"
              subtitle="Press ⌘K (Ctrl+K on Windows) anywhere to jump between opportunities and pages"
              right={<Pill tone="on">⌘K</Pill>}
            />
          </div>
        </section>

        <section>
          <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-3">
            How GEAUXleads connects to Airtable
          </div>
          <div className="bh-surface rounded p-5 space-y-3">
            <p className="text-sm text-neutral-400 leading-relaxed">
              GEAUXleads reads opportunities from Airtable through a server-side
              data layer — no keys are ever shipped to the browser. To activate
              the live connection, set the following environment variables on
              the backend and click <span className="text-amber-300">Reload service</span>.
            </p>
            <div className="bh-surface-2 rounded p-4 mono text-xs text-neutral-300 space-y-1">
              <div><span className="text-amber-300">AIRTABLE_API_KEY</span>=your-personal-access-token</div>
              <div><span className="text-amber-300">AIRTABLE_BASE_ID</span>=appXXXXXXXXXXXXXX</div>
              <div><span className="text-amber-300">AIRTABLE_OPPORTUNITIES_TABLE</span>=Opportunities</div>
              <div><span className="text-amber-300">AIRTABLE_ENABLED</span>=true</div>
            </div>
            <p className="text-xs text-neutral-500 leading-relaxed flex items-start gap-2">
              <ShieldCheck size={12} className="text-emerald-400 mt-0.5" />
              Required token scopes: <span className="mono">data.records:read</span>, <span className="mono">data.records:write</span>, <span className="mono">schema.bases:read</span>. Writes are strictly limited to Status, Ryan&rsquo;s Decision, Next Follow Up, and Outcome.
            </p>
          </div>
        </section>

        {isLive && schema && (
          <section data-testid="section-schema">
            <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-3">
              Live Airtable schema
            </div>
            <div className="bh-surface rounded p-5">
              <div className="grid md:grid-cols-3 gap-4 mb-4">
                <div>
                  <div className="mono text-[10px] uppercase tracking-widest text-neutral-500">
                    Fields mapped
                  </div>
                  <div className="font-display text-3xl font-bold text-neutral-100 tabular-nums">
                    {mapped.length}
                  </div>
                </div>
                <div>
                  <div className="mono text-[10px] uppercase tracking-widest text-neutral-500">
                    Expected but not in base
                  </div>
                  <div className="font-display text-3xl font-bold text-amber-300 tabular-nums">
                    {unmapped.length}
                  </div>
                </div>
                <div>
                  <div className="mono text-[10px] uppercase tracking-widest text-neutral-500">
                    Editable (write allowlist)
                  </div>
                  <div className="font-display text-3xl font-bold text-emerald-400 tabular-nums">
                    {editable.length}
                  </div>
                </div>
              </div>

              <div className="border-t bh-hairline pt-4">
                <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-2">
                  Mapping
                </div>
                <div className="grid md:grid-cols-2 gap-x-6 gap-y-1 text-[13px]">
                  {mapped.map((m) => (
                    <div key={m.airtable} className="flex items-center gap-2">
                      <span className="mono text-neutral-100 truncate">{m.airtable}</span>
                      <span className="text-neutral-600">→</span>
                      <span className="mono text-neutral-500 truncate">{m.internal}</span>
                      {m.readonly && (
                        <span className="mono text-[9px] uppercase tracking-widest text-amber-400 ml-auto">
                          read-only
                        </span>
                      )}
                    </div>
                  ))}
                </div>
              </div>

              {unmapped.length > 0 && (
                <div className="border-t bh-hairline pt-4 mt-4">
                  <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-2">
                    Expected fields not found in base
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {unmapped.map((u) => (
                      <span key={u} className="mono text-[11px] px-2 py-0.5 rounded border bh-hairline text-amber-300">
                        {u}
                      </span>
                    ))}
                  </div>
                  <div className="text-xs text-neutral-500 mt-2 leading-relaxed">
                    These fields exist in GEAUXleads&rsquo;s spec but weren&rsquo;t present in your Airtable schema. Add them to the base to enable those UI sections, or ignore.
                  </div>
                </div>
              )}
            </div>
          </section>
        )}

        <SenderIdentitySection />

        <DailyOutreachSection />

        <AiCallPauseSection />

        <section data-testid="section-playbooks">
          <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-3 inline-flex items-center gap-1.5">
            <BookMarked size={11} /> Message playbooks
          </div>
          <PlaybookEditor />
        </section>

        <section>
          <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-3">
            Your account
          </div>
          <div className="bh-surface rounded p-5 space-y-4">
            <div>
              <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-1">
                Account name
              </div>
              <input
                defaultValue="Ryan C."
                data-testid="settings-name"
                className="w-full bg-transparent border bh-hairline rounded h-9 px-3 text-sm text-neutral-100 focus:border-amber-500/50 outline-none"
              />
            </div>
            <div>
              <div className="mono text-[10px] uppercase tracking-widest text-neutral-500 mb-1">
                Primary market
              </div>
              <input
                defaultValue="New Orleans, LA"
                data-testid="settings-market"
                className="w-full bg-transparent border bh-hairline rounded h-9 px-3 text-sm text-neutral-100 focus:border-amber-500/50 outline-none"
              />
            </div>
          </div>
        </section>
      </div>
    </>
  );
};

export default Settings;
