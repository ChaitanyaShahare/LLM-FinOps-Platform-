"use client";

import { useCallback, useEffect, useState } from "react";

const API = "/api/cp";

// Money arrives from the control plane as decimal strings.
type Money = string | null;

interface Me {
  tenant_id: string;
  role: string;
  roles: string[];
  permissions: string[];
  actor: string;
  require_approval?: boolean;
}

interface ChangeRequest {
  request_id: string;
  kind: string;
  summary: string;
  status: string;
  requested_by: string;
  requested_at: string;
  approve_permission: string;
}

interface Dashboard {
  reporting_currency: string;
  period_start: string;
  period_end: string;
  kpis: {
    total_list_cost: Money;
    total_effective_cost: Money;
    effective_discount_pct: string;
    realised_cache_saving: Money;
    waste_ratio_pct: string;
    attribution_coverage_pct: string;
    unallocated_spend: Money;
    chargeback_gate_passed: boolean;
    latest_reconciliation_variance_pct: string | null;
    savings_pipeline_identified_monthly: Money;
    savings_validated_monthly: Money;
    event_count: number;
    unpriced_event_count: number;
    fx_missing_event_count: number;
  };
  alerts: { alert_type: string; severity: string; message: string; dollar_impact: Money }[];
}

interface Opportunity {
  opportunity_id: string;
  lever_id: string;
  lever_name: string;
  title: string;
  app_id: string;
  est_monthly_saving_usd: Money;
  est_annual_saving_usd: Money;
  confidence: string;
  effort: string;
  priority_score: number;
  owner: string;
  status: string;
  quality_tradeoff: string;
  rejection_reason: string | null;
}

interface SpendRow {
  key: string;
  list_cost: Money;
  effective_cost: Money;
  events: number;
}

type Load<T> =
  | { state: "loading" }
  | { state: "error"; message: string; signIn?: boolean; deploymentSignIn?: boolean }
  | { state: "ok"; data: T };

async function getJson<T>(path: string): Promise<Load<T>> {
  try {
    const resp = await fetch(`${API}/${path}`, { cache: "no-store" });
    const body = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      return {
        state: "error",
        message: body.detail ?? `HTTP ${resp.status}`,
        signIn: resp.status === 401 && body.sign_in,
        deploymentSignIn: Boolean(body.deployment_sign_in),
      };
    }
    return { state: "ok", data: body as T };
  } catch {
    return { state: "error", message: "Network error" };
  }
}

function money(value: Money, currency = "USD"): string {
  if (value === null || value === undefined) return "—";
  const n = Number(value);
  return Number.isFinite(n)
    ? n.toLocaleString(undefined, { style: "currency", currency, maximumFractionDigits: 2 })
    : String(value);
}

const NEXT_ACTIONS: Record<string, { to: string; label: string }[]> = {
  identified: [{ to: "approved", label: "Approve" }],
  estimated: [{ to: "approved", label: "Approve" }],
  approved: [{ to: "in_progress", label: "Start" }],
  in_progress: [{ to: "realised", label: "Mark realised" }],
  realised: [{ to: "validated", label: "Validate saving" }],
};

const AUTH_ERRORS: Record<string, string> = {
  unknown_organisation: "That organisation has no single sign-on set up. Check the organisation ID with your administrator.",
  not_configured: "Sign-in is not configured for this deployment; enter your organisation ID.",
  invalid_state: "The sign-in expired or was started in another window. Please try again.",
  sign_in_failed: "Sign-in failed. Please try again.",
};

function Loading({ what }: { what: string }) {
  return <div className="card muted" aria-busy="true">Loading {what}…</div>;
}

function ErrorCard({ what, message }: { what: string; message: string }) {
  return (
    <div className="card" role="alert" style={{ borderColor: "var(--bad)" }}>
      Could not load {what}: {message}
    </div>
  );
}

export default function DashboardPage() {
  const [me, setMe] = useState<Load<Me>>({ state: "loading" });
  const [dash, setDash] = useState<Load<Dashboard>>({ state: "loading" });
  const [opps, setOpps] = useState<Load<Opportunity[]>>({ state: "loading" });
  const [spend, setSpend] = useState<Load<{ rows: SpendRow[] }>>({ state: "loading" });
  const [notice, setNotice] = useState<{ kind: "good" | "bad"; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [changes, setChanges] = useState<Load<ChangeRequest[]>>({ state: "loading" });

  const refresh = useCallback(async () => {
    const who = await getJson<Me>("v1/me");
    setMe(who);
    if (who.state !== "ok") return;
    const d = await getJson<Dashboard>("v1/dashboards/cfo");
    setDash(d);
    setOpps(await getJson<Opportunity[]>("v1/optimisations"));
    setChanges(await getJson<ChangeRequest[]>("v1/change-requests?status=pending"));
    if (d.state === "ok") {
      const q = new URLSearchParams({ start: d.data.period_start, end: d.data.period_end, group_by: "app_id" });
      setSpend(await getJson<{ rows: SpendRow[] }>(`v1/reports/spend?${q}`));
    }
  }, []);

  useEffect(() => {
    const error = new URLSearchParams(window.location.search).get("auth_error");
    if (error) setNotice({ kind: "bad", text: AUTH_ERRORS[error] ?? "Sign-in failed." });
    void refresh();
  }, [refresh]);

  const can = (permission: string) => me.state === "ok" && me.data.permissions.includes(permission);
  const canAct = can("savings:manage");
  const currency = dash.state === "ok" ? dash.data.reporting_currency : "USD";

  async function post(path: string, body: unknown): Promise<{ ok: boolean; pending: boolean; data: Record<string, unknown> }> {
    const resp = await fetch(`${API}/${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await resp.json().catch(() => ({}));
    return { ok: resp.ok, pending: resp.status === 202, data };
  }

  async function transition(id: string, to: string) {
    let reason: string | undefined;
    let realised: string | undefined;
    if (to === "realised") {
      const answer = window.prompt("Measured monthly saving in the reporting currency (leave empty to use the estimate)") ?? "";
      if (answer.trim()) {
        if (!/^\d+(\.\d+)?$/.test(answer.trim())) {
          setNotice({ kind: "bad", text: "Enter the saving as a number, for example 1250.50." });
          return;
        }
        realised = answer.trim();
      }
    }
    if (to === "rejected") {
      reason = window.prompt("Why is this opportunity rejected? (required, kept in the audit log)") ?? "";
      if (!reason.trim()) {
        setNotice({ kind: "bad", text: "A rejection reason is required." });
        return;
      }
    }
    setBusy(true);
    const { ok, pending, data } = await post(`v1/optimisations/${id}/transition`, {
      new_status: to,
      rejection_reason: reason,
      realised_monthly_saving_usd: realised,
    });
    setBusy(false);
    if (pending) setNotice({ kind: "good", text: "Sent for approval: a second person must approve it under Approvals." });
    else setNotice(ok ? { kind: "good", text: `Status changed to ${to}.` } : { kind: "bad", text: `Not changed: ${data.detail}` });
    await refresh();
  }

  async function decide(r: ChangeRequest, decision: "approve" | "reject" | "withdraw") {
    let reason: string | undefined;
    if (decision === "reject") {
      reason = window.prompt("Why is this change rejected? (required, kept in the audit log)") ?? "";
      if (!reason.trim()) {
        setNotice({ kind: "bad", text: "A rejection reason is required." });
        return;
      }
    }
    setBusy(true);
    const { ok, data } = await post(`v1/change-requests/${r.request_id}/${decision}`, { reason });
    setBusy(false);
    setNotice(ok ? { kind: "good", text: `${r.summary}: ${data.status}.` } : { kind: "bad", text: `Not done: ${data.detail}` });
    await refresh();
  }

  async function detect() {
    setBusy(true);
    const { ok, data } = await post("v1/optimisations/detect?window_days=7", {});
    setBusy(false);
    setNotice(ok ? { kind: "good", text: `Detectors ran; ${data.changed} opportunities updated.` } : { kind: "bad", text: String(data.detail) });
    await refresh();
  }

  async function uploadInvoice(form: HTMLFormElement) {
    const account = (form.elements.namedItem("account") as HTMLInputElement).value.trim();
    const file = (form.elements.namedItem("file") as HTMLInputElement).files?.[0];
    if (!account || !file) {
      setNotice({ kind: "bad", text: "Choose a provider account and a CSV file." });
      return;
    }
    setBusy(true);
    const { ok, data } = await post("v1/invoices/upload", { provider_account_id: account, csv_text: await file.text() });
    setBusy(false);
    if (ok) {
      const recon = (data.reconciliation as { cause: string }[]) ?? [];
      const matched = recon.filter((r) => r.cause === "matched").length;
      setNotice({ kind: "good", text: `Imported ${data.lines_imported} lines; ${matched} of ${recon.length} matched metered usage.` });
      form.reset();
      await refresh();
    } else {
      setNotice({ kind: "bad", text: `Upload rejected: ${data.detail}` });
    }
  }

  if (me.state === "loading") return <main className="container"><Loading what="your account" /></main>;
  if (me.state === "error") {
    return (
      <main className="container">
        <header className="header"><h1 className="title">LLM Token Optimisation</h1></header>
        {notice && <div className="card" role="alert" style={{ borderColor: "var(--bad)" }}>{notice.text}</div>}
        <div className="card">
          {me.signIn ? (
            <>
              <p>Sign in with your organisation account to see spend and savings.</p>
              {me.deploymentSignIn && <a className="btn primary" href="/api/auth/login">Sign in</a>}
              <form className="toolbar" method="get" action="/api/auth/login">
                <label className="field">
                  Organisation ID <input name="org" placeholder="your-organisation" pattern="[a-z0-9][a-z0-9-]{2,62}" required />
                </label>
                <button className={me.deploymentSignIn ? "btn" : "btn primary"} type="submit">Sign in with my organisation</button>
              </form>
            </>
          ) : (
            <p role="alert">{me.message}. Ask your administrator to configure sign-in (OIDC_ISSUER and OIDC_CLIENT_ID).</p>
          )}
        </div>
      </main>
    );
  }

  return (
    <main className="container">
      <header className="header">
        <div>
          <h1 className="title">LLM Token Optimisation</h1>
          <div className="muted small">
            {me.data.tenant_id} · signed in as {me.data.actor} ({me.data.roles.join(", ") || me.data.role})
            {me.data.require_approval && " · changes need a second approver"}
            {dash.state === "ok" && ` · ${dash.data.period_start} to ${dash.data.period_end}`}
          </div>
        </div>
        <form method="post" action="/api/auth/logout">
          <button className="btn" type="submit">Sign out</button>
        </form>
      </header>

      {notice && (
        <div className="card" role="status" style={{ borderColor: notice.kind === "good" ? "var(--good)" : "var(--bad)" }}>
          {notice.text}
        </div>
      )}

      {changes.state === "ok" && changes.data.length > 0 && (
        <>
          <h2 className="section">Approvals</h2>
          <div className="card">
            <table>
              <thead>
                <tr><th>Change</th><th>Requested by</th><th>When</th><th /></tr>
              </thead>
              <tbody>
                {changes.data.map((r) => {
                  const mine = me.data.actor === r.requested_by;
                  return (
                    <tr key={r.request_id}>
                      <td>{r.summary}<div className="muted small">{r.kind}</div></td>
                      <td>{r.requested_by}</td>
                      <td>{new Date(r.requested_at).toLocaleString()}</td>
                      <td className="actions">
                        {!mine && can(r.approve_permission) && (
                          <>
                            <button className="btn primary" disabled={busy} onClick={() => decide(r, "approve")}>Approve</button>
                            <button className="btn" disabled={busy} onClick={() => decide(r, "reject")}>Reject</button>
                          </>
                        )}
                        {mine && <button className="btn" disabled={busy} onClick={() => decide(r, "withdraw")}>Withdraw</button>}
                        {!mine && !can(r.approve_permission) && <span className="muted small">Needs {r.approve_permission}</span>}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}

      <h2 className="section">Month to date</h2>
      {dash.state === "loading" && <Loading what="the dashboard" />}
      {dash.state === "error" && <ErrorCard what="the dashboard" message={dash.message} />}
      {dash.state === "ok" && (
        <>
          <section className="grid">
            <Kpi label="Effective spend" value={money(dash.data.kpis.total_effective_cost, currency)}
              sub={`List ${money(dash.data.kpis.total_list_cost, currency)} · discount ${dash.data.kpis.effective_discount_pct}%`} />
            <Kpi label="Attribution coverage" value={`${dash.data.kpis.attribution_coverage_pct}%`}
              sub={`Unallocated ${money(dash.data.kpis.unallocated_spend, currency)} · target ≥ 90%`} />
            <Kpi label="Invoice variance" value={dash.data.kpis.latest_reconciliation_variance_pct === null ? "—" : `${dash.data.kpis.latest_reconciliation_variance_pct}%`}
              sub={dash.data.kpis.chargeback_gate_passed ? "Chargeback gate passed" : "Chargeback gate not yet passed (2 month-end closes ≤ 2%)"} />
            <Kpi label="Savings pipeline (monthly)" value={money(dash.data.kpis.savings_pipeline_identified_monthly, currency)}
              sub={`Validated ${money(dash.data.kpis.savings_validated_monthly, currency)}`} />
            <Kpi label="Cache saving" value={money(dash.data.kpis.realised_cache_saving, currency)} sub="Realised from provider prompt caching" />
            <Kpi label="Waste ratio" value={`${dash.data.kpis.waste_ratio_pct}%`} sub="Retries, failures, abandoned streams, non-prod" />
            <Kpi label="Events" value={dash.data.kpis.event_count.toLocaleString()}
              sub={`${dash.data.kpis.unpriced_event_count} unpriced · ${dash.data.kpis.fx_missing_event_count} missing FX`} />
          </section>
          {dash.data.alerts.length > 0 && (
            <div className="card">
              <h3 className="card-title">Alerts</h3>
              <ul>{dash.data.alerts.map((a, i) => <li key={i}><strong>{a.severity}</strong> · {a.message}</li>)}</ul>
            </div>
          )}
        </>
      )}

      <h2 className="section">Spend by application</h2>
      {spend.state === "loading" && <Loading what="spend" />}
      {spend.state === "error" && <ErrorCard what="spend" message={spend.message} />}
      {spend.state === "ok" && (
        spend.data.rows.length === 0 ? <div className="card muted">No usage recorded this month yet.</div> : (
          <div className="card">
            <table>
              <thead><tr><th>Application</th><th>Events</th><th>List cost</th><th>Effective cost</th></tr></thead>
              <tbody>
                {spend.data.rows.map((r) => (
                  <tr key={r.key}><td>{r.key}</td><td>{r.events.toLocaleString()}</td><td>{money(r.list_cost, currency)}</td><td>{money(r.effective_cost, currency)}</td></tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      )}

      <h2 className="section">Savings register</h2>
      {canAct && <div className="toolbar"><button className="btn" disabled={busy} onClick={detect}>Run detectors now</button></div>}
      {opps.state === "loading" && <Loading what="the savings register" />}
      {opps.state === "error" && <ErrorCard what="the savings register" message={opps.message} />}
      {opps.state === "ok" && (
        opps.data.length === 0 ? <div className="card muted">No savings opportunities detected yet.</div> : (
          <div className="card">
            <table>
              <thead>
                <tr><th>Lever</th><th>Recommendation</th><th>App</th><th>Monthly</th><th>Annual</th><th>Confidence</th><th>Status</th>{canAct && <th>Action</th>}</tr>
              </thead>
              <tbody>
                {opps.data.map((o) => (
                  <tr key={o.opportunity_id}>
                    <td><strong>{o.lever_id}</strong> · {o.lever_name}</td>
                    <td>{o.title}<div className="muted small">Trade-off: {o.quality_tradeoff}</div></td>
                    <td>{o.app_id}</td>
                    <td>{money(o.est_monthly_saving_usd)}</td>
                    <td>{money(o.est_annual_saving_usd)}</td>
                    <td>{o.confidence}</td>
                    <td>
                      <span className={`badge ${o.status === "rejected" ? "bad" : "good"}`}>{o.status}</span>
                      {o.rejection_reason && <div className="muted small">Reason: {o.rejection_reason}</div>}
                    </td>
                    {canAct && (
                      <td className="actions">
                        {(NEXT_ACTIONS[o.status] ?? []).map((a) => (
                          <button key={a.to} className="btn primary" disabled={busy} onClick={() => transition(o.opportunity_id, a.to)}>{a.label}</button>
                        ))}
                        {!["validated", "rejected", "realised"].includes(o.status) && (
                          <button className="btn" disabled={busy} onClick={() => transition(o.opportunity_id, "rejected")}>Reject</button>
                        )}
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )
      )}

      <h2 className="section">Exports and invoices</h2>
      <section className="grid">
        <div className="card">
          <h3 className="card-title">FOCUS 1.5 cost data</h3>
          <p className="muted small">This month&apos;s rated usage in the FinOps Open Cost and Usage Specification format.</p>
          <div className="toolbar">
            <a className="btn primary" href={`${API}/v1/exports/focus-1.5?format=csv`}>Download CSV</a>
            <a className="btn" href={`${API}/v1/exports/focus-1.5?format=parquet`}>Download Parquet</a>
          </div>
        </div>
        {can("invoice:upload") && (
          <div className="card">
            <h3 className="card-title">Upload an invoice (CSV)</h3>
            <p className="muted small">Columns: period_start, period_end, model_or_meter, billed_cost (optional credits_applied, tax_amount).</p>
            <form onSubmit={(e) => { e.preventDefault(); void uploadInvoice(e.currentTarget); }}>
              <label className="field">Provider account <input name="account" placeholder="pa-anthropic-main" required /></label>
              <label className="field">File <input name="file" type="file" accept=".csv,text/csv" required /></label>
              <button className="btn primary" type="submit" disabled={busy}>Upload and reconcile</button>
            </form>
          </div>
        )}
      </section>
    </main>
  );
}

function Kpi({ label, value, sub }: { label: string; value: string; sub: string }) {
  return (
    <div className="card">
      <div className="card-label">{label}</div>
      <div className="card-value">{value}</div>
      <div className="card-sub">{sub}</div>
    </div>
  );
}
