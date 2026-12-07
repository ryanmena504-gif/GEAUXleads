import { useState } from "react";
import { toast } from "sonner";
import { api } from "@/lib/api";
import { pickPhone } from "@/lib/contact";

export default function SendIntakeLink({ opportunity }) {
  const [sending, setSending] = useState(false);
  if (!pickPhone(opportunity)) return null;

  const send = async () => {
    setSending(true);
    try {
      await api.sendIntakeLink(opportunity.id);
      toast.success("Intake link sent");
    } catch (error) {
      const detail = error.response?.data?.detail;
      toast.error(typeof detail === "string" ? detail : "Couldn't send intake link");
    } finally {
      setSending(false);
    }
  };

  return (
    <button type="button" onClick={send} disabled={sending} className="rounded border px-3 py-2 text-sm">
      {sending ? "Sending…" : "Send intake link"}
    </button>
  );
}
