const KST = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit" });
const DAY_MS = 86_400_000;
const FIRST_SQL_DATE = "1000-01-01";
const MAX_PAGE_SIZE = 500;
const FILTER_PARAMS = new Set([
  "startDate", "endDate", "days", "minDiscountPercent", "modelName",
  "minAskingPriceKrw", "maxAskingPriceKrw", "limit", "offset"
]);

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
  const period = recentDealPeriod(Number(days), today);
  return { date: period.endDate, startDate: period.startDate, days: period.days };
}

function recentDealPeriod(days, today) {
  const firstDay = Date.parse(today) - (days - 1) * DAY_MS;
  if (firstDay < Date.parse(FIRST_SQL_DATE)) return null;
  return { startDate: new Date(firstDay).toISOString().slice(0, 10), endDate: today, days };
}

function parseInteger(value, min, max = Number.MAX_SAFE_INTEGER) {
  if (typeof value !== "string" || !/^\d+$/.test(value)) return null;
  const amount = Number(value);
  return Number.isSafeInteger(amount) && amount >= min && amount <= max ? amount : null;
}

function parseFilteredDealQuery(query, today) {
  if (Object.keys(query).some((key) => !FILTER_PARAMS.has(key))) {
    return { error: "지원하지 않는 조회 조건이 있습니다." };
  }
  let period;
  if (query.days !== undefined) {
    if (query.startDate !== undefined || query.endDate !== undefined) {
      return { error: "days 또는 startDate·endDate 중 한 방식으로 조회 기간을 지정해 주세요." };
    }
    const days = parseInteger(query.days, 1);
    period = days === null ? null : recentDealPeriod(days, today);
    if (!period) return { error: "days는 조회 가능한 날짜 범위의 양의 정수여야 합니다." };
  } else {
    const startDate = query.startDate && parseDate(query.startDate, today);
    const endDate = query.endDate && parseDate(query.endDate, today);
    if (!startDate || !endDate || startDate < FIRST_SQL_DATE || startDate > endDate) {
      return { error: "startDate와 endDate를 YYYY-MM-DD 형식으로 입력해 주세요. 종료일은 시작일 이상이며 오늘 이하여야 합니다." };
    }
    period = { startDate, endDate, days: (Date.parse(endDate) - Date.parse(startDate)) / DAY_MS + 1 };
  }

  const discount = query.minDiscountPercent;
  if (typeof discount !== "string" || !/^\d{1,3}(?:\.\d{1,2})?$/.test(discount) || Number(discount) > 100) {
    return { error: "minDiscountPercent는 0 이상 100 이하이며 소수점 둘째 자리까지 입력할 수 있습니다." };
  }

  const model = query.modelName;
  const modelName = typeof model === "string" ? model.trim() : null;
  if (model !== undefined && (!modelName || modelName.length > 100)) {
    return { error: "modelName은 1~100자의 모델명이어야 합니다." };
  }

  const minAskingPriceKrw = parseInteger(query.minAskingPriceKrw, 0);
  const maxAskingPriceKrw = parseInteger(query.maxAskingPriceKrw, 0);
  if ((query.minAskingPriceKrw !== undefined && minAskingPriceKrw === null)
    || (query.maxAskingPriceKrw !== undefined && maxAskingPriceKrw === null)
    || (minAskingPriceKrw !== null && maxAskingPriceKrw !== null && minAskingPriceKrw > maxAskingPriceKrw)) {
    return { error: "호가 범위는 원 단위의 0 이상 정수이며 최소 호가가 최대 호가 이하여야 합니다." };
  }

  const limit = query.limit === undefined ? 100 : parseInteger(query.limit, 1, MAX_PAGE_SIZE);
  const offset = query.offset === undefined ? 0 : parseInteger(query.offset, 0, Number.MAX_SAFE_INTEGER - MAX_PAGE_SIZE);
  if (limit === null || offset === null) {
    return { error: `limit은 1~${MAX_PAGE_SIZE} 사이의 정수이며 offset은 0 이상의 정수여야 합니다.` };
  }
  return { ...period, minDiscountPercent: Number(discount), modelName, minAskingPriceKrw, maxAskingPriceKrw, limit, offset };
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

const SELECT_LATEST_DEALS = `
  WITH newest AS (${LATEST_PER_DATE})
  SELECT l.id, l.listing_name, l.model_name, l.category_name, l.location, l.detail_url,
         l.posted_at, l.posted_date, l.crawled_at, l.price_krw,
         l.deal_first_date, l.deal_estimate_krw, l.deal_discount_bp, l.deal_details
  FROM newest JOIN listings l ON l.id = newest.id
  WHERE newest.row_number_for_pid = 1
`;

function dealItem(row) {
  const estimate = Number(row.deal_estimate_krw);
  const asking = Number(row.price_krw);
  if (row.deal_discount_bp === null || !(asking > 0 && estimate > asking)) return null;
  const comparison = typeof row.deal_details === "string" ? JSON.parse(row.deal_details) : row.deal_details;
  if (!comparison) return null;
  return {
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
  };
}

async function queryStoredDeals(db, period, today) {
  const [[rows], [dates]] = await Promise.all([
    db.execute(`
      ${SELECT_LATEST_DEALS}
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
    const item = dealItem(row);
    if (item) items.push(item);
  }
  items.sort((a, b) => b.firstCollectedDate.localeCompare(a.firstCollectedDate)
    || b.savingsPercent - a.savingsPercent || b.savingsKrw - a.savingsKrw);
  return {
    ...period, today, availableDates: dates.map(row => row.date),
    updatedAt: new Date().toISOString(), considered: rows.length, scored, items
  };
}

async function queryFilteredDeals(db, filters) {
  const { startDate, endDate, minDiscountPercent, modelName, minAskingPriceKrw, maxAskingPriceKrw, limit, offset } = filters;
  const conditions = [
    "l.deal_discount_bp >= ?", "l.price_krw > 0", "l.deal_estimate_krw > l.price_krw",
    "JSON_TYPE(l.deal_details) = 'OBJECT'"
  ];
  const params = [startDate, endDate, Math.round(minDiscountPercent * 100)];
  if (modelName !== null) {
    conditions.push("LOWER(JSON_UNQUOTE(JSON_EXTRACT(l.deal_details, '$.modelName'))) = LOWER(?)");
    params.push(modelName);
  }
  if (minAskingPriceKrw !== null) {
    conditions.push("l.price_krw >= ?");
    params.push(minAskingPriceKrw);
  }
  if (maxAskingPriceKrw !== null) {
    conditions.push("l.price_krw <= ?");
    params.push(maxAskingPriceKrw);
  }
  const [rows] = await db.execute(`
    ${SELECT_LATEST_DEALS}
    AND ${conditions.join(" AND ")}
    ORDER BY l.deal_first_date DESC, l.deal_discount_bp DESC, l.id DESC
    LIMIT ${limit + 1} OFFSET ${offset}
  `, params);
  const items = rows.slice(0, limit).map(dealItem);
  return {
    ...filters, timezone: "Asia/Seoul", count: items.length,
    nextOffset: rows.length > limit ? offset + limit : null,
    items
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

  app.get("/api/v1/deals", async (req, res) => {
    res.setHeader("Cache-Control", "no-store");
    const filters = parseFilteredDealQuery(req.query, KST.format(new Date()));
    if (filters.error) {
      res.status(400).json(filters);
      return;
    }
    try {
      res.json(await queryFilteredDeals(getPool(), filters));
    } catch (error) {
      console.error(`[dashboard] filtered deal lookup failed: ${error.message}`);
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

module.exports = { registerListingInsights, queryStoredDeals, parseDealPeriod, parseFilteredDealQuery, queryFilteredDeals };
