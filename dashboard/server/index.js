const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const http = require("http");
const https = require("https");
const { spawn } = require("child_process");
const express = require("express");
const cors = require("cors");
const mysql = require("mysql2/promise");
const { analyzePriceMarkets } = require("./price-statistics.cjs");
const { analyzeMarket } = require("./market-analytics.cjs");

const app = express();
const port = Number(process.env.PORT || 5050);
const repoRoot = path.resolve(__dirname, "..", "..");
const configPath = process.env.CRAWL_CONFIG_PATH || path.join(repoRoot, "crawl", "config.json");
const internationalCatalogPath = path.join(repoRoot, "docs", "international_sources.json");
const defaultDashboardPassword = "heavyequip";
const listingLinkCheckConcurrency = 6;
const listingLinkCheckTimeoutMs = 8000;
const listingLinkCheckSnippetBytes = 128 * 1024;
const supportedCrawlSites = new Set(["green_heavy"]);
const maxManualCrawlTasks = Math.max(1, Number(process.env.DASHBOARD_MAX_MANUAL_CRAWL_TASKS || 500) || 500);
const maxCrawlTaskAttempts = 3;
const staleRunningTaskSeconds = 15 * 60;
const internationalSourceSites = JSON.parse(fs.readFileSync(internationalCatalogPath, 'utf8')).sources.map(source => source.name);
const minimumInternationalPriceKrw = 10_000_000;
const predictionApiUrl = String(process.env.PREDICTION_API_URL || "http://127.0.0.1:5060").replace(/\/$/, "");
const predictionApiTimeoutMs = Math.min(
  Math.max(Number(process.env.PREDICTION_API_TIMEOUT_MS || 8000) || 8000, 1000),
  30000
);
const manualStartRequests = new Map();
const deletedPagePatterns = [
  /삭제된\s*(게시물|게시글|페이지|상품|매물)/i,
  /삭제되었(?:습니다)?/i,
  /존재하지\s*(?:않는|않습니다)/i,
  /찾을\s*수\s*없(?:습니다|는)/i,
  /페이지를\s*찾을\s*수/i,
  /없는\s*(게시물|게시글|상품|매물)/i,
  /게시글이\s*존재하지/i,
  /상품이\s*존재하지/i,
  /매물이\s*존재하지/i,
  /404\s*not\s*found/i,
  /page\s*not\s*found/i,
  /\bnot\s*found\b/i,
  /\bgone\b/i
];

app.use(cors());
app.use(express.json());

let pool;
let activeDbConfig;

function readRawConfig() {
  if (!fs.existsSync(configPath)) {
    return {};
  }
  return JSON.parse(fs.readFileSync(configPath, "utf8"));
}

function readMysqlConfig() {
  const raw = readRawConfig();
  const source = raw.mysql || raw;
  const connectTimeoutSeconds = Number(source.connect_timeout || 10);
  return {
    host: String(source.host || "127.0.0.1"),
    port: Number(source.port || 3306),
    user: String(source.user || "root"),
    password: String(source.password || ""),
    database: String(source.database || "heavyequip_scanner"),
    charset: String(source.charset || "utf8mb4"),
    waitForConnections: true,
    connectionLimit: 10,
    queueLimit: 0,
    dateStrings: true,
    connectTimeout: Math.max(1, connectTimeoutSeconds) * 1000
  };
}

function readInternationalCatalog() {
  return JSON.parse(fs.readFileSync(internationalCatalogPath, "utf8"));
}

function readDashboardPassword() {
  const raw = readRawConfig();
  return String(
    process.env.DASHBOARD_PASSWORD ||
      raw.dashboard?.password ||
      raw.dashboard_password ||
      defaultDashboardPassword
  );
}

function safePasswordEqual(input, expected) {
  const inputBuffer = Buffer.from(String(input || ""));
  const expectedBuffer = Buffer.from(String(expected || ""));
  if (!inputBuffer.length || inputBuffer.length !== expectedBuffer.length) {
    return false;
  }
  return crypto.timingSafeEqual(inputBuffer, expectedBuffer);
}

function isDashboardPasswordValid(password) {
  return safePasswordEqual(password, readDashboardPassword());
}

function requireDashboardAuth(req, res, next) {
  const password = req.get("x-dashboard-password") || "";
  if (!isDashboardPasswordValid(password)) {
    res.status(401).json({ error: "인증이 필요합니다." });
    return;
  }
  next();
}

function requestPredictionApi(endpoint, options = {}) {
  return new Promise((resolve, reject) => {
    const target = new URL(endpoint, `${predictionApiUrl}/`);
    const client = target.protocol === "https:" ? https : http;
    const body = options.body ? String(options.body) : "";
    const request = client.request(
      target,
      {
        method: options.method || "GET",
        headers: {
          accept: "application/json",
          ...(body
            ? {
                "content-type": "application/json",
                "content-length": Buffer.byteLength(body)
              }
            : {}),
          ...(options.headers || {})
        }
      },
      (response) => {
        const chunks = [];
        let responseBytes = 0;
        response.on("data", (chunk) => {
          responseBytes += chunk.length;
          if (responseBytes > 1024 * 1024) {
            request.destroy(new Error("prediction response is too large"));
            return;
          }
          chunks.push(chunk);
        });
        response.on("end", () => {
          const text = Buffer.concat(chunks).toString("utf8");
          let payload = {};
          try {
            payload = JSON.parse(text);
          } catch {
            payload = {};
          }
          resolve({ status: Number(response.statusCode || 502), payload });
        });
      }
    );
    request.setTimeout(predictionApiTimeoutMs, () => {
      const timeoutError = new Error("prediction request timed out");
      timeoutError.name = "AbortError";
      request.destroy(timeoutError);
    });
    request.on("error", reject);
    if (body) {
      request.write(body);
    }
    request.end();
  });
}

function predictionProxyStatus(status) {
  if (status >= 400 && status < 500) {
    return status;
  }
  return status >= 200 && status < 300 ? status : 503;
}

function predictionProxyPayload(status, payload) {
  if (status >= 500) {
    return { error: "가격 예측 모델을 현재 사용할 수 없습니다." };
  }
  return payload && typeof payload === "object" ? payload : { error: "가격 예측 응답이 올바르지 않습니다." };
}

function predictionProxyError(error) {
  return error?.name === "AbortError"
    ? "가격 예측 서버 응답 시간이 초과되었습니다."
    : "가격 예측 서버에 연결할 수 없습니다.";
}

function publicDbInfo(config) {
  return {
    database: config.database,
    host: config.host,
    port: config.port
  };
}

function getPool() {
  if (!pool) {
    activeDbConfig = readMysqlConfig();
    pool = mysql.createPool(activeDbConfig);
  }
  return pool;
}

function normalizeHttpUrl(value) {
  try {
    const url = new URL(String(value || "").trim());
    if (!["http:", "https:"].includes(url.protocol)) {
      return "";
    }
    return url.toString();
  } catch {
    return "";
  }
}

function csvCell(value) {
  const text = String(value ?? "");
  if (/[",\r\n]/.test(text)) {
    return `"${text.replace(/"/g, '""')}"`;
  }
  return text;
}

function listingLinksCsv(links) {
  const rows = ["매물 링크", ...links].map(csvCell);
  return `\uFEFF${rows.join("\r\n")}\r\n`;
}

function csvDownloadFilename(phone) {
  const normalizedPhone = normalizePhone(phone) || "unknown";
  const date = new Date().toISOString().slice(0, 10);
  return `owner-listing-links-${normalizedPhone}-${date}.csv`;
}

function attachmentDisposition(filename) {
  const fallback = filename.replace(/[^A-Za-z0-9._-]/g, "_");
  return `attachment; filename="${fallback}"; filename*=UTF-8''${encodeURIComponent(filename)}`;
}

function pageLooksDeleted(snippet) {
  const html = String(snippet || "").slice(0, listingLinkCheckSnippetBytes);
  const visibleText = html
    .replace(/<script[\s\S]*?<\/script>/gi, " ")
    .replace(/<style[\s\S]*?<\/style>/gi, " ")
    .replace(/<[^>]+>/g, " ")
    .replace(/&nbsp;|&#160;/gi, " ")
    .replace(/&amp;/gi, "&");
  const alertText = [...html.matchAll(/alert\s*\(\s*["'`]([^"'`]{0,180})["'`]\s*\)/gi)]
    .map((match) => match[1])
    .join(" ");
  const text = `${visibleText} ${alertText}`.replace(/\s+/g, " ");
  return deletedPagePatterns.some((pattern) => pattern.test(text));
}

async function readResponseSnippet(response, maxBytes) {
  if (!response.body || typeof response.body.getReader !== "function") {
    return (await response.text()).slice(0, maxBytes);
  }

  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;

  try {
    while (total < maxBytes) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      const chunk = Buffer.from(value);
      chunks.push(chunk);
      total += chunk.length;
    }
  } finally {
    await reader.cancel().catch(() => {});
  }

  return Buffer.concat(chunks, total).slice(0, maxBytes).toString("utf8");
}

async function fetchListingPageSnippet(link) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), listingLinkCheckTimeoutMs);
  try {
    const response = await fetch(link, {
      headers: {
        "user-agent":
          "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36",
        accept: "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "accept-language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7"
      },
      redirect: "follow",
      signal: controller.signal
    });
    const snippet = await readResponseSnippet(response, listingLinkCheckSnippetBytes);
    return {
      status: response.status,
      finalUrl: response.url,
      snippet
    };
  } finally {
    clearTimeout(timer);
  }
}

async function checkListingLink(link) {
  const normalizedLink = normalizeHttpUrl(link);
  if (!normalizedLink) {
    return { link, deleted: true, checkFailed: false, reason: "invalid_url" };
  }

  try {
    const result = await fetchListingPageSnippet(normalizedLink);
    if ([404, 410, 451].includes(result.status)) {
      return { link: normalizedLink, deleted: true, checkFailed: false, reason: `http_${result.status}` };
    }
    if (pageLooksDeleted(result.snippet)) {
      return { link: normalizedLink, deleted: true, checkFailed: false, reason: "deleted_text" };
    }
    return { link: normalizedLink, deleted: false, checkFailed: false, reason: `http_${result.status}` };
  } catch (error) {
    return {
      link: normalizedLink,
      deleted: false,
      checkFailed: true,
      reason: error.name === "AbortError" ? "timeout" : "check_failed"
    };
  }
}

async function mapWithConcurrency(items, concurrency, mapper) {
  const results = new Array(items.length);
  let nextIndex = 0;
  const workerCount = Math.min(Math.max(concurrency, 1), items.length);

  async function worker() {
    while (nextIndex < items.length) {
      const currentIndex = nextIndex;
      nextIndex += 1;
      results[currentIndex] = await mapper(items[currentIndex], currentIndex);
    }
  }

  await Promise.all(Array.from({ length: workerCount }, () => worker()));
  return results;
}

function siteShortName(record) {
  const source = record.source_site || record.origin || "";
  if (source.includes("그린")) {
    return "그린";
  }
  if (source.includes("Mascus")) {
    return "Mascus";
  }
  if (source.includes("Machineryline")) {
    return "Machineryline";
  }
  if (source.includes("Machinery Trader")) {
    return "Machinery Trader";
  }
  if (source.includes("IronPlanet")) {
    return "IronPlanet";
  }
  if (source.includes("Ritchie Bros")) {
    return "Ritchie Bros.";
  }
  if (source.includes("중기114")) {
    return "중기114";
  }
  try {
    const host = new URL(record.origin || record.detail_url || record.crawl_url).hostname;
    return host.replace(/^www\./, "").split(".")[0];
  } catch {
    return String(source || "-").slice(0, 12);
  }
}

function taskSiteName(record) {
  if (record.site_slug === "green_heavy") {
    return "그린중기";
  }
  if (record.site_slug === "mascus_korea") {
    return "Mascus";
  }
  if (record.site_slug === "junggi114") {
    return "중기114";
  }
  return record.site_slug || record.origin || "-";
}

function parseTime(value) {
  const text = String(value || "");
  if (!text) {
    return null;
  }
  const time = Date.parse(text);
  return Number.isFinite(time) ? time : null;
}

function parseYearMonth(value) {
  const text = String(value || "");
  const yearMatch = text.match(/(19|20)\d{2}/);
  if (!yearMatch) {
    return null;
  }
  const year = Number(yearMatch[0]);
  const afterYear = text.slice(yearMatch.index + yearMatch[0].length);
  const monthMatch = afterYear.match(/\D?(\d{1,2})/);
  const month = monthMatch ? Number(monthMatch[1]) : 1;
  if (!Number.isFinite(year) || !Number.isFinite(month) || month < 1 || month > 12) {
    return null;
  }
  return year * 100 + month;
}

function parseMonthParam(value, fallbackMonth) {
  const match = String(value || "").match(/^((?:19|20)\d{2})-(\d{2})$/);
  if (!match) {
    return null;
  }
  const year = Number(match[1]);
  const month = Number(match[2] || fallbackMonth);
  if (!Number.isFinite(year) || !Number.isFinite(month) || month < 1 || month > 12) {
    return null;
  }
  return year * 100 + month;
}

function parseHoursFromText(value) {
  const text = String(value || "");
  if (!text) {
    return null;
  }
  const pattern = /(\d{1,3}(?:[, ]?\d{3})+|\d{3,6})\s*(?:시간|hr|hrs|hour|hours|h\b)/gi;
  let match;
  while ((match = pattern.exec(text))) {
    const number = Number(match[1].replace(/[, ]/g, ""));
    // Flattened descriptions can join a year and meter ("2021 375 h").
    // Do not turn that ambiguous text into a multi-million-hour machine.
    if (!Number.isFinite(number) || number < 100 || number > 100000) {
      continue;
    }
    const context = text.slice(Math.max(0, match.index - 12), match.index + match[0].length + 16);
    if (number <= 24 && /상담|문의|친절/.test(context)) {
      continue;
    }
    return number;
  }
  return null;
}

function extractOperatingHours(record) {
  const raw = record.raw_json;
  if (raw) {
    try {
      const parsed = typeof raw === "string" ? JSON.parse(raw) : raw;
      const meter = parsed?.operating_hours;
      if (meter !== null && meter !== undefined && meter !== "") {
        const number = Number(meter);
        if (Number.isFinite(number) && number >= 0 && number <= 100000) {
          return number;
        }
      }
      const detail = parsed?.detail || {};
      const detailEntries = Object.entries(detail);
      const priority = detailEntries.filter(([key]) => /가동|운행|사용|시간/.test(key));
      for (const [_key, value] of [...priority, ...detailEntries]) {
        const hours = parseHoursFromText(value);
        if (hours !== null) {
          return hours;
        }
      }
    } catch {
      const hours = parseHoursFromText(raw);
      if (hours !== null) {
        return hours;
      }
    }
  }

  return (
    parseHoursFromText(record.description) ??
    parseHoursFromText(record.listing_name) ??
    parseHoursFromText(record.model_name)
  );
}

function normalizeRecord(record) {
  const postedValue = record.posted_at || record.posted_date;
  const crawledValue = record.crawled_at;
  const link = record.detail_url || record.crawl_url || "";
  const manufacturedYearMonthValue = parseYearMonth(record.manufactured_ym);
  const operatingHoursValue = extractOperatingHours(record);
  return {
    id: record.id,
    contentHash: record.content_hash || "",
    price: record.price || "",
    priceValue: record.price_krw == null ? null : Number(record.price_krw),
    displayName: record.listing_name || "-",
    modelName: record.model_norm || record.model_name || "",
    sourceSite: record.source_site || record.origin || "-",
    siteShort: siteShortName(record),
    postedDate: record.posted_date || (postedValue ? String(postedValue).slice(0, 10) : ""),
    postedAt: postedValue || "",
    postedAtMs: parseTime(postedValue),
    contact: record.contact || "",
    link,
    crawlUrl: record.crawl_url || "",
    categoryName: record.category_name || "",
    manufacturer: record.manufacturer || "",
    manufacturedYm: record.manufactured_ym || "",
    manufacturedYearMonthValue,
    operatingHoursValue,
    seller: record.seller || "",
    location: record.location || "",
    crawledAt: crawledValue || "",
    crawledAtMs: parseTime(crawledValue)
  };
}

function normalizePhone(value) {
  let digits = String(value || "").replace(/\D/g, "");
  if (digits.startsWith("82") && digits.length >= 11) {
    digits = `0${digits.slice(2)}`;
  }
  return digits;
}

function formatPhone(value) {
  const digits = normalizePhone(value);
  if (/^01\d{8,9}$/.test(digits)) {
    return digits.length === 11
      ? `${digits.slice(0, 3)}-${digits.slice(3, 7)}-${digits.slice(7)}`
      : `${digits.slice(0, 3)}-${digits.slice(3, 6)}-${digits.slice(6)}`;
  }
  if (/^0\d{8,10}$/.test(digits)) {
    return digits.length === 10
      ? `${digits.slice(0, 2)}-${digits.slice(2, 6)}-${digits.slice(6)}`
      : `${digits.slice(0, 3)}-${digits.slice(3, 7)}-${digits.slice(7)}`;
  }
  return digits || "-";
}

function extractPhoneNumbers(value) {
  const text = String(value || "");
  if (!text) {
    return [];
  }
  const matches = text.match(/(?:\+?82[-.\s]*)?0?\d{1,2}[-.\s]*\d{3,4}[-.\s]*\d{4}/g) || [];
  const phones = matches
    .map(normalizePhone)
    .filter((phone) => /^0\d{8,10}$/.test(phone))
    .filter((phone) => !/^0{9,11}$/.test(phone));
  return [...new Set(phones)];
}

function listingSelectSql() {
  return `
    SELECT
      id, content_hash, origin, source_site, crawl_url, detail_url, pid,
      category_code, category_name, listing_name, model_name, model_norm,
      description, price, price_krw, contact, posted_date, posted_at, crawled_at,
      manufacturer, manufactured_ym, location, seller, status, view_count, raw_json
    FROM listings
  `;
}

function normalizeTask(record) {
  const lastCrawledAt = record.success_at || record.updated_at || record.created_at || "";
  return {
    id: record.id,
    siteSlug: record.site_slug || "",
    siteName: taskSiteName(record),
    origin: record.origin || "",
    taskType: record.task_type || "",
    status: record.status || "",
    attempts: Number(record.attempts || 0),
    lastStatusCode: record.last_status_code == null ? null : Number(record.last_status_code),
    lastError: record.last_error || "",
    nextRunAt: record.next_run_at || "",
    successAt: record.success_at || "",
    updatedAt: record.updated_at || "",
    createdAt: record.created_at || "",
    lastCrawledAt,
    categoryCode: record.category_code || "",
    categoryName: record.category_name || "",
    page: record.page == null ? "" : String(record.page),
    link: record.url || ""
  };
}

function parseNumberParam(value) {
  if (value === undefined || value === null || value === "") {
    return null;
  }
  const number = Number(String(value).replace(/,/g, ""));
  return Number.isFinite(number) ? number : null;
}

function buildFilters(query) {
  const where = [];
  const params = [];
  const search = String(query.q || "").trim();
  const postedFrom = String(query.posted_from || "").trim();
  const postedTo = String(query.posted_to || "").trim();
  const priceMin = parseNumberParam(query.price_min);
  const priceMax = parseNumberParam(query.price_max);
  const sourceScope = String(query.source_scope || "all").trim();
  const sourceSite = String(query.source_site || "").trim();

  if (sourceScope === "international") {
    where.push(`source_site IN (${internationalSourceSites.map(() => "?").join(", ")})`);
    params.push(...internationalSourceSites);
  } else if (sourceScope === "domestic") {
    where.push(`source_site NOT IN (${internationalSourceSites.map(() => "?").join(", ")})`);
    params.push(...internationalSourceSites);
  }

  if (sourceSite) {
    where.push("source_site = ?");
    params.push(sourceSite);
  }

  if (search) {
    const like = `%${search}%`;
    const fields = [
      "listing_name",
      "model_name",
      "model_norm",
      "description",
      "price",
      "contact",
      "source_site",
      "origin",
      "category_name",
      "manufacturer",
      "seller",
      "location"
    ];
    where.push(`(${fields.map((field) => `COALESCE(${field}, '') LIKE ?`).join(" OR ")})`);
    params.push(...fields.map(() => like));
  }

  if (/^\d{4}-\d{2}-\d{2}$/.test(postedFrom)) {
    where.push("posted_date IS NOT NULL AND posted_date >= ?");
    params.push(postedFrom);
  }

  if (/^\d{4}-\d{2}-\d{2}$/.test(postedTo)) {
    where.push("posted_date IS NOT NULL AND posted_date <= ?");
    params.push(postedTo);
  }

  if (priceMin !== null) {
    where.push("price_krw IS NOT NULL AND price_krw >= ?");
    params.push(priceMin);
  }

  if (priceMax !== null) {
    where.push("price_krw IS NOT NULL AND price_krw <= ?");
    params.push(priceMax);
  }

  return {
    whereSql: where.length ? `WHERE ${where.join(" AND ")}` : "",
    params
  };
}

function buildRangeFilters(query) {
  return {
    manufacturedFrom: parseMonthParam(query.manufactured_from, 1),
    manufacturedTo: parseMonthParam(query.manufactured_to, 12),
    hoursMin: parseNumberParam(query.hours_min),
    hoursMax: parseNumberParam(query.hours_max)
  };
}

function matchesRangeFilters(item, filters) {
  if (filters.manufacturedFrom !== null) {
    if (item.manufacturedYearMonthValue === null || item.manufacturedYearMonthValue < filters.manufacturedFrom) {
      return false;
    }
  }
  if (filters.manufacturedTo !== null) {
    if (item.manufacturedYearMonthValue === null || item.manufacturedYearMonthValue > filters.manufacturedTo) {
      return false;
    }
  }
  if (filters.hoursMin !== null) {
    if (item.operatingHoursValue === null || item.operatingHoursValue < filters.hoursMin) {
      return false;
    }
  }
  if (filters.hoursMax !== null) {
    if (item.operatingHoursValue === null || item.operatingHoursValue > filters.hoursMax) {
      return false;
    }
  }
  return true;
}

function orderSql(sort) {
  const orders = {
    posted_desc: "posted_at IS NULL ASC, posted_at DESC, posted_date DESC, crawled_at DESC, id DESC",
    posted_asc: "posted_at IS NULL ASC, posted_at ASC, posted_date ASC, crawled_at DESC, id DESC",
    price_desc: "price_krw IS NULL ASC, price_krw DESC, posted_at DESC, id DESC",
    price_asc: "price_krw IS NULL ASC, price_krw ASC, posted_at DESC, id DESC"
  };
  return orders[sort] || orders.posted_desc;
}

function sortListings(items, sort) {
  const sorted = [...items];
  sorted.sort((a, b) => {
    if (sort === "price_desc") {
      return (b.priceValue || -1) - (a.priceValue || -1) || (b.postedAtMs || 0) - (a.postedAtMs || 0);
    }
    if (sort === "price_asc") {
      return (
        (a.priceValue ?? Number.MAX_SAFE_INTEGER) - (b.priceValue ?? Number.MAX_SAFE_INTEGER) ||
        (b.postedAtMs || 0) - (a.postedAtMs || 0)
      );
    }
    if (sort === "posted_asc") {
      return (a.postedAtMs || 0) - (b.postedAtMs || 0) || (b.crawledAtMs || 0) - (a.crawledAtMs || 0);
    }
    return (b.postedAtMs || 0) - (a.postedAtMs || 0) || (b.crawledAtMs || 0) - (a.crawledAtMs || 0);
  });
  return sorted;
}

async function queryListings(filters) {
  const db = getPool();
  const { whereSql, params } = buildFilters(filters);
  const limit = Math.min(Math.max(Number(filters.limit || 50), 1), 100);
  const offset = Math.max(Number(filters.offset || 0), 0);
  const sort = orderSql(filters.sort);
  const rangeFilters = buildRangeFilters(filters);
  const hasRangeFilters = Object.values(rangeFilters).some((value) => value !== null);

  const [statsRows] = await db.execute(
    "SELECT COUNT(*) AS databaseTotal, COUNT(price_krw) AS pricedTotal, MAX(posted_date) AS latestPostedDate FROM listings"
  );
  const [sourceRows] = await db.execute(
    `
      SELECT source_site AS sourceSite, COUNT(*) AS listingCount
      FROM listings
      WHERE source_site IS NOT NULL AND TRIM(source_site) <> ''
      GROUP BY source_site
      ORDER BY listingCount DESC, source_site ASC
    `
  );
  const [countRows] = await db.execute(
    `SELECT COUNT(*) AS filteredTotal FROM listings ${whereSql}`,
    params
  );
  let filteredItems;
  let filteredTotal = Number(countRows[0]?.filteredTotal || 0);
  if (hasRangeFilters) {
    const [rows] = await db.execute(
      `${listingSelectSql()} ${whereSql} ORDER BY ${sort} LIMIT 50000`,
      params
    );
    const allFiltered = sortListings(
      rows.map(normalizeRecord).filter((item) => matchesRangeFilters(item, rangeFilters)),
      filters.sort
    );
    filteredTotal = allFiltered.length;
    filteredItems = allFiltered.slice(offset, offset + limit);
  } else {
    const [rows] = await db.execute(
      `${listingSelectSql()} ${whereSql} ORDER BY ${sort} LIMIT ${limit} OFFSET ${offset}`,
      params
    );
    filteredItems = rows.map(normalizeRecord);
  }

  const stats = statsRows[0] || {};
  const nextOffset = offset + filteredItems.length;
  return {
    generatedAt: new Date().toISOString(),
    db: publicDbInfo(activeDbConfig),
    limit,
    total: filteredTotal,
    databaseTotal: Number(stats.databaseTotal || 0),
    pricedTotal: Number(stats.pricedTotal || 0),
    latestPostedDate: stats.latestPostedDate || "",
    sourceSites: sourceRows.map((row) => ({
      value: row.sourceSite,
      label: siteShortName({ source_site: row.sourceSite }),
      count: Number(row.listingCount || 0),
      international: internationalSourceSites.includes(row.sourceSite)
    })),
    offset,
    nextOffset,
    hasMore: nextOffset < filteredTotal,
    items: filteredItems
  };
}

async function fetchOwnerSourceRows() {
  const db = getPool();
  const [rows] = await db.execute(
    `
      ${listingSelectSql()}
      WHERE contact IS NOT NULL AND TRIM(contact) <> ''
      ORDER BY posted_at DESC, posted_date DESC, crawled_at DESC, id DESC
      LIMIT 50000
    `
  );
  return rows;
}

function addOwnerListing(owner, row) {
  if (owner.listingIds.has(row.id)) {
    return;
  }
  owner.listingIds.add(row.id);
  owner.listingCount += 1;
  if (row.seller) {
    owner.sellers.add(row.seller);
  }
  if (row.source_site) {
    owner.sites.add(siteShortName(row));
  }
  const posted = row.posted_at || row.posted_date || "";
  const crawled = row.crawled_at || "";
  if (posted && (!owner.latestPostedAt || String(posted) > String(owner.latestPostedAt))) {
    owner.latestPostedAt = posted;
  }
  if (crawled && (!owner.latestCrawledAt || String(crawled) > String(owner.latestCrawledAt))) {
    owner.latestCrawledAt = crawled;
  }
}

async function queryOwners(filters) {
  const search = String(filters.q || "").trim().toLowerCase();
  const limit = Math.min(Math.max(Number(filters.limit || 1000), 1), 5000);
  const owners = new Map();
  const rows = await fetchOwnerSourceRows();
  let listingWithPhoneCount = 0;

  for (const row of rows) {
    const phones = extractPhoneNumbers(row.contact);
    if (!phones.length) {
      continue;
    }
    listingWithPhoneCount += 1;
    for (const phone of phones) {
      if (!owners.has(phone)) {
        owners.set(phone, {
          phone,
          displayPhone: formatPhone(phone),
          listingCount: 0,
          listingIds: new Set(),
          sellers: new Set(),
          sites: new Set(),
          latestPostedAt: "",
          latestCrawledAt: ""
        });
      }
      addOwnerListing(owners.get(phone), row);
    }
  }

  let items = [...owners.values()].map((owner) => ({
    phone: owner.phone,
    displayPhone: owner.displayPhone,
    listingCount: owner.listingCount,
    sellerNames: [...owner.sellers].slice(0, 3),
    sourceSites: [...owner.sites].slice(0, 4),
    latestPostedAt: owner.latestPostedAt,
    latestCrawledAt: owner.latestCrawledAt
  }));

  if (search) {
    items = items.filter((owner) => {
      const target = [
        owner.phone,
        owner.displayPhone,
        ...owner.sellerNames,
        ...owner.sourceSites
      ].join(" ").toLowerCase();
      return target.includes(search);
    });
  }

  items.sort((a, b) => b.listingCount - a.listingCount || String(b.latestPostedAt).localeCompare(a.latestPostedAt));

  return {
    generatedAt: new Date().toISOString(),
    db: publicDbInfo(activeDbConfig),
    total: items.length,
    listingWithPhoneCount,
    maxListingCount: items[0]?.listingCount || 0,
    items: items.slice(0, limit)
  };
}

async function queryOwnerListings(phoneParam) {
  const phone = normalizePhone(phoneParam);
  if (!/^0\d{8,10}$/.test(phone)) {
    return {
      generatedAt: new Date().toISOString(),
      db: publicDbInfo(activeDbConfig),
      phone,
      displayPhone: formatPhone(phone),
      total: 0,
      items: []
    };
  }

  const rows = await fetchOwnerSourceRows();
  const matched = [];
  const seen = new Set();
  for (const row of rows) {
    if (!extractPhoneNumbers(row.contact).includes(phone) || seen.has(row.id)) {
      continue;
    }
    seen.add(row.id);
    matched.push(row);
  }
  const items = sortListings(matched.map(normalizeRecord), "posted_desc");

  return {
    generatedAt: new Date().toISOString(),
    db: publicDbInfo(activeDbConfig),
    phone,
    displayPhone: formatPhone(phone),
    total: items.length,
    items
  };
}

async function queryOwnerListingLinkExport(phoneParam) {
  const ownerListings = await queryOwnerListings(phoneParam);
  const links = [];
  const seen = new Set();

  for (const item of ownerListings.items) {
    const link = normalizeHttpUrl(item.link);
    if (!link || seen.has(link)) {
      continue;
    }
    seen.add(link);
    links.push(link);
  }

  const checks = await mapWithConcurrency(links, listingLinkCheckConcurrency, checkListingLink);
  const availableLinks = checks.filter((check) => !check.deleted).map((check) => check.link);

  return {
    ...ownerListings,
    originalLinkCount: links.length,
    checkedLinkCount: checks.length,
    skippedDeletedCount: checks.filter((check) => check.deleted).length,
    failedCheckCount: checks.filter((check) => check.checkFailed).length,
    links: availableLinks
  };
}

async function tableExists(tableName) {
  const db = getPool();
  const [rows] = await db.execute(
    `
      SELECT COUNT(*) AS cnt
      FROM information_schema.TABLES
      WHERE TABLE_SCHEMA = ?
        AND TABLE_NAME = ?
    `,
    [activeDbConfig.database, tableName]
  );
  return Number(rows?.[0]?.cnt || 0) > 0;
}

async function queryInternationalSources() {
  const catalog = readInternationalCatalog();
  const listingStats = new Map();
  const tasksBySite = new Map();
  const syncBySite = new Map();
  const extensionsByStream = new Map();
  let databaseAvailable = true;

  try {
    const db = getPool();
    const [listingRows] = await db.execute(
      `
        SELECT source_site AS sourceSite, origin, COUNT(*) AS listingCount,
               MAX(crawled_at) AS latestCrawledAt, MIN(posted_at) AS oldestPostedAt
        FROM listings
        GROUP BY source_site, origin
      `
    );
    for (const row of listingRows) {
      listingStats.set(String(row.sourceSite || "").toLowerCase(), row);
      listingStats.set(String(row.origin || "").toLowerCase(), row);
    }

    if (await tableExists("crawl_tasks")) {
      const [taskRows] = await db.execute(
        `
          SELECT site_slug AS siteSlug, status, COUNT(*) AS count, MAX(updated_at) AS latestTaskAt
          FROM crawl_tasks
          GROUP BY site_slug, status
        `
      );
      for (const row of taskRows) {
        const current = tasksBySite.get(row.siteSlug) || { total: 0, byStatus: {}, latestTaskAt: "" };
        current.total += Number(row.count || 0);
        current.byStatus[row.status] = Number(row.count || 0);
        if (row.latestTaskAt && (!current.latestTaskAt || String(row.latestTaskAt) > String(current.latestTaskAt))) {
          current.latestTaskAt = row.latestTaskAt;
        }
        tasksBySite.set(row.siteSlug, current);
      }
    }

    if (await tableExists("source_sync_state")) {
      if (await tableExists("source_sync_extensions")) {
        const [extensions] = await db.execute(`
          SELECT site_slug AS siteSlug, stream_key AS streamKey, expansion_key AS expansionKey,
                 baseline_count AS baselineCount, target_count AS targetCount
          FROM source_sync_extensions ORDER BY created_at ASC
        `);
        for (const extension of extensions) extensionsByStream.set(`${extension.siteSlug}:${extension.streamKey}`, extension);
      }
      const [syncRows] = await db.execute(
        `
          SELECT site_slug AS siteSlug, stream_key AS streamKey, direction, status,
                 next_cursor AS nextCursor, last_success_cursor AS lastSuccessCursor,
                 newest_seen_at AS newestSeenAt, oldest_seen_at AS oldestSeenAt,
                 item_count AS itemCount, request_count AS requestCount,
                 stop_reason AS stopReason, last_error AS lastError, updated_at AS updatedAt,
                 IS_USED_LOCK(CONCAT('scanner:international:', site_slug)) IS NOT NULL AS collectorRunning
          FROM source_sync_state
          ORDER BY site_slug, stream_key
        `
      );
      for (const row of syncRows) {
        if (!syncBySite.has(row.siteSlug)) {
          syncBySite.set(row.siteSlug, []);
        }
        const extension = extensionsByStream.get(`${row.siteSlug}:${row.streamKey}`);
        syncBySite.get(row.siteSlug).push({ ...row, extension: extension ? {
          ...extension, additionalCount: Math.max(0, Number(row.itemCount) - Number(extension.baselineCount)),
          additionalTarget: Number(extension.targetCount) - Number(extension.baselineCount)
        } : null });
      }
    }
  } catch (error) {
    databaseAvailable = false;
    console.warn(`[dashboard] international catalog loaded without DB stats: ${error.message}`);
  }

  const sources = (catalog.sources || []).map((source) => {
    const listingStat =
      listingStats.get(String(source.name || "").toLowerCase()) ||
      listingStats.get(String(source.baseUrl || "").toLowerCase()) ||
      {};
    return {
      ...source,
      collectionEnabled: source.readiness === "collection_enabled",
      stats: {
        listingCount: Number(listingStat.listingCount || 0),
        latestCrawledAt: listingStat.latestCrawledAt || "",
        oldestPostedAt: listingStat.oldestPostedAt || "",
        tasks: tasksBySite.get(source.slug) || { total: 0, byStatus: {}, latestTaskAt: "" },
        syncStreams: syncBySite.get(source.slug) || []
      }
    };
  });

  return {
    generatedAt: new Date().toISOString(),
    updatedAt: catalog.updatedAt,
    databaseAvailable,
    requestPolicy: catalog.requestPolicy,
    summary: {
      sourceCount: sources.length,
      parserReadyCount: sources.filter((source) => source.readiness === "collection_enabled").length,
      enabledCount: sources.filter((source) => source.collectionEnabled).length,
      listingCount: sources.reduce((sum, source) => sum + source.stats.listingCount, 0)
    },
    sources
  };
}

function parseRawJson(value) {
  if (!value) return {};
  if (typeof value === "object" && !Buffer.isBuffer(value)) return value;
  try {
    return JSON.parse(String(value));
  } catch {
    return {};
  }
}

function countryLabelFromCode(value) {
  const original = String(value || "").trim().toUpperCase();
  if (!/^[A-Z]{2}$/.test(original)) return "";
  const code = original === "UK" ? "GB" : original;
  try {
    return new Intl.DisplayNames(["ko"], { type: "region" }).of(code) || original;
  } catch {
    return original;
  }
}

function buildCountryNameMap() {
  const result = new Map();
  const english = new Intl.DisplayNames(["en"], { type: "region" });
  const korean = new Intl.DisplayNames(["ko"], { type: "region" });
  for (let first = 65; first <= 90; first += 1) {
    for (let second = 65; second <= 90; second += 1) {
      const code = String.fromCharCode(first, second);
      const englishName = english.of(code);
      const koreanName = korean.of(code);
      if (englishName && koreanName && englishName !== code && koreanName !== code) {
        result.set(englishName.toLowerCase(), koreanName);
      }
    }
  }
  const aliases = {
    usa: "US",
    "u.s.a.": "US",
    "u.s.": "US",
    uk: "GB",
    uae: "AE",
    "south korea": "KR",
    "czech republic": "CZ",
    turkey: "TR",
    turkiye: "TR",
    türkiye: "TR",
  };
  for (const [name, code] of Object.entries(aliases)) {
    result.set(name, countryLabelFromCode(code));
  }
  return result;
}

const COUNTRY_NAME_TO_KOREAN = buildCountryNameMap();

function canonicalCountryLabel(value) {
  const text = String(value || "").trim();
  if (!text) return "";
  return countryLabelFromCode(text) || COUNTRY_NAME_TO_KOREAN.get(text.toLowerCase()) || text;
}

function listingCountry(row) {
  const raw = parseRawJson(row.raw_json);
  const source = raw.source && typeof raw.source === "object" ? raw.source : {};
  const explicit =
    source.locationCountryCode || source.countryCode || source.country ||
    raw.locationCountryCode || raw.countryCode || raw.country;
  const explicitCode = countryLabelFromCode(explicit);
  if (explicitCode) return explicitCode;
  if (explicit) return canonicalCountryLabel(explicit);

  const location = String(row.location || source.location || "").trim();
  if (!location) return "국가 미상";
  const parts = location.split(",").map((part) => part.trim()).filter(Boolean);
  const trailingCode = countryLabelFromCode(parts.at(-1));
  if (trailingCode) return trailingCode;
  return canonicalCountryLabel(parts[0]) || "국가 미상";
}

function aggregatePrices(rows, keySelector) {
  const groups = new Map();
  for (const row of rows) {
    const label = String(keySelector(row) || "").trim();
    const price = Number(row.price_krw);
    if (!label || !Number.isFinite(price)) continue;
    const group = groups.get(label) || { label, count: 0, total: 0, minimum: price, maximum: price };
    group.count += 1;
    group.total += price;
    group.minimum = Math.min(group.minimum, price);
    group.maximum = Math.max(group.maximum, price);
    groups.set(label, group);
  }
  return [...groups.values()]
    .map((group) => ({
      label: group.label,
      count: group.count,
      averagePriceKrw: Math.round(group.total / group.count),
      minimumPriceKrw: group.minimum,
      maximumPriceKrw: group.maximum
    }))
    .sort((a, b) => b.count - a.count || b.averagePriceKrw - a.averagePriceKrw || a.label.localeCompare(b.label, "ko"));
}

let marketRowsCache = { expiresAt: 0, rows: [] };
let marketRowsInFlight = null;

async function queryInternationalPriceAnalytics(filters = {}, analyze = analyzeMarket) {
  if (marketRowsCache.expiresAt > Date.now()) {
    return analyze(marketRowsCache.rows, filters);
  }
  if (marketRowsInFlight) {
    return analyze(await marketRowsInFlight, filters);
  }
  const db = getPool();
  const placeholders = internationalSourceSites.map(() => "?").join(", ");
  marketRowsInFlight = db.execute(
    `
      SELECT id, source_site, model_name, model_norm, listing_name, location,
             category_name, manufactured_ym, detail_url,
             price_krw, posted_date, posted_at, raw_json
      FROM listings
      WHERE source_site IN (${placeholders})
        AND price_krw IS NOT NULL
        AND price_krw >= ?
      ORDER BY posted_at DESC, posted_date DESC, id DESC
    `,
    [...internationalSourceSites, minimumInternationalPriceKrw]
  ).then(([rows]) => {
    const compact = rows.map((row) => {
      const country = listingCountry(row);
      const { raw_json, ...fields } = row;
      return { ...fields, country };
    });
    marketRowsCache = { expiresAt: Date.now() + 15000, rows: compact };
    return compact;
  }).finally(() => { marketRowsInFlight = null; });
  return analyze(await marketRowsInFlight, filters);
}

function parseTaskIds(value) {
  const source = Array.isArray(value) ? value : [];
  const ids = [];
  for (const item of source) {
    const id = Number(item);
    if (Number.isSafeInteger(id) && id > 0 && !ids.includes(id)) {
      ids.push(id);
    }
  }
  return ids;
}

function sqlPlaceholders(values) {
  return values.map(() => "?").join(",");
}

function groupTaskIdsBySite(rows) {
  const groups = new Map();
  for (const row of rows) {
    const siteSlug = row.site_slug || "";
    if (!groups.has(siteSlug)) {
      groups.set(siteSlug, []);
    }
    groups.get(siteSlug).push(Number(row.id));
  }
  return groups;
}

function manualCrawlerSleepSeconds() {
  const value = Number(process.env.DASHBOARD_MANUAL_CRAWL_SLEEP || 1.5);
  return Number.isFinite(value) && value >= 0 ? String(value) : "1.5";
}

function markManualStartRequests(taskIds, ownerId) {
  const requestedAt = new Date().toISOString();
  for (const taskId of taskIds) {
    manualStartRequests.set(Number(taskId), {
      ownerId,
      requestedAt,
      heartbeatAt: requestedAt
    });
  }
}

function touchManualStartRequests(taskIds, ownerId) {
  const heartbeatAt = new Date().toISOString();
  for (const taskId of taskIds) {
    const request = manualStartRequests.get(Number(taskId));
    if (request?.ownerId === ownerId) {
      request.heartbeatAt = heartbeatAt;
    }
  }
}

function clearManualStartRequests(taskIds, ownerId) {
  for (const taskId of taskIds) {
    const request = manualStartRequests.get(Number(taskId));
    if (request?.ownerId === ownerId) {
      manualStartRequests.delete(Number(taskId));
    }
  }
}

function normalizeTaskWithManualStart(record) {
  const task = normalizeTask(record);
  const taskId = Number(record.id);
  if (record.status !== "pending") {
    manualStartRequests.delete(taskId);
    return task;
  }
  const request = manualStartRequests.get(taskId);
  if (request?.requestedAt) {
    task.manualStartRequestedAt = request.requestedAt;
  }
  return task;
}

function pruneStaleManualStartRequests(nowMs = Date.now()) {
  const cutoffMs = nowMs - staleRunningTaskSeconds * 1000;
  let removedCount = 0;
  for (const [taskId, request] of manualStartRequests.entries()) {
    const heartbeatAtMs = Date.parse(request?.heartbeatAt || request?.requestedAt || "");
    if (!Number.isFinite(heartbeatAtMs) || heartbeatAtMs <= cutoffMs) {
      manualStartRequests.delete(taskId);
      removedCount += 1;
    }
  }
  return removedCount;
}

async function recoverStaleCrawlerTasks() {
  const db = getPool();
  if (!(await tableExists("crawl_tasks"))) {
    return 0;
  }
  const [result] = await db.execute(
    `
      UPDATE crawl_tasks
      SET status=IF(attempts >= ?, 'failed', 'pending'),
          attempts=attempts + 1,
          last_status_code=NULL,
          last_error=COALESCE(last_error, 'crawler stopped before task completion'),
          next_run_at=NULL,
          updated_at=CURRENT_TIMESTAMP
      WHERE status='running'
        AND updated_at <= DATE_SUB(CURRENT_TIMESTAMP, INTERVAL ? SECOND)
    `,
    [maxCrawlTaskAttempts - 1, staleRunningTaskSeconds]
  );
  return Number(result.affectedRows || 0);
}

function spawnCrawler(siteSlug, taskIds, ownerId) {
  const pythonBin = process.env.CRAWL_PYTHON_BIN || "python3";
  const mode = process.env.DASHBOARD_MANUAL_CRAWL_MODE || "all";
  const args = [
    path.join(repoRoot, "crawl", "interface.py"),
    "--site",
    siteSlug,
    "--mode",
    mode,
    "--sleep",
    manualCrawlerSleepSeconds(),
    "--config",
    configPath
  ];
  const child = spawn(pythonBin, args, {
    cwd: repoRoot,
    env: {
      ...process.env,
      CRAWL_TASK_IDS: taskIds.join(","),
      PYTHONUNBUFFERED: "1"
    },
    stdio: ["ignore", "pipe", "pipe"]
  });

  const prefix = `[crawler:${siteSlug}:${child.pid || "pending"}]`;
  child.stdout?.on("data", (chunk) => {
    touchManualStartRequests(taskIds, ownerId);
    const text = chunk.toString().trimEnd();
    if (text) {
      console.log(`${prefix} ${text}`);
    }
  });
  child.stderr?.on("data", (chunk) => {
    touchManualStartRequests(taskIds, ownerId);
    const text = chunk.toString().trimEnd();
    if (text) {
      console.error(`${prefix} ${text}`);
    }
  });
  child.on("error", (error) => {
    clearManualStartRequests(taskIds, ownerId);
    console.error(`${prefix} spawn failed: ${error.message}`);
  });
  child.on("exit", (code, signal) => {
    clearManualStartRequests(taskIds, ownerId);
    console.log(`${prefix} exited code=${code} signal=${signal || "-"}`);
  });

  return {
    siteSlug,
    pid: child.pid || null,
    taskCount: taskIds.length
  };
}

async function startCrawlTasks(taskIds) {
  const db = getPool();
  if (!(await tableExists("crawl_tasks"))) {
    return {
      generatedAt: new Date().toISOString(),
      selectedTaskCount: taskIds.length,
      pendingTaskCount: 0,
      startedTaskCount: 0,
      unsupportedTaskCount: 0,
      runs: []
    };
  }

  const [rows] = await db.execute(
    `
      SELECT id, site_slug, status, attempts
      FROM crawl_tasks
      WHERE id IN (${sqlPlaceholders(taskIds)})
    `,
    taskIds
  );
  const exhaustedTaskIds = rows
    .filter((row) => row.status === "pending" && Number(row.attempts || 0) >= maxCrawlTaskAttempts)
    .map((row) => Number(row.id));
  if (exhaustedTaskIds.length) {
    await db.execute(
      `
        UPDATE crawl_tasks
        SET status='failed', next_run_at=NULL, updated_at=CURRENT_TIMESTAMP
        WHERE id IN (${sqlPlaceholders(exhaustedTaskIds)})
          AND status='pending'
          AND attempts >= ?
      `,
      [...exhaustedTaskIds, maxCrawlTaskAttempts]
    );
  }
  const pendingRows = rows.filter(
    (row) => row.status === "pending" && Number(row.attempts || 0) < maxCrawlTaskAttempts
  );
  const supportedRows = pendingRows.filter((row) => supportedCrawlSites.has(row.site_slug));
  const unsupportedTaskCount = pendingRows.length - supportedRows.length;
  const alreadyRequestedRows = supportedRows.filter((row) => manualStartRequests.has(Number(row.id)));
  const startableRows = supportedRows.filter((row) => !manualStartRequests.has(Number(row.id)));
  const supportedTaskIds = startableRows.map((row) => Number(row.id));

  if (!supportedTaskIds.length) {
    return {
      generatedAt: new Date().toISOString(),
      selectedTaskCount: taskIds.length,
      pendingTaskCount: pendingRows.length,
      startedTaskCount: 0,
      unsupportedTaskCount,
      alreadyRequestedTaskCount: alreadyRequestedRows.length,
      startedTaskIds: [],
      runs: []
    };
  }

  const runDefinitions = [...groupTaskIdsBySite(startableRows).entries()].map(
    ([siteSlug, siteTaskIds]) => ({
      siteSlug,
      siteTaskIds,
      ownerId: crypto.randomUUID()
    })
  );
  for (const run of runDefinitions) {
    markManualStartRequests(run.siteTaskIds, run.ownerId);
  }
  try {
    await db.execute(
      `
        UPDATE crawl_tasks
        SET next_run_at=NULL,
            last_status_code=NULL,
            last_error=NULL,
            updated_at=CURRENT_TIMESTAMP
        WHERE id IN (${sqlPlaceholders(supportedTaskIds)})
          AND status = 'pending'
          AND attempts < ${maxCrawlTaskAttempts}
      `,
      supportedTaskIds
    );
  } catch (error) {
    for (const run of runDefinitions) {
      clearManualStartRequests(run.siteTaskIds, run.ownerId);
    }
    throw error;
  }
  const runs = runDefinitions.map((run) =>
    spawnCrawler(run.siteSlug, run.siteTaskIds, run.ownerId)
  );

  return {
    generatedAt: new Date().toISOString(),
    selectedTaskCount: taskIds.length,
    pendingTaskCount: pendingRows.length,
    startedTaskCount: supportedTaskIds.length,
    unsupportedTaskCount,
    alreadyRequestedTaskCount: alreadyRequestedRows.length,
    startedTaskIds: supportedTaskIds,
    runs
  };
}

async function queryCrawlTasks(filters) {
  const db = getPool();
  const limit = Math.min(Math.max(Number(filters.limit || 500), 1), 2000);
  const status = String(filters.status || "").trim();
  const site = String(filters.site || "").trim();
  const search = String(filters.q || "").trim();
  const where = [];
  const params = [];

  if (!(await tableExists("crawl_tasks"))) {
    return {
      generatedAt: new Date().toISOString(),
      db: publicDbInfo(activeDbConfig),
      total: 0,
      statusCounts: [],
      siteCounts: [],
      latestTaskAt: "",
      items: []
    };
  }

  await db.execute(
    `
      UPDATE crawl_tasks
      SET status='failed', next_run_at=NULL, updated_at=CURRENT_TIMESTAMP
      WHERE status='pending' AND attempts >= ?
    `,
    [maxCrawlTaskAttempts]
  );

  if (status) {
    where.push("status = ?");
    params.push(status);
  }

  if (site) {
    where.push("site_slug = ?");
    params.push(site);
  }

  if (search) {
    const like = `%${search}%`;
    where.push(
      "(COALESCE(site_slug, '') LIKE ? OR COALESCE(origin, '') LIKE ? OR COALESCE(category_name, '') LIKE ? OR COALESCE(url, '') LIKE ?)"
    );
    params.push(like, like, like, like);
  }

  const whereSql = where.length ? `WHERE ${where.join(" AND ")}` : "";
  const [summaryRows] = await db.execute(
    `
      SELECT
        COUNT(*) AS total,
        MAX(COALESCE(success_at, updated_at, created_at)) AS latestTaskAt
      FROM crawl_tasks
      ${whereSql}
    `,
    params
  );
  const [statusRows] = await db.execute(
    `
      SELECT status, COUNT(*) AS count
      FROM crawl_tasks
      ${whereSql}
      GROUP BY status
      ORDER BY count DESC, status ASC
    `,
    params
  );
  const [siteRows] = await db.execute(
    `
      SELECT site_slug, COUNT(*) AS count, MAX(COALESCE(success_at, updated_at, created_at)) AS latestTaskAt
      FROM crawl_tasks
      ${whereSql}
      GROUP BY site_slug
      ORDER BY count DESC, site_slug ASC
    `,
    params
  );
  const [rows] = await db.execute(
    `
      SELECT
        id, site_slug, origin, task_type, url, category_code, category_name, page,
        status, attempts, last_status_code, last_error, next_run_at, success_at,
        created_at, updated_at
      FROM crawl_tasks
      ${whereSql}
      ORDER BY
        FIELD(status, 'running', 'pending', 'failed', 'done') ASC,
        COALESCE(next_run_at, success_at, updated_at, created_at) DESC,
        id DESC
      LIMIT ${limit}
    `,
    params
  );

  const summary = summaryRows[0] || {};
  return {
    generatedAt: new Date().toISOString(),
    db: publicDbInfo(activeDbConfig),
    total: Number(summary.total || 0),
    latestTaskAt: summary.latestTaskAt || "",
    statusCounts: statusRows.map((row) => ({
      status: row.status || "-",
      count: Number(row.count || 0)
    })),
    siteCounts: siteRows.map((row) => ({
      siteSlug: row.site_slug || "",
      siteName: taskSiteName(row),
      count: Number(row.count || 0),
      latestTaskAt: row.latestTaskAt || ""
    })),
    items: rows.map(normalizeTaskWithManualStart)
  };
}

app.post("/api/auth/verify", (req, res) => {
  const password = req.body?.password || "";
  if (!isDashboardPasswordValid(password)) {
    res.status(401).json({ ok: false, error: "비밀번호가 올바르지 않습니다." });
    return;
  }
  res.json({ ok: true, expiresInSeconds: 24 * 60 * 60 });
});

app.use("/api", requireDashboardAuth);
require("./specifications.cjs").registerSpecifications(app);
require("./construction-businesses.cjs").registerConstructionBusinesses(app, getPool);
require("./focus-scan.cjs").registerFocusScan(app, getPool);
require("./deals.cjs").registerListingInsights(app, getPool, requestPredictionApi);

app.get("/api/prediction/models", async (req, res) => {
  const query = String(req.query.q || "").trim().slice(0, 100);
  const parsedLimit = Number(req.query.limit || 12);
  const limit = Number.isInteger(parsedLimit) ? Math.min(Math.max(parsedLimit, 1), 20) : 12;
  const params = new URLSearchParams({ q: query, limit: String(limit) });

  try {
    const upstream = await requestPredictionApi(`/models?${params.toString()}`);
    res.setHeader("Cache-Control", "no-store");
    res
      .status(predictionProxyStatus(upstream.status))
      .json(predictionProxyPayload(upstream.status, upstream.payload));
  } catch (error) {
    console.error(`[dashboard] prediction model lookup failed: ${error.message}`);
    res.status(503).json({ error: predictionProxyError(error) });
  }
});

app.post("/api/prediction/price", async (req, res) => {
  const suggestionId = String(req.body?.suggestionId || "").trim();
  const modelVersion = String(req.body?.modelVersion || "").trim();
  const manufacturedYear = Number(req.body?.manufacturedYear);
  const maximumYear = new Date().getFullYear() + 1;

  if (!/^[a-f0-9]{20}$/.test(suggestionId)) {
    res.status(422).json({ error: "제안 목록에서 모델을 선택해주세요." });
    return;
  }
  if (!/^[A-Za-z0-9_.-]{1,100}$/.test(modelVersion)) {
    res.status(422).json({ error: "가격 모델 버전이 올바르지 않습니다. 모델을 다시 선택해주세요." });
    return;
  }
  if (!Number.isInteger(manufacturedYear) || manufacturedYear < 1970 || manufacturedYear > maximumYear) {
    res.status(422).json({ error: `연식은 1970년부터 ${maximumYear}년 사이의 정수여야 합니다.` });
    return;
  }

  const rawHours = req.body?.operatingHours;
  const operatingHours = rawHours == null || rawHours === "" ? null : Number(rawHours);
  if (operatingHours !== null &&
      (!["number", "string"].includes(typeof rawHours) || !Number.isFinite(operatingHours) || operatingHours < 0 || operatingHours > 200000)) {
    res.status(422).json({ error: "사용시간은 0~200,000시간 범위로 입력하거나 비워두세요." });
    return;
  }

  try {
    const upstream = await requestPredictionApi("/predict", {
      method: "POST",
      body: JSON.stringify({ suggestionId, modelVersion, manufacturedYear, operatingHours })
    });
    res.setHeader("Cache-Control", "no-store");
    res
      .status(predictionProxyStatus(upstream.status))
      .json(predictionProxyPayload(upstream.status, upstream.payload));
  } catch (error) {
    console.error(`[dashboard] price prediction failed: ${error.message}`);
    res.status(503).json({ error: predictionProxyError(error) });
  }
});

app.get("/api/listings", async (req, res) => {
  try {
    res.json(await queryListings(req.query));
  } catch (error) {
    console.error(`[dashboard] listings query failed: ${error.message}`);
    res.status(500).json({ error: "DB 조회에 실패했습니다.", detail: error.message });
  }
});

app.get("/api/owners", async (req, res) => {
  try {
    res.json(await queryOwners(req.query));
  } catch (error) {
    console.error(`[dashboard] owner query failed: ${error.message}`);
    res.status(500).json({ error: "차주 목록 조회에 실패했습니다.", detail: error.message });
  }
});

app.get("/api/owners/:phone/listings", async (req, res) => {
  try {
    res.json(await queryOwnerListings(req.params.phone));
  } catch (error) {
    console.error(`[dashboard] owner listing query failed: ${error.message}`);
    res.status(500).json({ error: "차주 매물 조회에 실패했습니다.", detail: error.message });
  }
});

app.get("/api/owners/:phone/listing-links.csv", async (req, res) => {
  try {
    const exported = await queryOwnerListingLinkExport(req.params.phone);
    const filename = csvDownloadFilename(exported.phone || req.params.phone);
    res.setHeader("Content-Type", "text/csv; charset=utf-8");
    res.setHeader("Content-Disposition", attachmentDisposition(filename));
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("X-Listing-Link-Count", String(exported.links.length));
    res.setHeader("X-Original-Link-Count", String(exported.originalLinkCount));
    res.setHeader("X-Skipped-Deleted-Count", String(exported.skippedDeletedCount));
    res.setHeader("X-Failed-Check-Count", String(exported.failedCheckCount));
    res.send(listingLinksCsv(exported.links));
  } catch (error) {
    console.error(`[dashboard] owner listing link export failed: ${error.message}`);
    res.status(500).json({ error: "차주 매물 링크 CSV 생성에 실패했습니다.", detail: error.message });
  }
});

app.get("/api/crawl-tasks", async (req, res) => {
  try {
    res.json(await queryCrawlTasks(req.query));
  } catch (error) {
    console.error(`[dashboard] crawl task query failed: ${error.message}`);
    res.status(500).json({ error: "크롤링 작업 조회에 실패했습니다.", detail: error.message });
  }
});

app.get("/api/international-sources", requireDashboardAuth, async (_req, res) => {
  try {
    res.json(await queryInternationalSources());
  } catch (error) {
    console.error(error);
    res.status(500).json({ error: "국제 사이트 분석 정보를 불러오지 못했습니다." });
  }
});

app.get("/api/international-price-analytics", async (req, res) => {
  try {
    res.json(await queryInternationalPriceAnalytics(req.query));
  } catch (error) {
    console.error(`[dashboard] international price analytics failed: ${error.message}`);
    res.status(500).json({ error: "국제 매물 가격 분석 정보를 불러오지 못했습니다.", detail: error.message });
  }
});

app.get("/api/international-price-statistics", async (req, res) => {
  try {
    res.json(await queryInternationalPriceAnalytics(req.query, analyzePriceMarkets));
  } catch (error) {
    console.error(`[dashboard] matched price statistics failed: ${error.message}`);
    res.status(500).json({ error: "국가·모델 가격 통계를 불러오지 못했습니다." });
  }
});

app.post("/api/crawl-tasks/start", async (req, res) => {
  const rawTaskIds = req.body?.taskIds || req.body?.ids || [];
  const taskIds = parseTaskIds(rawTaskIds);
  if (!taskIds.length) {
    res.status(400).json({ error: "시작할 대기 작업을 선택해주세요." });
    return;
  }
  if (taskIds.length > maxManualCrawlTasks) {
    res.status(400).json({
      error: `한 번에 시작할 수 있는 작업은 최대 ${maxManualCrawlTasks.toLocaleString("ko-KR")}개입니다.`
    });
    return;
  }

  try {
    res.json(await startCrawlTasks(taskIds));
  } catch (error) {
    console.error(`[dashboard] crawl task start failed: ${error.message}`);
    res.status(500).json({ error: "크롤링 작업 시작에 실패했습니다.", detail: error.message });
  }
});

app.use("/api", (req, res) => {
  res.status(404).json({ error: "API 경로를 찾을 수 없습니다.", path: req.originalUrl });
});

if (process.env.NODE_ENV === "production") {
  const distDir = path.join(__dirname, "..", "dist");
  app.use(express.static(distDir));
  app.get(/.*/, (_req, res) => {
    res.sendFile(path.join(distDir, "index.html"));
  });
}

app.listen(port, () => {
  const dbInfo = publicDbInfo(readMysqlConfig());
  console.log(`[dashboard] API server listening on http://localhost:${port}`);
  console.log(`[dashboard] reading MySQL ${dbInfo.database} at ${dbInfo.host}:${dbInfo.port}`);
});

const staleTaskRecoveryTimer = setInterval(() => {
  const prunedRequestCount = pruneStaleManualStartRequests();
  recoverStaleCrawlerTasks()
    .then((recoveredCount) => {
      if (recoveredCount) {
        console.log(`[dashboard] recovered stale crawl tasks=${recoveredCount}`);
      }
      if (prunedRequestCount) {
        console.log(`[dashboard] cleared stale manual crawl requests=${prunedRequestCount}`);
      }
    })
    .catch((error) => {
      console.error(`[dashboard] stale task recovery failed: ${error.message}`);
    });
}, 60 * 1000);
staleTaskRecoveryTimer.unref();
