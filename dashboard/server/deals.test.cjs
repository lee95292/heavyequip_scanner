const assert = require("node:assert/strict");
const test = require("node:test");
const { parseDealPeriod, parseFilteredDealQuery, queryStoredDeals, queryFilteredDeals } = require("./deals.cjs");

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

test("the API requires a single complete date mode and an explicit minimum discount", () => {
  const today = "2026-01-03";
  const filters = parseFilteredDealQuery({ days: "12", minDiscountPercent: "0" }, today);
  assert.deepEqual(filters, {
    startDate: "2025-12-23", endDate: today, days: 12, minDiscountPercent: 0,
    modelName: null, minAskingPriceKrw: null, maxAskingPriceKrw: null, limit: 100, offset: 0
  });
  const absolute = parseFilteredDealQuery({
    startDate: "2025-12-31", endDate: today, minDiscountPercent: "50.01", maxAskingPriceKrw: "25000000"
  }, today);
  assert.equal(absolute.days, 4);
  assert.equal(absolute.minDiscountPercent, 50.01);
  assert.equal(absolute.maxAskingPriceKrw, 25_000_000);
  assert.equal(absolute.minAskingPriceKrw, null);
  for (const query of [
    { days: "3" },
    { minDiscountPercent: "5" },
    { days: "1.5", minDiscountPercent: "5" },
    { days: "100000000000", minDiscountPercent: "5" },
    { days: "5", startDate: today, endDate: today, minDiscountPercent: "5" },
    { startDate: today, minDiscountPercent: "5" },
    { startDate: "2025-12-31", endDate: "2026-01-04", minDiscountPercent: "5" },
    { startDate: today, endDate: "2026-01-02", minDiscountPercent: "5" },
    { startDate: "2025-02-29", endDate: today, minDiscountPercent: "5" },
    { days: "1", minDiscountPercent: "" },
    { days: "1", minDiscountPercent: ["0", "5"] },
    { days: "1", minDiscountPercent: "5.001" },
    { days: "1", minDiscountPercent: "101" },
    { days: "1", minDiscountPercent: "5", modelName: "" },
    { days: "1", minDiscountPercent: "5", minAskingPriceKrw: "4", maxAskingPriceKrw: "3" },
    { days: "1", minDiscountPercent: "5", minAskingPriceKrw: "1e7" },
    { days: "1", minDiscountPercent: "5", limit: "501" },
    { days: "1", minDiscountPercent: "5", offset: "-1" },
    { days: "1", minDiscountPercent: "5", category: "dozer" }
  ]) {
    assert.ok(parseFilteredDealQuery(query, today).error, JSON.stringify(query));
  }
});

test("SQL applies model, inclusive asking-price and precise discount filters before paging", async () => {
  const today = "2026-01-03";
  const filters = parseFilteredDealQuery({
    days: "2", minDiscountPercent: "1.13", modelName: " ew140 ",
    minAskingPriceKrw: "100000000", maxAskingPriceKrw: "150000000", limit: "1", offset: "2"
  }, today);
  const rows = [11, 10].map(id => ({
    id, deal_first_date: today, price_krw: 100_000_000, deal_estimate_krw: 110_000_000,
    deal_discount_bp: 909, deal_details: { modelName: "EW140" }
  }));
  const db = { execute: async (sql, params) => {
    assert.match(sql, /WHERE newest\.row_number_for_pid = 1\s+AND l\.deal_discount_bp >= \?/);
    assert.match(sql, /l\.deal_estimate_krw > l\.price_krw/);
    assert.match(sql, /'\$\.modelName'\)\)\) = LOWER\(\?\)/);
    assert.match(sql, /l\.price_krw >= \? AND l\.price_krw <= \?/);
    assert.match(sql, /ORDER BY l\.deal_first_date DESC, l\.deal_discount_bp DESC, l\.id DESC\s+LIMIT 2 OFFSET 2/);
    assert.deepEqual(params, ["2026-01-02", today, 113, "ew140", 100_000_000, 150_000_000]);
    return [rows];
  }};
  const report = await queryFilteredDeals(db, filters);
  assert.equal(report.count, 1);
  assert.equal(report.nextOffset, 3);
  assert.equal(report.items[0].id, "11");
  assert.equal(report.items[0].modelName, "EW140");
  const last = await queryFilteredDeals({ execute: async () => [[rows[1]]] }, filters);
  assert.equal(last.nextOffset, null);
});
