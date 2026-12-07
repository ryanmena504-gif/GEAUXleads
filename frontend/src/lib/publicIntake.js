import { API } from "@/lib/api";

export async function intakeRequest(token, suffix = "", options = {}) {
  const url = API + "/intake/public/" + encodeURIComponent(token) + suffix;
  const response = await fetch(url, { ...options, referrerPolicy: "no-referrer", cache: "no-store" });
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(typeof data.detail === "string" ? data.detail : "Couldn't load your intake.");
    error.status = response.status;
    throw error;
  }
  return data;
}
