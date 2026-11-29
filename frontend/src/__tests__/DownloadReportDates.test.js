import { reportDates } from "../components/DownloadReportDialog";

test("weekly ranges start on Monday and completed weeks end on Sunday", () => {
  const now = new Date(2026, 10, 29, 12);
  expect(reportDates("this-week", now)).toEqual(["2026-11-23", "2026-11-29"]);
  expect(reportDates("last-week", now)).toEqual(["2026-11-16", "2026-11-22"]);
});

test("monthly ranges include today or the full previous calendar month", () => {
  const now = new Date(2026, 0, 10, 12);
  expect(reportDates("this-month", now)).toEqual(["2026-01-01", "2026-01-10"]);
  expect(reportDates("last-month", now)).toEqual(["2025-12-01", "2025-12-31"]);
});
