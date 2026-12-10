const assert = require("node:assert/strict");
const test = require("node:test");
const { queryDeals } = require("./deals.cjs");

test("KST crawl day, latest listing, category, sale price and threshold", async () => {
  const base = {
    detail_url: "https://www.4396200.com/sub8_1_vvv.html?pid=11",
    category_name: "굴삭기타이어식", listing_name: "볼보 EW140", model_name: "EW140",
    manufacturer: "볼보", manufactured_ym: "2020.06", description: "가동시간 5,000시간",
    price: "9,500만원", price_krw: 95_000_000, crawled_at: "2026-12-11 00:12:00"
  };
  const rows = [
    { ...base, id: 1, pid: "11" },
    { ...base, id: 2, pid: "11", price: "5,000만원", price_krw: 50_000_000 },
    { ...base, id: 3, pid: "12", category_name: "굴삭기부속" },
    { ...base, id: 4, pid: "13", raw_json: { trade_type: "삽니다" } },
    { ...base, id: 5, pid: "14", category_name: "불도저", price: "1억 500만원", price_krw: 105_000_000 },
    { ...base, id: 6, pid: "15", price: "가격협의" },
    { ...base, id: 7, pid: "16", price: "9,950만원", price_krw: 99_500_000 },
    { ...base, id: 8, pid: "17", price: "1억원", price_krw: 100_000_000 }
  ];
  const db = { execute: async (_sql, parameters) => {
    assert.deepEqual(parameters, ["그린중기", "2026-12-11", "2026-12-12"]);
    return [rows];
  }};
  const predict = async (route, options) => {
    assert.equal(route, "/deal-scores");
    const items = JSON.parse(options.body).items;
    assert.deepEqual(items.map((item) => item.id), ["1", "5", "7", "8"]);
    return { status: 200, payload: {
      modelVersion: "test",
      items: items.map(({ id }) => ({ id, predictedPriceKrw: 100_000_000 }))
    }};
  };
  const report = await queryDeals(() => db, predict, new Date("2026-12-10T15:20:00Z"));
  assert.equal(report.considered, 5);
  assert.equal(report.invalidPrice, 1);
  assert.equal(report.scored, 4);
  assert.deepEqual(report.items.map(({ id, savingsPercent }) => [id, savingsPercent]), [["1", 5], ["7", 0.5]]);
});
