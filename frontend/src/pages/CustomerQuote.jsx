import { useEffect, useState } from "react";
import { useParams } from "react-router-dom";
import { API } from "@/lib/api";
import { quoteDate, quoteMoney } from "@/lib/quoteFormat";
import "./CustomerQuote.css";

async function request(token, signature, signal) {
  const path = API + "/quotes/public/" + encodeURIComponent(token);
  const response = await fetch(path + (signature ? "/sign" : ""), {
    cache: "no-store", referrerPolicy: "no-referrer", signal,
    ...(signature ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(signature) } : {}),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(response.status === 404 ? "Quote not found." : (data.detail || "Couldn't open this quote."));
  return data;
}

export default function CustomerQuote() {
  const { token } = useParams();
  const [quote, setQuote] = useState(null);
  const [error, setError] = useState("");
  const [name, setName] = useState("");
  const [agreed, setAgreed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [signing, setSigning] = useState(false);

  useEffect(() => {
    const abort = new AbortController();
    setLoading(true);
    setError("");
    setQuote(null);
    request(token, null, abort.signal).then(setQuote)
      .catch((err) => { if (!abort.signal.aborted) setError(err.message); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [token]);

  const sign = async (e) => {
    e.preventDefault();
    setSigning(true);
    setError("");
    try {
      setQuote(await request(token, { name, agree: agreed, version_hash: quote.version_hash }));
    } catch (err) {
      if (err.message === "Quote not found.") setQuote(null);
      setError(err.message);
    } finally {
      setSigning(false);
    }
  };

  return (
    <main className="customer-quote">
      <meta name="robots" content="noindex,nofollow,noarchive" />
      <meta name="referrer" content="no-referrer" />
      <title>Private quote | The Shirtless Handyman</title>
      <article>
        <header>
          <strong>The Shirtless Handyman</strong><span>New Orleans</span>
          <div><a href="tel:+15042300550">(504) 230-0550</a> · <a href="mailto:theshirtlesshandyman@gmail.com">theshirtlesshandyman@gmail.com</a></div>
        </header>
        {loading && <p role="status">Opening your quote…</p>}
        {error && <p role="alert">{error}</p>}
        {quote && (
          <>
            <p className="customer-quote-number">QUOTE {quote.number} · VALID THROUGH {quoteDate(quote.valid_through)}</p>
            <h1>{quote.scope.job}</h1>
            <p>{quote.customer}<br />{quote.address}</p>
            <section>
              <h2>Scope of work</h2>
              <p className="whitespace-pre-wrap">{quote.scope.notes}</p>
              {quote.scope.finish && <p>Finish: {quote.scope.finish}</p>}
              <ul>{quote.scope.areas.map((area, i) => <li key={i}>{area.name} · {area.sqft} sq ft</li>)}</ul>
            </section>
            {quote.photos.length > 0 && (
              <section>
                <h2>Project photos</h2>
                <div className="customer-quote-photos">
                  {quote.photos.map((photo, i) => (
                    <img key={photo} alt={"Project photo " + (i + 1)} src={photo} loading="lazy" referrerPolicy="no-referrer" />
                  ))}
                </div>
              </section>
            )}
            <section>
              <h2>Estimate</h2>
              <dl>
                {quote.lines.map((line, i) => (
                  <div key={i}><dt>{line.label}{line.sqft ? " · " + line.sqft + " sq ft" : ""}</dt><dd>{quoteMoney(line.amount)}</dd></div>
                ))}
                <div><dt><strong>Total</strong></dt><dd><strong>{quoteMoney(quote.total)}</strong></dd></div>
                <div><dt>Deposit {quote.status === "deposit confirmed" ? "confirmed" : "due"}</dt><dd>{quote.status === "deposit confirmed" ? quoteMoney(quote.total - quote.balance) : quoteMoney(quote.deposit)}</dd></div>
                <div><dt>Balance due at completion</dt><dd>{quoteMoney(quote.balance)}</dd></div>
              </dl>
            </section>
            <section>
              <h2>Terms</h2>
              <ul>{quote.terms.map((term) => <li key={term}>{term}</li>)}</ul>
              {quote.exclusions.length > 0 && <p><strong>Not included unless listed as a priced item:</strong> {quote.exclusions.join("; ")}.</p>}
            </section>
            {quote.status === "signed" ? (
              <section>
                <h2>Your quote is signed</h2>
                <p>Send the <strong>{quoteMoney(quote.deposit)}</strong> deposit to start the job and buy materials. Use <strong>{quote.number}</strong> as the payment memo.</p>
                <div className="customer-quote-pay">
                  {quote.payment_links.map((option) => <a key={option.method} href={option.url} rel="noreferrer nofollow">{option.label}</a>)}
                </div>
                {!quote.payment_links.length && <p>Contact Ryan for payment instructions.</p>}
                <p>Ryan will confirm receipt by hand. Sending payment does not automatically confirm your job.</p>
              </section>
            ) : quote.status === "deposit confirmed" ? (
              <section><h2>Deposit confirmed</h2><p>Your job is booked. The balance is due when the work is done.</p></section>
            ) : (
              <form onSubmit={sign}>
                <h2>Sign this quote</h2>
                <label>Full name<input type="text" required maxLength={150} autoComplete="name" value={name} onChange={(e) => setName(e.target.value)} /></label>
                <label><input type="checkbox" required checked={agreed} onChange={(e) => setAgreed(e.target.checked)} /> I agree to the terms and sign this quote electronically.</label>
                <button type="submit" disabled={signing || !agreed || !name.trim()}>{signing ? "Signing…" : "Sign quote"}</button>
              </form>
            )}
          </>
        )}
      </article>
    </main>
  );
}
