import { useCallback, useEffect, useState } from "react";
import TopHeader from "@/components/TopHeader";
import { api } from "@/lib/api";
import { quoteDate, quoteMoney } from "@/lib/quoteFormat";

const input = "block w-full rounded border border-[var(--bh-hair-strong)] bg-white px-3 py-2 text-black";
const button = "rounded border border-[var(--bh-hair-strong)] px-3 py-2 font-semibold disabled:opacity-50";
const primary = button + " bg-black text-white";
const panel = "bh-surface rounded-lg border bh-hairline p-4 space-y-3";
const field = "block text-sm font-semibold";
const blank = () => ({
  lead_id: "", address: "", job_type: "", areas: [{ name: "", sqft: "" }],
  finish: "", add_ons: [], complexity: "", notes: "", add_on_notes: "", complexity_notes: "",
  checked_stable: false, proposed_total: "", materials_cost: "",
});
const emptyPayment = (amount) => ({ amount, method: "Venmo", reference: "" });
const errMessage = (err) => typeof err.response?.data?.detail === "string" ? err.response.data.detail : "The quote request failed.";

function PrivatePhoto({ url, index }) {
  const [src, setSrc] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    let object = "";
    api.quotePhoto(url, abort.signal).then((blob) => {
      if (!abort.signal.aborted) {
        object = URL.createObjectURL(blob);
        setSrc(object);
      }
    }).catch(() => {});
    return () => {
      abort.abort();
      if (object) URL.revokeObjectURL(object);
    };
  }, [url]);
  return src ? <img className="max-h-56 w-full rounded object-contain" src={src} alt={"Project photo " + (index + 1)} /> : null;
}

function Estimate({ estimate }) {
  return (
    <section className={panel}>
      <h2 className="text-lg font-bold">Estimate and margin floor</h2>
      <dl className="space-y-1">
        {estimate.lines.map((line, i) => (
          <div className="flex justify-between gap-4" key={i}>
            <dt>{line.label}{line.sqft ? " · " + line.sqft + " billable sq ft" : ""}{line.floor != null ? " · floor " + quoteMoney(line.floor) : ""}</dt>
            <dd>{quoteMoney(line.amount)}</dd>
          </div>
        ))}
        <div className="flex justify-between font-bold"><dt>Quote total</dt><dd>{quoteMoney(estimate.total)}</dd></div>
        <div className="flex justify-between"><dt>Required floor</dt><dd>{quoteMoney(Math.max(estimate.floor, estimate.minimum))}</dd></div>
        <div className="flex justify-between"><dt>Deposit to start and buy materials</dt><dd>{quoteMoney(estimate.deposit)}</dd></div>
        <div className="flex justify-between"><dt>Balance at completion</dt><dd>{quoteMoney(estimate.balance)}</dd></div>
      </dl>
      {estimate.floor_issues.length > 0 ? (
        <ul role="alert" className="list-disc pl-5 text-red-800">
          {estimate.floor_issues.map((message) => <li key={message}>{message}</li>)}
        </ul>
      ) : <p>Meets the configured floor.</p>}
      {estimate.deposit == null && <p>Set the deposit percentage in the private rate card before sending.</p>}
    </section>
  );
}

export default function Quotes() {
  const [options, setOptions] = useState({ jobs: [], add_ons: [], complexity: [] });
  const [list, setList] = useState([]);
  const [search, setSearch] = useState("");
  const [leads, setLeads] = useState([]);
  const [lead, setLead] = useState(null);
  const [form, setForm] = useState(blank);
  const [quote, setQuote] = useState(null);
  const [estimate, setEstimate] = useState(null);
  const [dirty, setDirty] = useState(false);
  const [override, setOverride] = useState(false);
  const [reason, setReason] = useState("");
  const [payment, setPayment] = useState(() => emptyPayment(""));
  const [error, setError] = useState("");
  const [configError, setConfigError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);

  const loadList = useCallback(() => api.listQuotes().then((result) => setList(result.quotes)), []);
  useEffect(() => {
    api.quoteOptions().then(setOptions).catch((err) => setConfigError(errMessage(err)));
    loadList().catch((err) => setError(errMessage(err)));
  }, [loadList]);

  useEffect(() => {
    let active = true;
    const timeout = setTimeout(() => {
      api.listOpportunities(search.trim() ? { q: search.trim() } : {}).then((rows) => {
        if (active) setLeads(rows.slice(0, 30));
      }).catch((err) => { if (active) setError(errMessage(err)); });
    }, 250);
    return () => { active = false; clearTimeout(timeout); };
  }, [search]);

  const execute = async (action) => {
    setBusy(true);
    setError("");
    setMessage("");
    try {
      await action();
    } catch (err) {
      setError(errMessage(err));
    } finally {
      setBusy(false);
    }
  };

  const reset = () => {
    setLead(null);
    setQuote(null);
    setEstimate(null);
    setForm(blank());
    setDirty(false);
    setOverride(false);
    setReason("");
    setError("");
    setMessage("");
  };

  const loadRecord = (row) => {
    setQuote(row);
    setLead({ ...row.customer, id: row.lead_id, photos: row.photos });
    setForm(row.inputs);
    setEstimate(row.estimate);
    setDirty(false);
    setOverride(false);
    setReason("");
    setPayment(emptyPayment(row.estimate.deposit == null ? "" : (row.estimate.deposit / 100).toFixed(2)));
  };

  const pick = (id) => execute(async () => {
    const match = await api.quoteLead(id);
    setLead(match);
    setForm({ ...blank(), lead_id: match.id, address: match.address });
    setEstimate(null);
    setDirty(true);
  });

  const change = (update) => {
    setForm((current) => ({ ...current, ...update }));
    setDirty(true);
    setEstimate(null);
    setOverride(false);
    setReason("");
  };
  const text = (key) => (e) => change({ [key]: e.target.value });
  const updateArea = (i, values) => change({ areas: form.areas.map((area, j) => i === j ? { ...area, ...values } : area) });
  const payload = () => ({ ...form, materials_cost: form.materials_cost || null, proposed_total: form.proposed_total || null });
  const calculate = (event) => {
    event.preventDefault();
    execute(async () => setEstimate(await api.estimateQuote(payload())));
  };
  const save = () => execute(async () => {
    loadRecord(await api.saveQuote(quote?.id, payload()));
    setMessage("Draft saved.");
    await loadList();
  });
  const send = (event) => {
    event.preventDefault();
    execute(async () => {
      loadRecord(await api.sendQuote(quote.id, { version_hash: quote.version_hash, override, reason }));
      setMessage("Private quote link sent.");
      await loadList();
    });
  };
  const deposit = (event) => {
    event.preventDefault();
    execute(async () => {
      loadRecord(await api.confirmQuoteDeposit(quote.id, payment));
      setMessage("Deposit receipt recorded. Check delivery results below.");
      await loadList();
    });
  };

  const editable = !quote || quote.status === "draft";
  const needsOverride = !dirty && quote?.status === "draft" && Boolean(quote.estimate.floor_issues.length);

  return (
    <>
      <TopHeader pageTitle="Quotes" subtitle="Build a post-walkthrough quote and confirm deposits by hand." />
      <div className="mx-auto max-w-6xl space-y-4 px-4 py-6 lg:px-8">
        {configError && <p role="alert">{configError}</p>}
        {error && <p className="text-red-800" role="alert">{error}</p>}
        {message && <p role="status">{message}</p>}
        <div className="grid gap-4 lg:grid-cols-[minmax(14rem,1fr)_2fr]">
          <aside className={panel + " self-start"}>
            <div className="flex justify-between gap-2">
              <h2 className="text-lg font-bold">Saved quotes</h2>
              <button className={button} disabled={busy} type="button" onClick={reset}>New quote</button>
            </div>
            {!list.length && <p>No saved quotes.</p>}
            <ul className="space-y-2">
              {list.map((row) => (
                <li key={row.id}>
                  <button type="button" className={button + " w-full text-left"} aria-current={quote?.id === row.id ? "true" : undefined}
                    disabled={busy} onClick={() => execute(async () => loadRecord(await api.getQuote(row.id)))}>
                    {row.customer} · {row.status}<br /><small>{row.number} · {quoteMoney(row.total)}</small>
                  </button>
                </li>
              ))}
            </ul>
          </aside>
          <div className="space-y-4">
            {!quote && (
              <section className={panel}>
                <h2 className="text-lg font-bold">Pick a lead</h2>
                <label className={field}>Search leads<input className={input} value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Name or address" /></label>
                <label className={field}>Lead
                  <select className={input} value={lead?.id || ""} onChange={(e) => { if (e.target.value) pick(e.target.value); }} disabled={busy}>
                    <option value="" disabled>Select lead</option>
                    {lead && !leads.some((row) => row.id === lead.id) && <option value={lead.id}>{lead.name}</option>}
                    {leads.map((row) => <option key={row.id} value={row.id}>{row.decision_maker || row.name} — {row.project_address || row.city || row.id}</option>)}
                  </select>
                </label>
              </section>
            )}
            {lead && (
              <section className={panel}>
                <h2 className="text-lg font-bold">{lead.name}{quote ? " · " + quote.status : ""}</h2>
                <p>{lead.phone || "No phone on file"}</p>
                {quote && <p>{quote.number} · valid through {quoteDate(quote.valid_through)} · {quote.versions} version(s)</p>}
                <p>Customer photos</p>
                {lead.photos.length ? (
                  <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                    {lead.photos.map((url, i) => <PrivatePhoto key={url} url={url} index={i} />)}
                  </div>
                ) : <p className="text-sm">No intake or inbound photos were found.</p>}
              </section>
            )}
            {lead && editable && (
              <form className={panel} onSubmit={calculate}>
                <h2 className="text-lg font-bold">Walkthrough notes</h2>
                <div className="grid gap-3 sm:grid-cols-2">
                  <label className={field}>Job address<input className={input} required maxLength={250} value={form.address} onChange={text("address")} /></label>
                  <label className={field}>Job type
                    <select className={input} required value={form.job_type} onChange={text("job_type")}>
                      <option value="">Select job type</option>
                      {options.jobs.map((job) => <option key={job.id} value={job.id}>{job.name}</option>)}
                    </select>
                  </label>
                  <label className={field}>Finish<input className={input} maxLength={150} value={form.finish} onChange={text("finish")} /></label>
                  <label className={field}>Complexity
                    <select className={input} value={form.complexity} onChange={text("complexity")}>
                      <option value="">Standard (no modifier)</option>
                      {options.complexity.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
                    </select>
                  </label>
                </div>
                <fieldset className="space-y-2">
                  <legend className="font-bold">Areas</legend>
                  {form.areas.map((area, i) => (
                    <div key={i} className="grid grid-cols-[2fr_1fr_auto] items-end gap-2">
                      <label className={field}>Area<input className={input} required maxLength={80} value={area.name} onChange={(e) => updateArea(i, { name: e.target.value })} /></label>
                      <label className={field}>Sq ft<input className={input} type="number" required min="0.01" max="100000" step="0.01" value={area.sqft} onChange={(e) => updateArea(i, { sqft: e.target.value })} /></label>
                      <button className={button} type="button" disabled={form.areas.length < 2}
                        onClick={() => change({ areas: form.areas.filter((_, j) => j !== i) })}>Remove</button>
                    </div>
                  ))}
                  <button className={button} type="button" disabled={form.areas.length >= 20}
                    onClick={() => change({ areas: [...form.areas, { name: "", sqft: "" }] })}>Add area</button>
                </fieldset>
                <label className={field}>Scope narrative<textarea className={input} required rows={4} maxLength={2000} value={form.notes} onChange={text("notes")} /></label>
                <label className={field}><input type="checkbox" checked={form.checked_stable} onChange={(e) => change({ checked_stable: e.target.checked })} /> Substrate checked and stable</label>
                {options.add_ons.length > 0 && (
                  <fieldset className="space-y-1">
                    <legend className="font-bold">Priced add-ons</legend>
                    {options.add_ons.map((item) => (
                      <label key={item.id} className={field}>
                        <input type="checkbox" checked={form.add_ons.includes(item.id)}
                          onChange={(e) => change({ add_ons: e.target.checked ? [...form.add_ons, item.id] : form.add_ons.filter((id) => id !== item.id) })} /> {item.name}
                      </label>
                    ))}
                  </fieldset>
                )}
                <label className={field}>Unpriced add-on notes (internal)<input className={input} maxLength={500} value={form.add_on_notes} onChange={text("add_on_notes")} /></label>
                <label className={field}>Complexity notes (internal)<input className={input} maxLength={500} value={form.complexity_notes} onChange={text("complexity_notes")} /></label>
                <div className="grid gap-3 sm:grid-cols-2">
                  <label className={field}>Proposed total (optional)<input className={input} type="number" min="0.01" max="10000000" step="0.01" value={form.proposed_total ?? ""} onChange={text("proposed_total")} /></label>
                  <label className={field}>Materials cost (optional, internal)<input className={input} type="number" min="0.01" max="10000000" step="0.01" value={form.materials_cost ?? ""} onChange={text("materials_cost")} /></label>
                </div>
                <div className="flex flex-wrap gap-2">
                  <button type="submit" className={button} disabled={busy}>Compute estimate</button>
                  <button type="button" className={primary} onClick={save} disabled={busy || !estimate}>Save draft</button>
                </div>
              </form>
            )}
            {estimate && <Estimate estimate={estimate} />}
            {quote?.status === "draft" && !dirty && (
              <form className={panel} onSubmit={send}>
                {needsOverride && (
                  <>
                    <label className={field}><input type="checkbox" checked={override} onChange={(e) => setOverride(e.target.checked)} /> Override the margin floor (flagged and audited)</label>
                    <label className={field}>Override reason<textarea className={input} required maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} /></label>
                  </>
                )}
                <button type="submit" className={primary} disabled={busy || !quote.estimate.deposit || (needsOverride && (!override || !reason.trim()))}>Send private quote link by text</button>
              </form>
            )}
            {quote?.override?.used && <p role="status">Floor override: {quote.override.reason}</p>}
            {quote?.signature && <p>Signed by {quote.signature.name} on {new Date(quote.signature.at_utc).toLocaleString("en-US", { timeZone: "America/Chicago" })} CT.</p>}
            {quote?.status === "signed" && (
              <form className={panel} onSubmit={deposit}>
                <h2 className="text-lg font-bold">Confirm deposit received</h2>
                <p>Verify the payment yourself before confirming. This books the job and records it in Airtable.</p>
                <label className={field}>Amount received<input required className={input} type="number" min={quote.estimate.deposit / 100} max={quote.total / 100} step="0.01" value={payment.amount} onChange={(e) => setPayment({ ...payment, amount: e.target.value })} /></label>
                <label className={field}>Method<select className={input} value={payment.method} onChange={(e) => setPayment({ ...payment, method: e.target.value })}>
                  <option>Venmo</option><option>Cash App</option><option value="other">Other</option>
                </select></label>
                <label className={field}>Payment reference<input required className={input} maxLength={150} value={payment.reference} onChange={(e) => setPayment({ ...payment, reference: e.target.value })} /></label>
                <button type="submit" className={primary} disabled={busy}>Confirm deposit</button>
              </form>
            )}
            {quote && quote.status !== "draft" && (
              <section className={panel}>
                <h2 className="font-bold">Delivery</h2>
                {quote.payment && <p>Deposit received: {quoteMoney(quote.payment.amount)} via {quote.payment.method} · reference {quote.payment.reference}</p>}
                {quote.delivery.quote_sms && <p>Quote text: {quote.delivery.quote_sms}</p>}
                {quote.delivery.airtable && <p>Airtable: {quote.delivery.airtable}</p>}
                {quote.delivery.deposit_sms && <p>Confirmation text: {quote.delivery.deposit_sms}</p>}
                <button type="button" className={button} disabled={busy} onClick={() => execute(async () => loadRecord(await api.getQuote(quote.id)))}>Refresh quote</button>
              </section>
            )}
          </div>
        </div>
      </div>
    </>
  );
}
