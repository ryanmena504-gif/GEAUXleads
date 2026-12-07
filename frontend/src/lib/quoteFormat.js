const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const date = new Intl.DateTimeFormat("en-US", { dateStyle: "long", timeZone: "UTC" });

export const quoteMoney = (cents) => cents == null ? "Not configured" : money.format(cents / 100);
export const quoteDate = (iso) => date.format(new Date(iso + "T00:00:00Z"));
