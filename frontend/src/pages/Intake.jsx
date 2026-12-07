import { useCallback, useEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { intakeRequest } from "@/lib/publicIntake";
import "./Intake.css";

const projectTypes = ["Bathroom/tub-to-shower", "Microcement", "Venetian plaster", "Kitchen", "Repairs/handyman", "Other"];
const sizes = ["Small", "Medium", "Large", "Square feet"];
const timelines = ["ASAP", "1-3 months", "Just pricing out"];
const blank = { name: "", phone: "", project_type: "", description: "", size: "", sqft: "", location: "", timeline: "" };

function Choices({ label, choices, value, onChange }) {
  return (
    <label>{label}
      <select required value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">Choose one</option>
        {choices.map((choice) => <option key={choice}>{choice}</option>)}
      </select>
    </label>
  );
}

function Booking({ slots, selected, setSelected, optional, loading }) {
  if (loading) return <p role="status">Checking available times…</p>;
  return (
    <fieldset>
      <legend>Choose a time · New Orleans time</legend>
      {slots.length === 0 && <p>No times are open right now. Check back soon.</p>}
      {slots.length > 0 && (
        <select aria-label="Walkthrough time" value={selected} required={!optional} onChange={(e) => setSelected(e.target.value)}>
          <option value="">{optional ? "Send details without booking" : "Choose a time"}</option>
          {slots.map((slot) => <option key={slot.start} value={slot.start}>{slot.label}</option>)}
        </select>
      )}
    </fieldset>
  );
}

function Receipt({ submission }) {
  return (
    <>
      <h1>{submission.status}</h1>
      <p>{submission.booked_slot?.label || "Ryan has your project details."}</p>
      <p>If texts are available for your number, we’ll send a confirmation.</p>
      <div className="intake-links">
        {submission.calendar_url && <a href={submission.calendar_url} rel="noreferrer">Add to calendar</a>}
        <a href={submission.reschedule_url} rel="noreferrer">{submission.booked_slot ? "Reschedule" : "Book a walkthrough"}</a>
      </div>
    </>
  );
}

export default function Intake({ mode = "start" }) {
  const { token } = useParams();
  const [lead, setLead] = useState(null);
  const [answers, setAnswers] = useState(blank);
  const [photos, setPhotos] = useState([]);
  const [step, setStep] = useState(1);
  const [slots, setSlots] = useState([]);
  const [selected, setSelected] = useState("");
  const [receipt, setReceipt] = useState(null);
  const [waiting, setWaiting] = useState(true);
  const [slotsLoading, setSlotsLoading] = useState(false);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");
  const photoInput = useRef(null);

  const load = useCallback(async (signal) => {
    setWaiting(true);
    try {
      const data = await intakeRequest(token, "", { signal });
      setLead(data);
      setAnswers({ ...blank, name: data.name, phone: data.phone });
    } catch (err) {
      if (!signal?.aborted) setError(err.message);
    } finally {
      if (!signal?.aborted) setWaiting(false);
    }
  }, [token]);

  const refreshSlots = useCallback(async (signal) => {
    setSlotsLoading(true);
    try {
      const data = await intakeRequest(token, "/slots", { signal });
      setSlots(data.slots);
    } catch (err) {
      if (!signal?.aborted) {
        setSlots([]);
        setError(err.message);
      }
    } finally {
      if (!signal?.aborted) setSlotsLoading(false);
    }
  }, [token]);

  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal);
    return () => controller.abort();
  }, [load]);

  useEffect(() => {
    if (!lead || (mode !== "reschedule" && step !== 3) || receipt) return undefined;
    const controller = new AbortController();
    refreshSlots(controller.signal);
    return () => controller.abort();
  }, [lead, mode, step, receipt, refreshSlots]);

  const set = (key) => (value) => setAnswers((current) => ({ ...current, [key]: value }));
  const change = (key) => (e) => set(key)(e.target.value);
  const photoChange = (e) => {
    const files = Array.from(e.target.files);
    if (files.length > 8 || files.some((file) => file.size > 10 * 1024 * 1024)) {
      setError("Choose up to eight photos, 10 MB each.");
      setPhotos([]);
      e.target.value = "";
      return;
    }
    setError("");
    setPhotos(files);
  };

  const submit = async (e) => {
    e.preventDefault();
    setError("");
    if (mode === "start" && step < 3) {
      setStep(step + 1);
      return;
    }
    setSending(true);
    try {
      let result;
      if (mode === "reschedule") {
        result = await intakeRequest(token, "/reschedule", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ slot: selected }),
        });
      } else {
        const body = new FormData();
        body.append("answers", JSON.stringify({ ...answers, sqft: answers.sqft ? Number(answers.sqft) : null, slot: selected || null }));
        photos.forEach((file) => body.append("photos", file));
        result = await intakeRequest(token, "", { method: "POST", body });
      }
      setReceipt(result);
    } catch (err) {
      if (err.status === 409) {
        setSelected("");
        await refreshSlots();
      }
      setError(err.message);
    } finally {
      setSending(false);
    }
  };

  const result = receipt || (mode === "start" ? lead?.submission : null);

  return (
    <main className="intake-root">
      <div className="intake-card">
        <header>THE SHIRTLESS HANDYMAN <span>NEW ORLEANS</span></header>
        {waiting && <p role="status">Opening your intake…</p>}
        {error && <p className="intake-error" role="alert">{error}</p>}
        {result && <Receipt submission={result} />}
        {!waiting && lead && !result && mode === "photos" && (
          <>
            <h1>Project photos</h1>
            {!lead.submission?.photo_urls.length && <p>No photos were submitted.</p>}
            <div className="intake-photos">
              {lead.submission?.photo_urls.map((url, index) => (
                <a href={url} key={url} rel="noreferrer">
                  <img src={url} alt={"Project photo " + (index + 1)} loading="lazy" referrerPolicy="no-referrer" />
                </a>
              ))}
            </div>
          </>
        )}
        {!waiting && lead && !result && mode === "reschedule" && (
          <>
            <h1>{lead.submission?.booked_slot ? "Reschedule your walkthrough" : "Book a free walkthrough"}</h1>
            {!lead.submission ? <p>Open your original link to tell Ryan about the project first.</p> : (
              <form onSubmit={submit}>
                {lead.submission.booked_slot && <p>Currently: {lead.submission.booked_slot.label}</p>}
                <Booking slots={slots} selected={selected} setSelected={setSelected} loading={slotsLoading} />
                <button type="submit" disabled={!selected || sending || slotsLoading}>{sending ? "Saving…" : "Confirm time"}</button>
              </form>
            )}
          </>
        )}
        {!waiting && lead && !result && mode === "start" && (
          <>
            <p className="intake-step">STEP {step} OF 3</p>
            <h1>{["Show Ryan the job.", "Give us the details.", "Book your free walkthrough."][step - 1]}</h1>
            <p>Ryan gives you a real number at the free walkthrough.</p>
            <form onSubmit={submit}>
              {step === 1 && (
                <>
                  <label>Your name<input required autoComplete="name" value={answers.name} onChange={change("name")} maxLength={100} /></label>
                  <label>Mobile number<input required type="tel" autoComplete="tel" value={answers.phone} onChange={change("phone")} readOnly={Boolean(lead.phone)} maxLength={30} /></label>
                  <Choices label="Project type" choices={projectTypes} value={answers.project_type} onChange={set("project_type")} />
                  <label>What needs doing?<textarea required rows={4} maxLength={1500} value={answers.description} onChange={change("description")} /></label>
                </>
              )}
              {step === 2 && (
                <>
                  <label>Project photos · up to eight
                    <input type="file" accept="image/jpeg,image/png,image/webp" multiple onChange={photoChange} ref={photoInput} />
                  </label>
                  {photos.length > 0 && (
                    <div>{photos.length} selected <button className="intake-back" type="button" onClick={() => {
                      setPhotos([]);
                      photoInput.current.value = "";
                    }}>Remove photos</button></div>
                  )}
                  <Choices label="Rough size" choices={sizes} value={answers.size} onChange={set("size")} />
                  {answers.size === "Square feet" && <label>Approximate square footage<input required type="number" min="1" max="100000" value={answers.sqft} onChange={change("sqft")} /></label>}
                  <label>Address or neighborhood<input required value={answers.location} maxLength={200} onChange={change("location")} /></label>
                  <Choices label="Timeline" choices={timelines} value={answers.timeline} onChange={set("timeline")} />
                </>
              )}
              {step === 3 && (
                <>
                  <Booking slots={slots} selected={selected} setSelected={setSelected} loading={slotsLoading} optional />
                  <p>We’ll text confirmation to {answers.phone}. Reply STOP to opt out.</p>
                </>
              )}
              <div className="intake-actions">
                {step > 1 && <button type="button" className="intake-back" onClick={() => { setError(""); setStep(step - 1); }}>Back</button>}
                <button type="submit" disabled={sending || (step === 3 && slotsLoading)}>
                  {step < 3 ? "Next" : (sending ? "Sending…" : (selected ? "Confirm walkthrough" : "Send project details"))}
                </button>
              </div>
            </form>
          </>
        )}
      </div>
    </main>
  );
}
