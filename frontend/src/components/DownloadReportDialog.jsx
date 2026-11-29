import React, { useState } from "react";
import { addDays, addMonths, differenceInCalendarDays, format, startOfMonth, startOfWeek, endOfMonth } from "date-fns";
import { Download, Loader2 } from "lucide-react";
import { toast } from "sonner";
import { api } from "../lib/api";
import { isPublicDemo } from "../lib/demoSession";
import { Button } from "./ui/button";
import PenniDateInput from "./ui/PenniDateInput";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "./ui/dialog";

const key = date => format(date, "yyyy-MM-dd");
const periods = [
  ["this-week", "This week"], ["last-week", "Last week"],
  ["this-month", "This month"], ["last-month", "Last month"],
  ["custom", "Custom range"],
];

export function reportDates(period, now = new Date()) {
  const week = startOfWeek(now, { weekStartsOn: 1 });
  const month = startOfMonth(now);
  if (period === "this-week") return [key(week), key(now)];
  if (period === "last-week") return [key(addDays(week, -7)), key(addDays(week, -1))];
  if (period === "last-month") {
    const previous = addMonths(month, -1);
    return [key(previous), key(endOfMonth(previous))];
  }
  return [key(month), key(now)];
}

export default function DownloadReportDialog() {
  const [open, setOpen] = useState(false);
  const [period, setPeriod] = useState("this-month");
  const [fileFormat, setFileFormat] = useState("pdf");
  const [custom, setCustom] = useState(() => reportDates("this-month"));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  if (isPublicDemo()) return null;
  const today = key(new Date());
  const [from, to] = period === "custom" ? custom : reportDates(period);
  const valid = Boolean(from && to && from <= to && to <= today && differenceInCalendarDays(new Date(to + "T12:00:00"), new Date(from + "T12:00:00")) <= 366);

  async function download() {
    if (!valid || busy) return;
    setBusy(true);
    setError("");
    try {
      const response = await api.get("/reports/period", {
        params: { date_from: from, date_to: to, period, format: fileFormat },
        responseType: "blob",
        timeout: 120000,
      });
      const blob = response.data;
      const expected = fileFormat === "pdf" ? "application/pdf" : "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
      if (!(blob instanceof Blob) || !blob.size || !blob.type.includes(expected)) {
        throw new Error("Invalid report");
      }
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `Penni-${from}-to-${to}.${fileFormat}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      toast.success("Report ready to download");
      setOpen(false);
    } catch {
      setError("Could not download your report. Check your connection and try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={value => { if (!busy) { setOpen(value); setError(""); } }}>
      <DialogTrigger asChild>
        <Button variant="outlinePill" size="pillSm" data-testid="download-report-trigger">
          <Download className="h-4 w-4" aria-hidden="true" /> Download report
        </Button>
      </DialogTrigger>
      <DialogContent className="max-w-[420px]">
        <DialogHeader>
          <DialogTitle>Download report</DialogTitle>
          <DialogDescription>Your transactions, categories and budgets in one file.</DialogDescription>
        </DialogHeader>
        <div className="space-y-4 px-5 py-4">
          <fieldset className="space-y-2" disabled={busy}>
            <legend className="text-xs font-semibold text-foreground">Period</legend>
            <div className="grid grid-cols-2 gap-2">
              {periods.map(([value, label]) => (
                <button key={value} type="button" aria-pressed={period === value}
                  onClick={() => { setPeriod(value); setError(""); }}
                  className={`rounded-xl border px-3 py-2.5 text-left text-xs font-medium transition-colors ${period === value ? "border-primary bg-primary/10 text-primary" : "border-border bg-card text-foreground hover:bg-secondary"}`}>
                  {label}
                </button>
              ))}
            </div>
            {period === "custom" && <div className="grid grid-cols-2 gap-2">
              <div><label htmlFor="report-from" className="mb-1 block text-xs text-muted-foreground">From</label>
                <PenniDateInput id="report-from" aria-label="From" value={from} max={to || today} disabled={busy} onValueChange={value => setCustom(old => [value, old[1]])}/></div>
              <div><label htmlFor="report-to" className="mb-1 block text-xs text-muted-foreground">To</label>
                <PenniDateInput id="report-to" aria-label="To" value={to} min={from} max={today} disabled={busy} onValueChange={value => setCustom(old => [old[0], value])}/></div>
            </div>}
            <p className="text-xs text-muted-foreground">{valid ? `${format(new Date(from + "T12:00:00"), "d MMM yyyy")} – ${format(new Date(to + "T12:00:00"), "d MMM yyyy")}` : "Choose a valid date range of up to one year."}</p>
          </fieldset>
          <fieldset className="space-y-2" disabled={busy}>
            <legend className="text-xs font-semibold text-foreground">Format</legend>
            <div className="grid grid-cols-2 gap-1 rounded-xl bg-secondary p-1">
              {[["pdf", "PDF"], ["xlsx", "Excel"]].map(([value, label]) => (
                <button key={value} type="button" aria-pressed={fileFormat === value} onClick={() => setFileFormat(value)}
                  className={`rounded-lg px-3 py-2 text-xs font-medium transition-colors ${fileFormat === value ? "bg-card text-foreground shadow-sm" : "text-muted-foreground"}`}>{label}</button>
              ))}
            </div>
          </fieldset>
          {error && <p role="alert" className="text-xs text-ruby">{error}</p>}
        </div>
        <DialogFooter>
          <Button variant="primary" size="pill" className="w-full" disabled={!valid || busy} onClick={download}>
            {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Download className="h-4 w-4" />}
            {busy ? "Preparing report…" : "Download report"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
