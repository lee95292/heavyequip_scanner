const assert = require("node:assert/strict");
const test = require("node:test");
const { parseDealPeriod, queryStoredDeals } = require("./deals.cjs");

test("historical lookup uses saved comparisons, including a discount below one percent", async () => {
  const date = "2026-12-10";
  const today = "2026-12-13";
  const info = { modelName: "EW140", manufacturer: "VOLVO", operatingHours: 5000, modelVersion: "v3",
    retrospective: true, sampleCount: 133, manufacturedYear: 2020 };
  const rows = [
    { id: 1, deal_estimate_krw: 100_000_000, price_krw: 99_500_000, deal_discount_bp: 50, deal_details: JSON.stringify(info) },
    { id: 2, deal_estimate_krw: 100_000_000, price_krw: 100_000_000, deal_discount_bp: null },
    { id: 3, deal_estimate_krw: null, price_krw: 80_000_000, deal_discount_bp: null },
    { id: 4, deal_estimate_krw: 100_000_000, price_krw: 99_999_999, deal_discount_bp: 0, deal_details: info }
  ].map(row => ({ ...row, deal_first_date: date }));
  const db = { execute: async (sql, params) => {
    if (sql.includes("ROW_NUMBER")) {
      assert.deepEqual(params, [date, date]);
      return [rows];
    }
    assert.deepEqual(params, [today]);
    return [[{ date }]];
  }};
  const report = await queryStoredDeals(db, parseDealPeriod({ date }, today), today);
  assert.equal(report.date, date);
  assert.equal(report.scored, 3);
  assert.deepEqual(report.availableDates, [date]);
  assert.deepEqual(report.items.map(({ id, discountBp, modelVersion, retrospective }) =>
    [id, discountBp, modelVersion, retrospective]), [["1", 50, "v3", true], ["4", 0, "v3", true]]);
});

test("invalid periods and mutually exclusive range and date parameters are rejected", () => {
  const today = "2026-12-13";
  assert.equal(parseDealPeriod({}, today).date, today);
  assert.equal(parseDealPeriod({ date: "2026-12-12" }, today).date, "2026-12-12");
  assert.equal(parseDealPeriod({ date: "2026-12-14" }, today), null);
  assert.equal(parseDealPeriod({ date: "2026-02-30" }, today), null);
  assert.equal(parseDealPeriod({ date: ["2026-12-12"] }, today), null);
  assert.equal(parseDealPeriod({ days: "8" }, today), null);
  assert.equal(parseDealPeriod({ days: ["7", "30"] }, today), null);
  assert.equal(parseDealPeriod({ date: "2026-12-12", days: "7" }, today), null);
});

test("recent periods include today and stored comparisons are newest first, then lowest relative price", async () => {
  const today = "2026-01-03";
  const week = parseDealPeriod({ days: "7" }, today);
  assert.deepEqual(week, { date: today, startDate: "2025-12-28", days: 7 });
  assert.deepEqual(parseDealPeriod({ days: "30" }, today), { date: today, startDate: "2025-12-05", days: 30 });
  const rows = [
    { id: 1, deal_first_date: "2025-12-28", deal_discount_bp: 5000 },
    { id: 2, deal_first_date: today, deal_discount_bp: 2500 },
    { id: 3, deal_first_date: today, deal_discount_bp: 500 }
  ].map(row => ({
    ...row,
    deal_estimate_krw: 100_000_000,
    price_krw: 100_000_000 - row.deal_discount_bp * 10000,
    deal_details: { modelName: "EW140" }
  }));
  const db = { execute: async (sql, params) => {
    if (sql.includes("ROW_NUMBER")) {
      assert.match(sql, /PARTITION BY deal_first_date/);
      assert.deepEqual(params, ["2025-12-28", today]);
      return [rows];
    }
    return [[]];
  }};
  const report = await queryStoredDeals(db, week, today);
  assert.equal(report.scored, 3);
  assert.deepEqual(report.items.map(({ id, firstCollectedDate }) =>
    [id, firstCollectedDate]), [["2", today], ["3", today], ["1", "2025-12-28"]]);
});
