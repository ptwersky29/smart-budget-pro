import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { toast } from "sonner";
import {
  AlertTriangle,
  ArrowDownLeft,
  ArrowRight,
  ArrowUpRight,
  CalendarDays,
  ChevronRight,
  PiggyBank,
  Plus,
  Sparkles,
  Target,
  TrendingUp,
  Wallet,
} from "lucide-react";
import { api, formatApiError } from "../lib/api";
import { cacheGetEntry } from "../lib/cache";
import { humanizeCategoryName } from "../lib/categories";
import { formatDashboardAlertText } from "../lib/dashboardPresentation";
import { useAssistant } from "../contexts/AssistantContext";
import { useSettings } from "../contexts/SettingsContext";
import { useCategories } from "../contexts/CategoriesContext";
import { useActions } from "../contexts/ActionContext";
import { Button } from "../components/ui/button";
import Skeleton from "../components/ui/Skeleton";
import DownloadReportDialog from "../components/DownloadReportDialog";
import {
  EmptyPanel,
  StatCard,
  Surface,
  SurfaceHeader,
} from "../components/ui/page";
import Sparkline from "../components/ui/Sparkline";
import ReferenceCashFlowChart from "../components/finance/ReferenceCashFlowChart";
import ReferenceBalanceHero from "../components/finance/ReferenceBalanceHero";
import AccountTile from "../components/finance/AccountTile";
import GroupedTransactionItems from "../components/GroupedTransactionItems";
import CategoryDonut from "../components/finance/CategoryDonut";
import {
  formatCurrency,
  formatMonth,
  formatShortDate,
  greetingForNow,
} from "../lib/format";

function monthLabel(value) {
  if (!value) return "";
  if (!String(value).includes("-")) return String(value);
  const formatted = formatMonth(value);
  return formatted.split(" ")[0];
}

function BudgetLine({ budget, onSelect }) {
  const limit = Number(budget.limit ?? budget.amount ?? 0);
  const spent = Number(budget.spent ?? 0);
  const pct = Math.min(Number(budget.progress_pct ?? (limit ? (spent / limit) * 100 : 0)), 100);
  const over = Number(budget.progress_pct ?? 0) >= 100;
  return (
    <button type="button" onClick={() => onSelect(budget)} className="block w-full px-4 py-2.5 text-left transition hover:bg-secondary/30 sm:px-5">
      <div className="flex items-center justify-between gap-3">
        <span className="truncate text-[12px] font-medium">{humanizeCategoryName(budget.category || "Budget")}</span>
        <span className={`money-tabular shrink-0 text-[11px] ${over ? "font-semibold text-ruby" : "text-muted-foreground"}`}>
          {formatCurrency(spent, { compact: true })} / {formatCurrency(limit, { compact: true })}
        </span>
      </div>
      <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-secondary">
        <div
          className={`h-full rounded-full ${over ? "bg-ruby" : "bg-emerald"}`}
          style={{ width: `${Math.max(pct, spent > 0 ? 3 : 0)}%` }}
        />
      </div>
    </button>
  );
}

export default function Dashboard() {
  const { settings } = useSettings();
  const { version: categoriesVersion } = useCategories();
  const { openAssistant } = useAssistant();
  const { openAction } = useActions();
  const accountsStripRef = useRef(null);
  const [overview, setOverview] = useState(() => cacheGetEntry("/dashboard/overview", {})?.data || null);
  const [budgets, setBudgets] = useState(() => cacheGetEntry("/budgets", {})?.data?.budgets || []);
  const [alerts, setAlerts] = useState(() => cacheGetEntry("/budget-system/alerts", {})?.data?.alerts || []);
  const [upcoming, setUpcoming] = useState(() => cacheGetEntry("/budget-system/upcoming", {})?.data?.upcoming || []);
  const [loading, setLoading] = useState(() => !cacheGetEntry("/dashboard/overview", {})?.data);
  const [refreshing, setRefreshing] = useState(false);
  const [loadError, setLoadError] = useState("");

  useEffect(() => {
    document.title = "Dashboard | Penni";
  }, []);

  const dashboardPrefs = settings.preferences?.dashboard || {};
  const activeWidgets =
    dashboardPrefs.widgets && dashboardPrefs.widgets.length > 0
      ? dashboardPrefs.widgets
      : [
          "net_worth",
          "income",
          "spending",
          "health_score",
          "cash_flow",
          "budgets_overview",
          "recent_transactions",
          "ai_insights",
        ];
  const showWidget = (key) => activeWidgets.includes(key);

  const loadAll = useCallback(async (mode) => {
    const manual = mode === true || mode === "manual";
    const background = mode === "background";
    if (manual) setRefreshing(true);
    else if (!background && !cacheGetEntry("/dashboard/overview", {})?.data) setLoading(true);
    try {
      const [ov, bd, al, up] = await Promise.allSettled([
        api.swrGet("/dashboard/overview", {}, 30_000).fresh,
        api.swrGet("/budgets", {}, 30_000).fresh,
        api.swrGet("/budget-system/alerts", {}, 30_000).fresh,
        api.swrGet("/budget-system/upcoming", {}, 60_000).fresh,
      ]);
      if (ov.status === "fulfilled") {
        setOverview(ov.value);
        setLoadError("");
      } else {
        const message = formatApiError(ov.reason);
        // Keep showing cached data when a background refresh fails.
        if (!cacheGetEntry("/dashboard/overview", {})?.data) setOverview(null);
        setLoadError(message);
        if (manual) toast.error(message || "Could not refresh dashboard");
      }
      if (bd.status === "fulfilled") setBudgets(bd.value.budgets || []);
      if (al.status === "fulfilled") setAlerts(al.value.alerts || al.value || []);
      if (up.status === "fulfilled") setUpcoming(up.value.upcoming || up.value || []);
    } finally {
      if (!background) setLoading(false);
      if (manual) setRefreshing(false);
    }
  }, []);

  useEffect(() => { loadAll(); }, [loadAll]);
  useEffect(() => {
    if (categoriesVersion > 1) loadAll("background");
  }, [categoriesVersion, loadAll]);
  useEffect(() => {
    let timer;
    const onChanged = event => {
      const entity = event.detail?.entity;
      if (event.detail?.phase && event.detail.phase !== "confirmed") return;
      if (entity && !["transactions", "budgets", "categories", "accounts"].includes(entity)) return;
      clearTimeout(timer);
      timer = setTimeout(() => loadAll("background"), 800);
    };
    window.addEventListener("penni:data-changed", onChanged);
    return () => { clearTimeout(timer); window.removeEventListener("penni:data-changed", onChanged); };
  }, [loadAll]);

  const accounts = overview?.accounts || [];
  const categories = useMemo(
    () => overview?.categories || overview?.category_spend || [],
    [overview],
  );
  const monthlyFlow = overview?.monthly_flow || [];
  const income = Number(overview?.income) || 0;
  const spend = Number(overview?.spend ?? overview?.spending) || 0;
  const savings = income - spend;
  const savingsRate = overview?.savings_rate != null && Number.isFinite(Number(overview.savings_rate))
    ? Number(overview.savings_rate) : (income > 0 ? Math.round((savings / income) * 100) : 0);
  const balance = Number(
    overview?.truelayer_balance ??
      (accounts.length ? accounts.reduce((sum, account) => sum + (Number(account.balance) || 0), 0) : null) ??
      overview?.balance ??
      0,
  );
  const trendValues = monthlyFlow.map((month) => Number(month.income) - Number(month.spend));
  const topAlerts = (Array.isArray(alerts) ? alerts : []).slice(0, 2);
  const topUpcoming = (Array.isArray(upcoming) ? upcoming : []).slice(0, 4);
  const totalBudget = budgets.reduce((sum, budget) => sum + (Number(budget.limit ?? budget.amount) || 0), 0);
  const totalSpentBudget = budgets.reduce((sum, budget) => sum + (Number(budget.spent) || 0), 0);

  const addTransaction = () => openAction("transaction-new");

  const seed = async () => {
    try {
      setLoading(true);
      await api.post("/transactions/seed-demo");
      toast.success("Demo data added");
      await loadAll();
    } catch {
      toast.error("Could not seed demo");
      setLoading(false);
    }
  };

  if (loading) {
    return (
      <div className="page-stack" data-testid="dashboard-loading">
        <Skeleton className="h-20 w-full rounded-[1.25rem]" />
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          {[0, 1, 2, 3].map((item) => (
            <Skeleton key={item} className="h-28 rounded-[1.25rem]" />
          ))}
        </div>
        <div className="grid gap-4 lg:grid-cols-[minmax(0,1.65fr)_minmax(0,0.85fr)]">
          <div className="space-y-4">
            <Skeleton className="h-52 rounded-[1.25rem]" />
            <Skeleton className="h-80 rounded-[1.25rem]" />
          </div>
          <Skeleton className="h-96 rounded-[1.25rem]" />
        </div>
      </div>
    );
  }

  if (!overview) {
    return (
      <div className="grid min-h-[60vh] place-items-center p-4">
        <div role="alert" data-testid="dashboard-error" className="surface w-full max-w-md p-6 text-center">
          <AlertTriangle className="mx-auto h-7 w-7 text-topaz" />
          <p className="mt-3 text-base font-semibold">Could not load dashboard</p>
          <p className="mt-1.5 text-xs leading-relaxed text-muted-foreground">
            {loadError || "Something went wrong. Please try again."}
          </p>
          <Button onClick={() => loadAll()} variant="outlinePill" size="pillSm" className="mt-4">
            Try again
          </Button>
        </div>
      </div>
    );
  }

  const staleNotice = loadError && overview ? (
    <div
      role="status"
      className="surface flex items-center gap-2 px-4 py-2 text-[12px] text-muted-foreground"
    >
      <AlertTriangle className="h-4 w-4 shrink-0 text-topaz" />
      Showing saved data — the live refresh failed.
    </div>
  ) : null;

  const empty =
    (!overview.recent || overview.recent.length === 0) &&
    accounts.length === 0 &&
    budgets.length === 0;


  if (empty) {
    return (
      <div className="page-stack" data-testid="dashboard-root">
        {staleNotice}
        <Surface>
          <EmptyPanel
            icon={Wallet}
            title="Welcome to Penni"
            description="Connect your bank to import transactions automatically, upload a statement, or add your first transaction manually to get started."
            action={
              <div className="flex flex-wrap justify-center gap-2">
                <Button variant="primary" size="pill" onClick={() => openAction("bank-connect")}>Connect bank <ArrowRight className="h-4 w-4" /></Button>
                <Button variant="outlinePill" size="pill" onClick={() => openAction("statement-import")}>Upload statement</Button>
                <Button variant="outlinePill" size="pill" onClick={addTransaction}>Add manually</Button>
                <button
                  type="button"
                  onClick={seed}
                  className="text-[11px] text-muted-foreground underline underline-offset-2 hover:text-foreground"
                >
                  Explore with sample data
                </button>
              </div>
            }
          />
        </Surface>
      </div>
    );
  }

  return (
    <div className="page-stack dashboard-reference" data-testid="dashboard-root">

      {staleNotice}

      <div className="flex justify-end"><DownloadReportDialog /></div>
      <ReferenceBalanceHero balance={balance} accounts={accounts} income={income} spend={spend}
        budgets={budgets} onRefresh={()=>loadAll(true)} refreshing={refreshing}
        onAssistant={()=>openAssistant()} />


      {topAlerts.length > 0 ? (
        <section
          aria-label="Spending insights"
          className="penni-dashboard-alerts flex min-w-0 flex-col gap-3 rounded-2xl border border-border/70 bg-card px-4 py-3 shadow-sm xl:flex-row xl:items-center"
        >
          <div className="flex shrink-0 items-center gap-2 text-xs font-semibold text-foreground">
            <span className="grid h-7 w-7 place-items-center rounded-lg bg-amber-500/10 text-amber-600 dark:text-amber-400">
              <AlertTriangle className="h-3.5 w-3.5" aria-hidden="true" />
            </span>
            Spending insights
          </div>
          <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-6 gap-y-2">
            {topAlerts.map((alert, index) => (
              <div
                key={`${alert.title || alert.message}-${index}`}
                className="flex min-w-0 items-start gap-2 text-[11.5px] text-muted-foreground"
              >
                <span className="mt-[6px] h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500" aria-hidden="true" />
                <span className="min-w-0 leading-5" title={formatDashboardAlertText(alert.title || alert.message)}>
                  {formatDashboardAlertText(alert.title || alert.message)}
                </span>
                {alert.action_url ? (
                  <Link to={alert.action_url} onClick={event => {
                    const destination = String(alert.action_url || "").split("?")[0];
                    const action = destination.startsWith("/budgets") ? "budget-new"
                      : destination.startsWith("/transactions") ? "transaction-search"
                      : destination.startsWith("/accounts") ? "accounts-overview"
                      : destination.startsWith("/reports") ? "reports"
                      : destination.startsWith("/settings") ? "alerts" : null;
                    if (action) { event.preventDefault(); openAction(action); }
                  }} className="shrink-0 pt-px font-semibold text-primary hover:underline">
                    Review
                  </Link>
                ) : null}
              </div>
            ))}
          </div>
        </section>
      ) : null}

      <section className="penni-ref-accounts" aria-label="Your accounts">
        <div className="mb-4 flex items-center justify-between gap-3">
          <h2 className="text-[18px] font-semibold tracking-[-.035em]">Accounts</h2>
          <div className="flex items-center gap-2">
            {accounts.length > 1 && <div role="group" aria-label="Scroll account cards" className="flex gap-1">
              <button type="button" aria-label="Previous accounts" onClick={() => accountsStripRef.current?.scrollBy({ left: -308, behavior: "smooth" })}
                className="grid h-9 w-9 place-items-center rounded-lg border border-border text-muted-foreground hover:bg-secondary">‹</button>
              <button type="button" aria-label="Next accounts" onClick={() => accountsStripRef.current?.scrollBy({ left: 308, behavior: "smooth" })}
                className="grid h-9 w-9 place-items-center rounded-lg border border-border text-muted-foreground hover:bg-secondary">›</button>
            </div>}
            <Link to="/accounts" className="inline-flex items-center gap-1 text-[13px] font-semibold text-primary">Manage <ArrowRight className="h-4 w-4"/></Link>
          </div>
        </div>
        <div ref={accountsStripRef} tabIndex={0} role="region" aria-label="Your accounts. Scroll horizontally to see more." className="penni-ref-account-row flex gap-4 overflow-x-auto pb-3 focus-visible:outline-2 focus-visible:outline-primary">
          {accounts.map(account=>(
            <AccountTile key={account.account_id||account.id} account={account}
              className="w-[292px] min-w-[292px] max-w-[340px] flex-shrink-0"
              onSelect={selected=>openAction("account-info",{accountId:selected.account_id,account:selected})}/>
          ))}
          <button type="button" onClick={()=>openAction("account-new")}
            className="flex min-h-[175px] w-[292px] min-w-[292px] flex-shrink-0 flex-col items-center justify-center gap-3 rounded-[26px] border border-dashed border-border text-muted-foreground transition-colors hover:border-primary/30 hover:text-primary">
            <Plus className="h-6 w-6"/><span className="text-sm font-medium">Add account</span>
          </button>
        </div>
      </section>

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        {showWidget("net_worth") ? (
          <StatCard
            label="Total balance"
            value={formatCurrency(balance)}
            detail={`${accounts.length} ${accounts.length === 1 ? "account" : "accounts"} connected`}
            icon={Wallet}
            tone="emerald"
            delta={monthlyFlow.length ? `${monthLabel(monthlyFlow[monthlyFlow.length - 1]?.month)} net` : null}
            deltaTone="neutral"
          >
            <Sparkline values={trendValues} height={26} />
          </StatCard>
        ) : null}
        {showWidget("income") ? (
          <StatCard
            label="Income"
            value={formatCurrency(income)}
            detail="This month"
            icon={ArrowDownLeft}
            tone="blue"
            delta={income > spend ? "Positive" : null}
            deltaTone="up"
          />
        ) : null}
        {showWidget("spending") ? (
          <StatCard
            label="Spending"
            value={formatCurrency(spend)}
            detail={`${categories.length} ${categories.length === 1 ? "category" : "categories"}`}
            icon={ArrowUpRight}
            tone="ruby"
          />
        ) : null}
        {showWidget("health_score") ? (
          <StatCard
            label="Net saved"
            value={formatCurrency(savings)}
            detail={`${savingsRate}% of income`}
            icon={PiggyBank}
            tone="topaz"
            delta={overview.grade ? `Grade ${overview.grade}` : null}
            deltaTone={savings >= 0 ? "up" : "down"}
          />
        ) : null}
      </div>

      <div className="dashboard-panels grid min-h-0 gap-4 2xl:grid-cols-[minmax(0,1fr)_320px]">
        <div className="space-y-4">
          <div className="grid gap-4 md:grid-cols-2">
            <Surface className="min-w-0 p-4 sm:p-5">
              <div className="mb-3 flex items-center justify-between gap-3">
                <div>
                  <p className="text-[13px] font-semibold tracking-[-0.02em]">Spending breakdown</p>
                  <p className="mt-0.5 text-xs text-muted-foreground">This month by category</p>
                </div>
                <Link to="/reports" className="inline-flex min-h-9 items-center text-sm font-semibold text-primary hover:underline">Details</Link>
              </div>
              <CategoryDonut data={categories} total={spend} size={146} />
            </Surface>

            {showWidget("cash_flow") ? (
              <Surface className="min-w-0 p-4 sm:p-5">
                <div className="mb-4 flex items-center justify-between gap-3">
                  <div>
                    <p className="text-[13px] font-semibold tracking-[-0.02em]">Cash flow</p>
                    <p className="mt-0.5 text-xs text-muted-foreground">Income vs spending</p>
                  </div>
                  <Link to="/reports" className="inline-flex min-h-9 items-center text-sm font-semibold text-primary hover:underline">Reports</Link>
                </div>
                {monthlyFlow.length ? (
                  <div>
                    <ReferenceCashFlowChart data={monthlyFlow} height={185} />
                    <div className="hidden">
                      {monthlyFlow.map((month) => {
                        const highest = Math.max(...monthlyFlow.map((item) => Math.max(Number(item.income) || 0, Number(item.spend) || 0)), 1);
                        const incomeHeight = Math.max(((Number(month.income) || 0) / highest) * 100, 2);
                        const spendHeight = Math.max(((Number(month.spend) || 0) / highest) * 100, 2);
                        return (
                          <div key={month.month} className="group flex h-full min-w-0 flex-1 flex-col justify-end gap-1">
                            <div className="flex h-full items-end justify-center gap-[3px]">
                              <div className="w-[42%] rounded-t-md bg-emerald/80 transition group-hover:bg-emerald" style={{ height: `${incomeHeight}%` }} title={`Income ${formatCurrency(month.income)}`} />
                              <div className="w-[42%] rounded-t-md bg-topaz/45 transition group-hover:bg-topaz/65" style={{ height: `${spendHeight}%` }} title={`Spending ${formatCurrency(month.spend)}`} />
                            </div>
                            <span className="text-center text-[11px] text-muted-foreground">{monthLabel(month.month)}</span>
                          </div>
                        );
                      })}
                    </div>
                    <div className="hidden mt-3 flex items-center justify-center gap-4 text-[9.5px] text-muted-foreground">
                      <span className="inline-flex items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-emerald" />Income</span>
                      <span className="inline-flex items-center gap-1.5"><span className="h-1.5 w-1.5 rounded-full bg-topaz/60" />Spending</span>
                    </div>
                  </div>
                ) : (
                  <EmptyPanel title="No cash flow yet" description="Add a few transactions to see your monthly trend." className="py-8" />
                )}
              </Surface>
            ) : null}
          </div>

          {showWidget("recent_transactions") && overview.recent?.length ? (
            <Surface className="overflow-hidden">
              <SurfaceHeader
                title="Recent transactions"
                subtitle="The latest movement across your accounts"
                actions={
                  <button type="button" onClick={() => openAction("transaction-search")} className="inline-flex items-center gap-1 text-[11px] font-semibold text-emerald">
                    View ledger <ChevronRight className="h-3.5 w-3.5" />
                  </button>
                }
                compact
              />
              <div className="mt-2 max-h-[430px] overflow-y-auto border-t border-border/50 subtle-scroll">
                <GroupedTransactionItems transactions={overview.recent.slice(0, 5)} accountsById={Object.fromEntries(accounts.map(a => [a.account_id || a.id, a]))} onSelect={selected => openAction("transaction-info", { transaction: selected })} />
              </div>
            </Surface>
          ) : null}
        </div>

        <div className="space-y-4">
          {showWidget("ai_insights") ? (
            <div className="surface relative overflow-hidden rounded-[1.25rem] p-4 shadow-[0_20px_42px_-30px_hsl(var(--foreground)/0.3)]">
              <div className="absolute -right-10 -top-12 h-36 w-36 rounded-full bg-sky/10 blur-2xl" />
              <div className="relative">
                <div className="flex items-center justify-between">
                  <span className="grid h-9 w-9 place-items-center rounded-xl bg-gradient-to-br from-[#5b5cf0] via-[#7476ff] to-[#8b5cf6] text-white shadow-[0_6px_14px_hsl(var(--sky)/0.25)]">
                    <Sparkles className="h-[18px] w-[18px]" />
                  </span>
                  <span className="rounded-full bg-secondary px-2 py-0.5 text-[9px] font-semibold uppercase tracking-[0.12em] text-muted-foreground">
                    AI assistant
                  </span>
                </div>
                <h2 className="mt-4 text-[15px] font-semibold leading-tight tracking-[-0.03em]">
                  {topAlerts.length ? "A few things deserve a closer look." : `Good ${greetingForNow().replace("Good ", "").toLowerCase()}!`}
                </h2>
                <p className="mt-1.5 text-[11px] leading-relaxed text-muted-foreground">
                  Ask about spending patterns, budgets or anything that looks unusual. You choose whether your financial data is shared.
                </p>
                <div className="mt-4 space-y-1.5">
                  {["Analyse my spending", "Create a budget", "Find unusual transactions", "Show this month's summary"].map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      onClick={() => openAssistant({ prompt })}
                      className="flex w-full items-center justify-between gap-2 rounded-xl border border-border/70 bg-card px-3 py-2.5 text-left text-[10.5px] transition hover:border-emerald/25 hover:bg-emerald/[0.04]"
                    >
                      <span>{prompt}</span>
                      <ArrowUpRight className="h-3.5 w-3.5 shrink-0 text-emerald" />
                    </button>
                  ))}
                </div>
                <button type="button" onClick={() => openAssistant()} className="mt-3 flex w-full items-center justify-between rounded-xl border border-border bg-background px-3 py-2 text-left text-[10.5px] text-muted-foreground transition focus-within:border-emerald/40 hover:border-emerald/30"><span>Ask anything...</span><span className="grid h-6 w-6 place-items-center rounded-full bg-emerald text-white"><ArrowUpRight className="h-3 w-3" /></span></button>
              </div>
            </div>
          ) : null}

          {showWidget("budgets_overview") ? (
            <Surface className="overflow-hidden">
              <SurfaceHeader
                title="Budgets"
                subtitle={
                  totalBudget
                    ? `${formatCurrency(totalSpentBudget, { compact: true })} of ${formatCurrency(totalBudget, { compact: true })} used`
                    : "Keep everyday spending in view"
                }
                actions={<button type="button" onClick={() => openAction("budget-new")} className="text-[11px] font-semibold text-emerald">Add budget</button>}
                compact
              />
              {budgets.length ? (
                <div className="mt-3 divide-y divide-border/50 border-t border-border/50">
                  {budgets.slice(0, 4).map((budget) => (
                    <BudgetLine key={budget.budget_id || budget.category} budget={budget} onSelect={selected => openAction("budget-info", { budget: selected })} />
                  ))}
                </div>
              ) : (
                <EmptyPanel
                  icon={Target}
                  title="No budgets yet"
                  description="Set a simple monthly limit for the categories that matter."
                  action={
                    <Button variant="outlinePill" size="sm" onClick={() => openAction("budget-new")}>Create a budget</Button>
                  }
                  className="py-8"
                />
              )}
            </Surface>
          ) : null}

          <Surface className="overflow-hidden">
            <SurfaceHeader
              title="Upcoming"
              subtitle="Bills and planned payments"
              actions={<CalendarDays className="h-4 w-4 text-muted-foreground" />}
              compact
            />
            {topUpcoming.length ? (
              <div className="mt-3 divide-y divide-border/50 border-t border-border/50">
                {topUpcoming.map((item, index) => {
                  const amount = item.estimated_amount ?? item.amount;
                  return (
                    <div key={`${item.description || item.name}-${index}`} className="flex items-center gap-3 px-4 py-2.5 sm:px-5">
                      <span className="grid h-8 w-8 shrink-0 place-items-center rounded-xl bg-secondary text-muted-foreground">
                        <CalendarDays className="h-3.5 w-3.5" />
                      </span>
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-[12px] font-medium">{item.description || item.name || "Upcoming payment"}</span>
                        <span className="block text-[10.5px] text-muted-foreground">
                          {formatShortDate(item.date || item.due_date)}
                        </span>
                      </span>
                      {amount != null ? (
                        <span className="money-tabular shrink-0 text-[12px] font-semibold">{formatCurrency(amount)}</span>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="px-5 py-7 text-center">
                <TrendingUp className="mx-auto h-4 w-4 text-muted-foreground" />
                <p className="mt-2 text-[11px] text-muted-foreground">Nothing scheduled yet.</p>
              </div>
            )}
          </Surface>

          {showWidget("maaser_balance") ? (
            <Link
              to="/jewish"
              className="surface surface-hover flex items-center gap-3 p-4"
            >
              <span className="grid h-9 w-9 place-items-center rounded-xl bg-topaz/10 text-topaz">
                <Target className="h-4 w-4" />
              </span>
              <span className="min-w-0 flex-1">
                <span className="block text-[12px] font-medium">Maaser & giving</span>
                <span className="block text-[10.5px] text-muted-foreground">Open your giving overview</span>
              </span>
              <ChevronRight className="h-4 w-4 text-muted-foreground" />
            </Link>
          ) : null}
        </div>
      </div>
    </div>
  );
}
