const assert = require("node:assert/strict");
const test = require("node:test");
const { parseDate, queryStoredDeals } = require("./deals.cjs");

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
  ];
  const db = { execute: async (sql, params) => {
    if (sql.includes("ROW_NUMBER")) {
      assert.deepEqual(params, [date]);
      return [rows];
    }
    assert.deepEqual(params, [today]);
    return [[{ date }]];
  }};
  const report = await queryStoredDeals(db, date, today);
  assert.equal(report.date, date);
  assert.equal(report.scored, 3);
  assert.deepEqual(report.availableDates, [date]);
  assert.deepEqual(report.items.map(({ id, discountBp, modelVersion, retrospective }) =>
    [id, discountBp, modelVersion, retrospective]), [["1", 50, "v3", true], ["4", 0, "v3", true]]);
});

test("future, malformed and impossible dates are rejected", () => {
  const today = "2026-12-13";
  assert.equal(parseDate(undefined, today), today);
  assert.equal(parseDate("2026-12-12", today), "2026-12-12");
  assert.equal(parseDate("2026-12-14", today), null);
  assert.equal(parseDate("2026-02-30", today), null);
  assert.equal(parseDate(["2026-12-12"], today), null);
});
