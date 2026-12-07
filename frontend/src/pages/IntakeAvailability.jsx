import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import TopHeader from "@/components/TopHeader";
import { api } from "@/lib/api";

const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const control = "rounded border border-neutral-600 bg-neutral-900 px-2 py-1 text-white";

export default function IntakeAvailability() {
  const [schedule, setSchedule] = useState(null);
  const [block, setBlock] = useState("");
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    api.intakeAvailability().then(setSchedule).catch(() => setError("Couldn't load walkthrough availability."));
  }, []);

  const updateWindow = (index, change) => setSchedule((current) => ({
    ...current, windows: current.windows.map((window, i) => i === index ? { ...window, ...change } : window),
  }));
  const deleteWindow = (index) => setSchedule((current) => ({
    ...current, windows: current.windows.filter((_, i) => i !== index),
  }));
  const addBlock = () => {
    if (!block) return;
    setSchedule((current) => ({ ...current, blocked_dates: [...new Set([...current.blocked_dates, block])].sort() }));
    setBlock("");
  };
  const save = async (event) => {
    event.preventDefault();
    setSaving(true);
    setMessage("");
    setError("");
    try {
      setSchedule(await api.saveIntakeAvailability(schedule));
      setMessage("Availability saved.");
    } catch (err) {
      const detail = err.response?.data?.detail;
      setError(typeof detail === "string" ? detail : "Check for overlapping windows and end times that come after start times.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <>
      <TopHeader pageTitle="Walkthrough availability" subtitle="Manage booking windows in America/Chicago." />
      <div className="max-w-3xl space-y-5 px-4 py-6 lg:px-8">
        <Link to="/settings" className="underline">Back to settings</Link>
        {error && <p role="alert">{error}</p>}
        {schedule && (
          <form className="space-y-6" onSubmit={save}>
            <section className="space-y-3">
              <h2 className="text-lg font-bold">Weekly windows</h2>
              <p>90-minute walkthroughs, 30 minutes between visits, up to three visits per day.</p>
              {schedule.windows.map((window, i) => (
                <div key={i} className="flex flex-wrap items-end gap-3">
                  <label>Day
                    <select className={"block " + control} value={window.weekday} onChange={(e) => updateWindow(i, { weekday: Number(e.target.value) })}>
                      {weekdays.map((day, index) => <option key={day} value={index}>{day}</option>)}
                    </select>
                  </label>
                  <label>Start
                    <input className={"block " + control} type="time" required value={window.start} onChange={(e) => updateWindow(i, { start: e.target.value })} />
                  </label>
                  <label>End
                    <input className={"block w-24 " + control} type="text" required value={window.end}
                      pattern="(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00" title="24-hour time, for example 17:00"
                      onChange={(e) => updateWindow(i, { end: e.target.value })} />
                  </label>
                  <button type="button" className={control} onClick={() => deleteWindow(i)}>Remove</button>
                </div>
              ))}
              <button className={control} type="button" disabled={schedule.windows.length >= 35} onClick={() => setSchedule((current) => ({
                ...current, windows: [...current.windows, { weekday: 0, start: "09:00", end: "17:00" }],
              }))}>Add weekly window</button>
            </section>
            <section className="space-y-3">
              <h2 className="text-lg font-bold">Blocked dates</h2>
              <p>Blocks stop new bookings; they do not cancel existing walkthroughs.</p>
              <div className="flex flex-wrap items-end gap-3">
                <label>Date
                  <input className={"block " + control} type="date" value={block} onChange={(e) => setBlock(e.target.value)} />
                </label>
                <button type="button" className={control} disabled={!block || schedule.blocked_dates.length >= 365} onClick={addBlock}>Block date</button>
              </div>
              <ul className="space-y-2">
                {schedule.blocked_dates.map((date) => (
                  <li key={date}>
                    {date}{" "}
                    <button type="button" className={control} onClick={() => setSchedule((current) => ({
                      ...current, blocked_dates: current.blocked_dates.filter((day) => day !== date),
                    }))}>Unblock</button>
                  </li>
                ))}
              </ul>
            </section>
            <button className={control} type="submit" disabled={saving}>{saving ? "Saving…" : "Save availability"}</button>
            {message && <p role="status">{message}</p>}
          </form>
        )}
      </div>
    </>
  );
}
