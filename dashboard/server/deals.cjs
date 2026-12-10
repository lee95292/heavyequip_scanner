const KST = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit" });
const DEAL_BATCH_SIZE = 64;
const CACHE_TTL_MS = 60_000;
const TARGET_CATEGORY = /굴[삭착]기|불도[져저자]|^도[져저자](?:식|$)/;
const PART_CATEGORY = /부속|부품|어태치|버킷|버켓|브레이커|중고타이어/;
const HOUR_FIELDS = /^(?:누적)?(?:가동|사용|운행|작동)(?:시간)?$/;

function kstRange(now) {
  return [KST.format(now), KST.format(new Date(+now + 86_400_000))];
}

function parseRaw(value) {
  if (value && typeof value === "object") return value;
  try {
    return JSON.parse(value) ?? {};
  } catch {
    return {};
  }
}

function isEquipmentCategory(value) {
  const label = String(value || "").normalize("NFKC").replace(/\s/g, "");
  return TARGET_CATEGORY.test(label) && !PART_CATEGORY.test(label);
}

function confirmedPrice(value, stored) {
  const text = String(value || "").normalize("NFKC").replace(/[\s,]/g, "");
  const match = text.match(/^(?:(\d+(?:\.\d+)?)억(?:(\d+(?:\.\d+)?)만)?원?|(\d+(?:\.\d+)?)만원|(\d+)원)$/);
  if (!match) return null;
  const price = Number(match[1] || 0) * 100_000_000
    + Number(match[2] || match[3] || 0) * 10_000
    + Number(match[4] || 0);
  return price === Number(stored) && price >= 1_000_000 && price <= 10_000_000_000 ? price : null;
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

function prepareListings(rows) {
  const seen = new Set();
  const offered = [];
  let considered = 0;
  let invalidPrice = 0;
  for (const row of rows) {
    const link = sourceLink(row.detail_url);
    const key = row.pid ? `pid:${row.pid}` : link || `id:${row.id}`;
    if (seen.has(key)) continue;
    seen.add(key);

    if (!isEquipmentCategory(row.category_name)) continue;
    const raw = parseRaw(row.raw_json);
    const detail = raw.detail || {};
    const trade = [detail["구분"], raw.trade_type, row.status].join(" ");
    if (/삽니다|구매|임대|렌탈|판매\s*완료|거래\s*완료/.test(trade)) continue;
    considered += 1;
    const price = confirmedPrice(detail["가격"] || row.price, row.price_krw);
    if (!price) {
      invalidPrice += 1;
      continue;
    }
    const hourFields = Object.entries(detail)
      .filter(([key]) => HOUR_FIELDS.test(key.replace(/\s/g, "")))
      .map(([, value]) => String(value).slice(0, 48));
    if (raw.operating_hours != null) hourFields.push(String(raw.operating_hours).slice(0, 48));
    offered.push({
      input: {
        id: String(row.id),
        manufacturer: String(row.manufacturer || detail["제작사"] || "").slice(0, 100),
        modelName: String(row.model_name || "").slice(0, 255),
        detailModelName: String(detail["모델명"] || "").slice(0, 255),
        crawlerModelName: String(row.model_norm || "").slice(0, 100),
        manufacturedYm: String(row.manufactured_ym || "").slice(0, 50),
        description: String(row.description || "").slice(0, 1500),
        title: String(row.listing_name || "").slice(0, 255),
        hourFields: hourFields.slice(0, 10)
      },
      listing: {
        id: String(row.id),
        title: row.listing_name || row.model_name || "",
        categoryName: row.category_name,
        askingPriceKrw: price,
        postedAt: row.posted_at || row.posted_date || "",
        crawledAt: row.crawled_at,
        location: row.location || "",
        link
      }
    });
  }
  return { offered, considered, invalidPrice };
}

function cheaperListing(listing, prediction) {
  const price = prediction.predictedPriceKrw;
  if (!Number.isSafeInteger(price) || price <= listing.askingPriceKrw) return null;
  const savingsKrw = price - listing.askingPriceKrw;
  const savingsPercent = savingsKrw * 100 / price;
  return savingsPercent >= 1 ? { ...listing, ...prediction, savingsKrw, savingsPercent } : null;
}

async function queryDeals(getPool, predict, now) {
  const [date, tomorrow] = kstRange(now);
  const [rows] = await getPool().execute(`
    SELECT id, pid, detail_url, category_name, listing_name, model_name, model_norm,
           manufacturer, manufactured_ym, raw_json, description, location,
           price, price_krw, status, posted_date, posted_at, crawled_at
    FROM listings
    WHERE source_site = ? AND crawled_at >= ? AND crawled_at < ?
    ORDER BY crawled_at DESC, id DESC
  `, ["그린중기", date, tomorrow]);
  const { offered, considered, invalidPrice } = prepareListings(rows);
  const skipped = { unmatchedModel: 0, missingYearOrHours: 0, outsideModelYears: 0 };
  const items = [];
  let modelVersion = null;
  let scored = 0;
  for (let i = 0; i < offered.length; i += DEAL_BATCH_SIZE) {
    const batch = offered.slice(i, i + DEAL_BATCH_SIZE);
    const { status, payload } = await predict("/deal-scores", {
      method: "POST",
      body: JSON.stringify({ modelVersion, items: batch.map(({ input }) => input) })
    });
    if (status !== 200 || !payload?.modelVersion || !Array.isArray(payload.items)) {
      throw new Error("comparison unavailable");
    }
    modelVersion = payload.modelVersion;
    scored += payload.items.length;
    for (const key of Object.keys(skipped)) skipped[key] += Number(payload.skipped?.[key] || 0);
    const lookup = new Map(batch.map(({ listing }) => [listing.id, listing]));
    for (const prediction of payload.items) {
      const listing = lookup.get(prediction.id);
      if (!listing) throw new Error("unexpected comparison result");
      const deal = cheaperListing(listing, prediction);
      if (deal) items.push(deal);
    }
  }
  items.sort((a, b) => b.savingsPercent - a.savingsPercent || b.savingsKrw - a.savingsKrw);
  return { date, updatedAt: new Date().toISOString(), modelVersion, considered, scored, invalidPrice, skipped, items };
}

function registerListingInsights(app, getPool, predict) {
  let cache = null;
  let running = null;
  app.get("/api/deals", async (_req, res) => {
    res.setHeader("Cache-Control", "no-store");
    const now = new Date();
    const [date] = kstRange(now);
    try {
      if (cache?.data.date === date && +now < cache.expiresAt) {
        res.json(cache.data);
        return;
      }
      if (running?.date !== date) {
        const fetch = queryDeals(getPool, predict, now);
        running = { date, fetch };
      }
      const { fetch } = running;
      try {
        const data = await fetch;
        if (running?.fetch === fetch) cache = { data, expiresAt: Date.now() + CACHE_TTL_MS };
        res.json(data);
      } finally {
        if (running?.fetch === fetch) running = null;
      }
    } catch (error) {
      console.error(`[dashboard] deal lookup failed: ${error.message}`);
      res.status(503).json({ error: "알짜매물을 계산하지 못했습니다. 잠시 후 다시 시도해 주세요." });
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

module.exports = { registerListingInsights, queryDeals };
