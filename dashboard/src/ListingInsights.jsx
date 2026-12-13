import { useEffect, useState } from "react";
import "./listing-insights.css";

const DISPLAY_BRANDS = {
  "DEVELON/DOOSAN": "두산·디벨론",
  VOLVO: "볼보",
  HYUNDAI: "현대",
  CATERPILLAR: "캐터필러",
  KUBOTA: "구보다",
  KOBELCO: "코벨코",
  YANMAR: "얀마",
  HITACHI: "히타치",
  KOMATSU: "코마츠",
  BOBCAT: "밥캣"
};
const discountKey = "heavyequip_deal_min_discount";
const maxDiscount = 50;
const dealPeriods = [
  { value: "", label: "오늘" },
  { value: "7", label: "최근 7일" },
  { value: "30", label: "최근 30일" }
];
const counts = new Intl.NumberFormat("ko-KR");
const stamp = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", hour: "2-digit", minute: "2-digit" });
const displayBrand = (make) => DISPLAY_BRANDS[make] || make || "";
const formatPrice = (krw) => {
  const units = Math.round(krw / 10000);
  const high = Math.floor(units / 10000);
  const low = units % 10000;
  return high ? `${high}억${low ? ` ${counts.format(low)}만` : ""} 원` : `${counts.format(units)}만 원`;
};
const searchKey = (value) => value.normalize("NFKC").toUpperCase().replace(/[^\p{L}\p{N}]/gu, "");

function useInsights(url, authFetchOptions, readApiResponse, pollMs = 0) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(true);
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let running = false;
    const load = async () => {
      if (running || controller.signal.aborted) return;
      running = true;
      setPending(true);
      try {
        const response = await fetch(url, { ...authFetchOptions, signal: controller.signal });
        const result = await readApiResponse(response);
        if (!controller.signal.aborted) {
          setData(result);
          setError("");
        }
      } catch (failure) {
        if (!controller.signal.aborted) setError(failure.message);
      } finally {
        running = false;
        if (!controller.signal.aborted) setPending(false);
      }
    };
    load();
    const interval = pollMs ? window.setInterval(() => {
      if (document.visibilityState === "visible") load();
    }, pollMs) : null;
    return () => {
      controller.abort();
      if (interval !== null) window.clearInterval(interval);
    };
  }, [url, authFetchOptions, readApiResponse, pollMs, refresh]);
  return { data, pending, error, reload: () => setRefresh((value) => value + 1) };
}

function initialDiscount() {
  try {
    const value = window.localStorage.getItem(discountKey);
    const saved = value === null ? NaN : Number(value);
    if (Number.isInteger(saved) && saved >= 0 && saved <= maxDiscount) return saved;
  } catch { /* the filter is still usable when storage is disabled */ }
  return 5;
}

function DealCard({ item, heading: Heading }) {
  return (
    <article className="deal-card">
      <div className="deal-item">
        <span className="deal-category">{item.categoryName}</span>
        <Heading>{displayBrand(item.manufacturer)} {item.modelName}</Heading>
        {item.title && <p className="deal-original-title">{item.title}</p>}
        <p>{item.manufacturedYear}년식 · {counts.format(item.operatingHours)}시간{item.location ? ` · ${item.location}` : ""}</p>
        <small>{item.postedAt ? `등록 ${item.postedAt.slice(0, 10)} · ` : ""}학습 {counts.format(item.sampleCount)}건{item.retrospective ? " · 과거 매물 재산정" : ""}</small>
      </div>
      <dl className="deal-prices">
        <div><dt>매물 호가</dt><dd>{formatPrice(item.askingPriceKrw)}</dd></div>
        <div><dt>예측 호가</dt><dd>{formatPrice(item.predictedPriceKrw)}</dd></div>
        <div className="deal-savings"><dt>예측가 대비</dt><dd>{item.savingsPercent < 0.1 ? "<0.1" : item.savingsPercent.toFixed(1)}% 낮음</dd><small>{formatPrice(item.savingsKrw)} 차이</small></div>
      </dl>
      {item.link && <a className="insight-button" href={item.link} target="_blank" rel="noreferrer">원문 매물 보기 <span aria-hidden="true">↗</span></a>}
    </article>
  );
}

export function DealListings({ authFetchOptions, readApiResponse }) {
  const [minimum, setMinimum] = useState(initialDiscount);
  const [period, setPeriod] = useState("");
  const days = period === "7" || period === "30" ? Number(period) : 1;
  const isRange = days > 1;
  const date = isRange ? "" : period;
  const query = isRange ? `?days=${days}` : date ? `?date=${encodeURIComponent(date)}` : "";
  const { data: response, pending, error, reload } = useInsights(`/api/deals${query}`, authFetchOptions, readApiResponse, period ? 0 : 60_000);
  const data = response?.days === days && response.date === (date || response.today) ? response : null;
  const items = (data?.items || []).filter((item) => item.discountBp >= minimum * 100);
  const groups = new Map();
  for (const item of items) {
    const day = item.firstCollectedDate;
    if (!groups.has(day)) groups.set(day, []);
    groups.get(day).push(item);
  }
  const updateMinimum = (event) => {
    const next = Number(event.target.value);
    setMinimum(next);
    try { window.localStorage.setItem(discountKey, String(next)); } catch { /* session-only */ }
  };

  return (
    <section className="insight-page" aria-labelledby="deals-title">
      <header className="insight-heading">
        <div>
          <h2 id="deals-title">알짜매물</h2>
          <p>국내 굴삭기·불도저 중 같은 모델의 연식과 사용시간을 반영한 예측가보다 저렴한 매물을 최초 수집일별로 볼 수 있습니다.</p>
        </div>
        <button className="insight-button" type="button" onClick={reload} disabled={pending}>새로고침</button>
      </header>

      <div className="deal-controls">
        <div className="deal-date">
          <div className="deal-periods" role="group" aria-label="조회 기간">
            {dealPeriods.map(({ value, label }) => (
              <button className="insight-button" key={label} type="button" aria-pressed={period === value}
                onClick={() => setPeriod(value)}>{label}</button>
            ))}
          </div>
          <label className="insight-visually-hidden" htmlFor="deal-date">최초 수집일</label>
          <select id="deal-date" value={date} onChange={(event) => setPeriod(event.target.value)}>
            <option value="" disabled>이전 날짜 선택</option>
            {(response?.availableDates || []).map((day) => <option key={day} value={day}>{day}</option>)}
          </select>
        </div>
        <div className="deal-threshold">
          <label htmlFor="deal-minimum">최소 할인율 <output htmlFor="deal-minimum">{minimum}%</output></label>
          <input id="deal-minimum" type="range" min="0" max={maxDiscount} step="1" value={minimum}
            aria-valuetext={`${minimum}% 이상`} onChange={updateMinimum} />
          <div className="range-endpoints" aria-hidden="true"><span>0%</span><span>{maxDiscount}%</span></div>
        </div>
        {data && (
          <div className="deal-counts">
            <p role="status"><strong>{counts.format(items.length)}건</strong> · 예측가보다 {minimum}% 이상 저렴</p>
            <small>{isRange ? `${data.startDate} ~ ${data.date}` : `${data.date} 최초 수집`}</small>
            <small>수집 {counts.format(data.considered)}건 · 가격 비교 {counts.format(data.scored)}건</small>
            <small>최근 확인 {stamp.format(new Date(data.updatedAt))} (한국시간)</small>
          </div>
        )}
      </div>

      {pending && !data && <div className="state" role="status">저장된 매물 비교 결과를 불러오고 있습니다.</div>}
      {error && <div className="state error" role="alert">{error}</div>}
      {data && !items.length && (
        <div className="state">
          {data.considered === 0
            ? "선택한 기간에 최초 수집된 매물이 없습니다."
            : data.scored === 0
              ? "선택한 기간에 가격 비교가 저장된 매물이 없습니다."
              : `예측가보다 ${minimum}% 이상 저렴한 매물이 없습니다.`}
        </div>
      )}
      {items.length > 0 && (
        <div className="deal-groups">
          {Array.from(groups, ([day, deals]) => (
            <section className="deal-list" key={day} aria-labelledby={isRange ? `deals-${day}` : undefined}>
              {isRange && (
                <header className="deal-group-heading">
                  <h3 id={`deals-${day}`}><time dateTime={day}>{day}</time></h3>
                  <span>{counts.format(deals.length)}건</span>
                </header>
              )}
              {deals.map((item) => <DealCard key={item.id} item={item} heading={isRange ? "h4" : "h3"} />)}
            </section>
          ))}
        </div>
      )}
      <p className="insight-note">가격 비교는 판매자 호가 기준입니다. 장착 옵션과 장비 상태는 원문에서 확인할 수 있습니다.</p>
    </section>
  );
}

function PriceDistribution({ item }) {
  const binMax = Math.max(1, ...item.bins.map((bin) => bin.count));
  const span = Math.max(item.maxKrw - item.minKrw, 1);
  const position = (krw) => (krw - item.minKrw) / span * 100;
  return (
    <article className="distribution-card" aria-label={`${displayBrand(item.manufacturer)} ${item.modelName} 호가 분포`}>
      <header>
        <div>
          <span>{displayBrand(item.manufacturer)} · {item.categoryName || "중장비"}</span>
          <h3>{item.modelName}</h3>
        </div>
        <span className="distribution-count">학습 {counts.format(item.sampleCount)}건</span>
      </header>
      <dl className="distribution-summary">
        <div><dt>호가 중앙값</dt><dd>{formatPrice(item.medianKrw)}</dd></div>
        <div><dt>가운데 50%</dt><dd>{formatPrice(item.q1Krw)} ~ {formatPrice(item.q3Krw)}</dd></div>
        <div><dt>최저~최고</dt><dd>{formatPrice(item.minKrw)} ~ {formatPrice(item.maxKrw)}</dd></div>
      </dl>

      <div className="distribution-plots">
        <figure>
          <figcaption>가격 구간별 매물 수</figcaption>
          <div className="histogram" style={{ "--bin-count": item.bins.length }}>
            {item.bins.map((bin) => (
              <div className="histogram-column" key={bin.fromKrw} aria-label={`${formatPrice(bin.fromKrw)} 이상 ${formatPrice(bin.toKrw)} 미만, ${bin.count}건`}
                title={`${formatPrice(bin.fromKrw)} 이상 ~ ${formatPrice(bin.toKrw)} 미만 · ${bin.count}건`}>
                <span className="histogram-bar-area">
                  <span className="histogram-bar" style={{ height: `${bin.count / binMax * 100}%` }} />
                  <span className="histogram-num" style={{ bottom: `${bin.count / binMax * 100}%` }}>{bin.count}</span>
                </span>
                <span className="histogram-label">{counts.format(bin.fromKrw / 10000)}</span>
              </div>
            ))}
          </div>
          <small>가로축은 가격 구간의 시작값 (만 원)</small>
        </figure>

        <figure>
          <figcaption>연식별 호가 <small>점 중앙값 · 선 최저~최고</small></figcaption>
          <div className="year-distribution">
            {item.years.map((year) => (
              <div className="year-distribution-row" key={year.year}
                title={`${year.year}년식 ${year.count}건 · ${formatPrice(year.minKrw)} ~ ${formatPrice(year.maxKrw)}`}>
                <strong>{year.year}<span className="insight-visually-hidden">년식</span></strong>
                <span className="year-count">{year.count}건</span>
                <span className="year-plot" aria-hidden="true">
                  <span className="year-range" style={{ left: `${position(year.minKrw)}%`, width: `${position(year.maxKrw) - position(year.minKrw)}%` }} />
                  <span className="year-median" style={{ left: `${position(year.medianKrw)}%` }} />
                </span>
                <span className="year-median-value">
                  <span className="insight-visually-hidden">중앙값 </span>{formatPrice(year.medianKrw)}
                  <span className="insight-visually-hidden">, 최저 {formatPrice(year.minKrw)}, 최고 {formatPrice(year.maxKrw)}</span>
                </span>
              </div>
            ))}
          </div>
        </figure>
      </div>
    </article>
  );
}

export function TrainingPriceDistributions({ authFetchOptions, readApiResponse }) {
  const [query, setQuery] = useState("");
  const { data, pending, error, reload } = useInsights("/api/training-price-distributions", authFetchOptions, readApiResponse);
  const key = searchKey(query);
  const items = (data?.items || []).filter((item) => !key || searchKey(`${displayBrand(item.manufacturer)} ${item.modelName}`).includes(key));
  return (
    <section className="insight-page" aria-labelledby="distributions-title">
      <header className="insight-heading">
        <div>
          <h2 id="distributions-title">연식별 호가</h2>
          <p>가격 예측에 사용한 국내 매물 중 학습 건수가 많은 상위 20개 모델을 비교합니다.</p>
        </div>
      </header>
      <div className="distribution-filter">
        <label htmlFor="distribution-query">모델명 검색</label>
        <input id="distribution-query" type="search" value={query} placeholder="예: EW140"
          onChange={(event) => setQuery(event.target.value)} />
        {data && <span role="status">{items.length}/{data.items.length}종 표시</span>}
      </div>
      {pending && !data && <div className="state" role="status">학습 매물의 호가 분포를 불러오고 있습니다.</div>}
      {error && <div className="state error" role="alert">{error} <button className="insight-button" type="button" onClick={reload}>다시 시도</button></div>}
      {data && !items.length && <div className="state">검색에 맞는 모델이 없습니다.</div>}
      <div className="distribution-list">
        {items.map((item) => <PriceDistribution key={item.id} item={item} />)}
      </div>
    </section>
  );
}
