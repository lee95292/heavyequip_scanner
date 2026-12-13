const KST = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit" });

function parseDate(value, today) {
  if (value === undefined || value === "") return today;
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value) || value > today) return null;
  const date = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(+date) && date.toISOString().slice(0, 10) === value ? value : null;
}

function parseDealPeriod({ date, days }, today) {
  if (days === undefined) {
    const selectedDate = parseDate(date, today);
    return selectedDate ? { date: selectedDate, startDate: selectedDate, days: 1 } : null;
  }
  if (date !== undefined || (days !== "7" && days !== "30")) return null;
  const start = new Date(`${today}T00:00:00Z`);
  start.setUTCDate(start.getUTCDate() - Number(days) + 1);
  return { date: today, startDate: start.toISOString().slice(0, 10), days: Number(days) };
}

function sourceLink(value) {
  try {
    const url = new URL(value);
    if (["http:", "https:"].includes(url.protocol) && /^(?:www\.)?4396200\.com$/i.test(url.hostname)) return url.href;
  } catch {
    return "";
  }
  return "";
}

const LATEST_PER_DATE = `
  SELECT id, ROW_NUMBER() OVER (
    PARTITION BY deal_first_date, COALESCE(CONCAT('pid:', NULLIF(pid, '')), CONCAT('id:', id))
    ORDER BY crawled_at DESC, id DESC
  ) AS row_number_for_pid
  FROM listings
  WHERE deal_first_date BETWEEN ? AND ? AND source_site = '그린중기'
`;

async function queryStoredDeals(db, period, today) {
  const [[rows], [dates]] = await Promise.all([
    db.execute(`
      WITH newest AS (${LATEST_PER_DATE})
      SELECT l.id, l.listing_name, l.model_name, l.category_name, l.location, l.detail_url,
             l.posted_at, l.posted_date, l.crawled_at, l.price_krw,
             l.deal_first_date, l.deal_estimate_krw, l.deal_discount_bp, l.deal_details
      FROM newest JOIN listings l ON l.id = newest.id
      WHERE newest.row_number_for_pid = 1
      ORDER BY l.deal_discount_bp DESC, l.id DESC
    `, [period.startDate, period.date]),
    db.execute(`
      SELECT DISTINCT deal_first_date AS date
      FROM listings
      WHERE deal_first_date < ? AND deal_discount_bp IS NOT NULL
      ORDER BY date DESC
    `, [today])
  ]);
  const items = [];
  let scored = 0;
  for (const row of rows) {
    if (row.deal_estimate_krw === null) continue;
    scored += 1;
    const estimate = Number(row.deal_estimate_krw);
    const asking = Number(row.price_krw);
    if (row.deal_discount_bp === null || !(asking > 0 && estimate > asking)) continue;
    const comparison = typeof row.deal_details === "string" ? JSON.parse(row.deal_details) : row.deal_details;
    if (!comparison) continue;
    items.push({
      id: String(row.id),
      title: row.listing_name || row.model_name || "",
      categoryName: row.category_name,
      location: row.location || "",
      link: sourceLink(row.detail_url),
      postedAt: row.posted_at || row.posted_date || "",
      crawledAt: row.crawled_at,
      firstCollectedDate: row.deal_first_date,
      modelName: comparison.modelName,
      manufacturer: comparison.manufacturer,
      manufacturedYear: comparison.manufacturedYear,
      operatingHours: comparison.operatingHours,
      sampleCount: comparison.sampleCount,
      modelVersion: comparison.modelVersion,
      retrospective: comparison.retrospective === true,
      askingPriceKrw: asking,
      predictedPriceKrw: estimate,
      savingsKrw: estimate - asking,
      discountBp: Number(row.deal_discount_bp),
      savingsPercent: (estimate - asking) * 100 / estimate
    });
  }
  items.sort((a, b) => b.firstCollectedDate.localeCompare(a.firstCollectedDate)
    || b.savingsPercent - a.savingsPercent || b.savingsKrw - a.savingsKrw);
  return {
    ...period, today, availableDates: dates.map(row => row.date),
    updatedAt: new Date().toISOString(), considered: rows.length, scored, items
  };
}

function registerListingInsights(app, getPool, predict) {
  app.get("/api/deals", async (req, res) => {
    res.setHeader("Cache-Control", "no-store");
    const today = KST.format(new Date());
    const period = parseDealPeriod(req.query, today);
    if (!period) {
      res.status(400).json({ error: "오늘, 최근 7일·30일 또는 이전 수집일을 선택해 주세요." });
      return;
    }
    try {
      res.json(await queryStoredDeals(getPool(), period, today));
    } catch (error) {
      console.error(`[dashboard] saved deal lookup failed: ${error.message}`);
      res.status(503).json({ error: "저장된 알짜매물을 불러오지 못했습니다. 잠시 후 다시 시도해 주세요." });
    }
  });

  app.get("/api/training-price-distributions", async (_req, res) => {
    res.setHeader("Cache-Control", "no-store");
    try {
      const { status, payload } = await predict("/training-price-distributions");
      if (status !== 200 || !Array.isArray(payload?.items)) throw new Error("distributions unavailable");
      res.json(payload);
    } catch (error) {
      console.error(`[dashboard] training price lookup failed: ${error.message}`);
      res.status(503).json({ error: "연식별 호가를 불러오지 못했습니다. 잠시 후 다시 시도해 주세요." });
    }
  });
}

module.exports = { registerListingInsights, queryStoredDeals, parseDealPeriod };
