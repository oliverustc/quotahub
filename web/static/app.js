"use strict";
const $ = (s) => document.querySelector(s);
const overviewEl = $("#overview");
const groupsEl = $("#groups");
const jobsEl = $("#jobs");
const eventsEl = $("#events");
const toastEl = $("#toast");
const refreshBtn = $("#refresh");

const PROVIDER_TITLES = { codex: "Codex", antigravity: "Antigravity", qodercn: "Qoder CN", deepseek: "DeepSeek" };
const PROVIDER_COLORS = { codex: "#6f9bd8", antigravity: "#5fb3a1", qodercn: "#9a8fd0", deepseek: "#d89b6f" };
const SVG_NS = "http://www.w3.org/2000/svg";

let reloadTimer = null;
let toastTimer = null;
let refreshFallbackTimer = null;
let isRefreshing = false;
let sseEverOpened = false;

let allEvents = [];
let eventFilter = "clean"; // clean | important | pinned | raw
const expandedWindows = new Map(); // winKey -> hours (24 | 168)
const expandedEventGroups = new Set();
const historyCache = new Map();    // `${winKey}:${hours}:${fetchedAt}` -> rows

function pad(n) { return String(n).padStart(2, "0"); }

function fmtTime(ts) {
  if (!ts) return "-";
  const d = new Date(ts * 1000);
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function fmtClock(ts) {
  const d = new Date(ts * 1000);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function fmtReset(ts) {
  const seconds = Math.ceil(ts - Date.now() / 1000);
  if (seconds <= 0) return { text: "已过期·待锚定", expired: true };
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  let rel;
  if (days) rel = `${days}天${hours}时后`;
  else if (hours) rel = `${hours}时${minutes}分后`;
  else if (minutes) rel = `${minutes}分后`;
  else rel = `${seconds}秒后`;
  const abs = days ? fmtTime(ts) : fmtClock(ts);
  return { text: `${abs} 重置 · ${rel}`, expired: false };
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function svgEl(tag, attrs = {}) {
  const e = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, String(v));
  return e;
}

function fmtNum(n) {
  return Number.isInteger(n) ? String(n) : String(Math.round(n * 10) / 10);
}

function currencySymbol(unit) {
  const u = String(unit || "").toUpperCase();
  return u === "CNY" ? "¥" : (u === "USD" ? "$" : "");
}

function fmtMoney(amount, unit) {
  const u = String(unit || "").toUpperCase();
  const sym = currencySymbol(u);
  return `${sym}${Number(amount).toFixed(2)}` + (u ? ` ${u}` : "");
}

function isBalanceWindow(w) {
  return !Number.isFinite(w.used_percent) && Number.isFinite(w.remaining) && w.total == null;
}

function balanceChangeFromPrev(w) {
  if (!Number.isFinite(w.remaining) || !Number.isFinite(w.prev_remaining) || !w.prev_ts) return "";
  const diff = Math.round((w.remaining - w.prev_remaining) * 100) / 100;
  const ref = `较 ${fmtTime(w.prev_ts)}`;
  if (Math.abs(diff) < 0.005) return `${ref} 持平`;
  const sym = currencySymbol(w.unit);
  return diff < 0
    ? `${ref} 消费 ${sym}${Math.abs(diff).toFixed(2)}`
    : `${ref} 充值 +${sym}${diff.toFixed(2)}`;
}

function showToast(msg, ms = 3500) {
  clearTimeout(toastTimer);
  toastEl.textContent = msg;
  toastEl.hidden = false;
  toastTimer = setTimeout(() => { toastEl.hidden = true; }, ms);
}

async function postApi(url) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "X-Requested-With": "quota-hub" },
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json().catch(() => ({}));
}

function setRefreshing(active) {
  isRefreshing = active;
  clearTimeout(refreshFallbackTimer);
  refreshBtn.disabled = active;
  refreshBtn.textContent = active ? "刷新中…" : "刷新额度（零消耗）";
  if (active) {
    refreshFallbackTimer = setTimeout(() => {
      setRefreshing(false);
      loadSummary();
    }, 30000);
  }
}

function usageChangeFromPrev(w) {
  if (!Number.isFinite(w.used_percent) || !Number.isFinite(w.prev_used_percent) || !w.prev_ts) return "";
  const reference = `较 ${fmtTime(w.prev_ts)}`;
  const delta = Math.round((w.used_percent - w.prev_used_percent) * 100) / 100;
  if (delta === 0) return `${reference} 持平`;
  const change = delta > 0 ? "增" : "减";
  return `${reference} 用量${change} ${Math.abs(delta)} 个百分点`;
}

function remTier(rem) {
  if (rem == null) return "";
  if (rem <= 5) return "depleted";
  if (rem <= 20) return "low";
  return "";
}

function buildSparkline(rows, color) {
  const pts = rows
    .filter((r) => Number.isFinite(r.used_percent) && r.ts)
    .map((r) => ({ ts: r.ts, rem: Math.max(0, Math.min(100, 100 - r.used_percent)) }));
  if (pts.length < 2) {
    return {
      node: el("div", "spark-empty", pts.length === 1 ? `仅 1 条样本（${fmtTime(pts[0].ts)} · 剩余 ${Math.round(pts[0].rem)}%）` : "该时间段暂无历史样本"),
      summary: `${pts.length} 点`,
      foot: null,
    };
  }
  const W = 280, H = 72, padX = 4, padY = 6;
  const minT = pts[0].ts, maxT = pts[pts.length - 1].ts;
  const spanT = Math.max(1, maxT - minT);
  const toX = (ts) => padX + ((ts - minT) / spanT) * (W - padX * 2);
  const toY = (rem) => padY + ((100 - rem) / 100) * (H - padY * 2);

  const svg = svgEl("svg", { class: "spark-svg", viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none" });
  for (const pct of [0, 50, 100]) {
    const y = toY(pct);
    svg.append(svgEl("line", {
      x1: padX, y1: y, x2: W - padX, y2: y,
      stroke: "#232d45", "stroke-width": 1, "stroke-dasharray": pct === 50 ? "3 3" : "none",
    }));
  }

  const coords = pts.map((p) => `${toX(p.ts).toFixed(1)},${toY(p.rem).toFixed(1)}`);
  const areaD = `M ${toX(pts[0].ts).toFixed(1)},${(H - padY).toFixed(1)} L ${coords.join(" L ")} L ${toX(pts[pts.length - 1].ts).toFixed(1)},${(H - padY).toFixed(1)} Z`;
  svg.append(svgEl("path", { d: areaD, fill: color, "fill-opacity": 0.14 }));
  svg.append(svgEl("polyline", {
    points: coords.join(" "),
    fill: "none",
    stroke: color,
    "stroke-width": 1.8,
    "stroke-linejoin": "round",
    "stroke-linecap": "round",
  }));

  const last = pts[pts.length - 1];
  svg.append(svgEl("circle", { cx: toX(last.ts).toFixed(1), cy: toY(last.rem).toFixed(1), r: 3, fill: color }));

  const minRem = Math.round(Math.min(...pts.map((p) => p.rem)));
  const maxRem = Math.round(Math.max(...pts.map((p) => p.rem)));
  const foot = el("div", "spark-foot");
  foot.append(el("span", null, fmtTime(minT)), el("span", null, "剩余 %"), el("span", null, fmtTime(maxT)));
  return { node: svg, summary: `${minRem}%–${maxRem}% · ${pts.length} 点`, foot };
}

function buildDailySpendChart(rows, color, unit, days) {
  const pts = rows
    .filter((r) => Number.isFinite(r.remaining) && r.ts)
    .sort((a, b) => a.ts - b.ts);
  const sym = currencySymbol(unit);
  if (pts.length < 2) {
    const tip = pts.length === 1
      ? `仅 1 条样本（${fmtTime(pts[0].ts)} · ${fmtMoney(pts[0].remaining, unit)}），后续采样后生成每日消费柱图`
      : "该时间段暂无余额样本";
    return { node: el("div", "spark-empty", tip), summary: `${pts.length} 点`, foot: null };
  }

  const dayKey = (ts) => {
    const d = new Date(ts * 1000);
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  };
  const dayLabel = (key) => key.slice(5).replace("-", "/");

  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const keys = [];
  const buckets = new Map();
  for (let i = days - 1; i >= 0; i--) {
    const d = new Date(today.getTime() - i * 86400 * 1000);
    const k = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    keys.push(k);
    buckets.set(k, 0);
  }

  let totalSpend = 0;
  for (let i = 1; i < pts.length; i++) {
    const delta = pts[i - 1].remaining - pts[i].remaining;
    if (delta > 0.0001) {
      const k = dayKey(pts[i].ts);
      if (buckets.has(k)) {
        buckets.set(k, buckets.get(k) + delta);
      }
      totalSpend += delta;
    }
  }

  const values = keys.map((k) => ({ key: k, spend: Math.round((buckets.get(k) || 0) * 100) / 100 }));
  const maxSpend = Math.max(...values.map((v) => v.spend), 0.01);

  const W = 280, H = 74, padX = 4, padTop = 8, padBot = 6;
  const usableW = W - padX * 2;
  const usableH = H - padTop - padBot;
  const slotW = usableW / values.length;
  const barW = Math.max(2, Math.min(14, slotW * 0.65));

  const svg = svgEl("svg", { class: "spark-svg", viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none" });
  for (const frac of [0, 0.5, 1]) {
    const y = padTop + (1 - frac) * usableH;
    svg.append(svgEl("line", {
      x1: padX, y1: y, x2: W - padX, y2: y,
      stroke: "#232d45", "stroke-width": 1, "stroke-dasharray": frac === 0.5 ? "3 3" : "none",
    }));
  }

  values.forEach((v, idx) => {
    const x = padX + idx * slotW + (slotW - barW) / 2;
    const h = v.spend > 0 ? Math.max(2, (v.spend / maxSpend) * usableH) : 0;
    const rect = svgEl("rect", {
      x: x.toFixed(1),
      y: (padTop + usableH - h).toFixed(1),
      width: barW.toFixed(1),
      height: h.toFixed(1),
      rx: Math.min(2, barW / 2).toFixed(1),
      fill: color,
      "fill-opacity": v.spend > 0 ? 0.9 : 0,
    });
    const title = svgEl("title");
    title.textContent = `${dayLabel(v.key)}：消费 ${sym}${v.spend.toFixed(2)}`;
    rect.append(title);
    svg.append(rect);
  });

  const foot = el("div", "spark-foot");
  foot.append(
    el("span", null, dayLabel(keys[0])),
    el("span", null, `日均峰值 ${sym}${maxSpend.toFixed(2)}`),
    el("span", null, dayLabel(keys[keys.length - 1]))
  );
  return { node: svg, summary: `共消费 ${sym}${totalSpend.toFixed(2)} · ${pts.length} 点`, foot };
}

async function renderSparkBox(box, a, w, hours) {
  const winKey = `${a.provider}/${a.account}/${w.id}`;
  const balMode = isBalanceWindow(w);
  const cacheKey = `${winKey}:${hours}:${a.fetched_at || 0}`;
  const color = PROVIDER_COLORS[a.provider] || "#5b8def";
  const reqId = String((Number(box.dataset.reqId) || 0) + 1);
  box.dataset.reqId = reqId;

  const head = el("div", "spark-head");
  const tabs = el("div", "spark-tabs");
  const tabDefs = balMode ? [[168, "7天"], [720, "30天"]] : [[24, "24h"], [168, "7d"]];
  for (const [h, label] of tabDefs) {
    const btn = el("button", "spark-tab" + (h === hours ? " on" : ""), label);
    btn.type = "button";
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      expandedWindows.set(winKey, h);
      renderSparkBox(box, a, w, h);
    });
    tabs.append(btn);
  }
  const stat = el("span", null, "加载中…");
  head.append(tabs, stat);
  box.replaceChildren(head);

  let rows = historyCache.get(cacheKey);
  if (!rows) {
    try {
      const q = new URLSearchParams({ provider: a.provider, account: a.account, window: w.id, hours });
      const res = await fetch(`/api/history?${q}`);
      rows = res.ok ? await res.json() : [];
      if (historyCache.size > 60) historyCache.clear();
      historyCache.set(cacheKey, rows);
    } catch {
      rows = [];
    }
  }
  if (box.dataset.reqId !== reqId) return;
  const { node, summary, foot } = balMode
    ? buildDailySpendChart(rows, color, w.unit, Math.round(hours / 24))
    : buildSparkline(rows, color);
  stat.textContent = summary;
  box.replaceChildren(head, node);
  if (foot) box.append(foot);
}

function isAccountReady(a) {
  if (!a.ok) return false;
  const wins = a.windows || [];
  if (wins.length && wins.every(isBalanceWindow)) {
    return wins.every((w) => w.remaining >= (w.alert_below != null ? w.alert_below : 20));
  }
  const now = Date.now() / 1000;
  const rems = wins
    .filter((w) => Number.isFinite(w.used_percent) && (!w.resets_at || w.resets_at > now))
    .map((w) => Math.max(0, Math.min(100, Math.round(100 - w.used_percent))));
  if (!rems.length) return false;
  // qodercn 为串联池（套餐耗尽后自动扣加购/组织包），其余为嵌套双窗（需同时有余量）
  return a.provider === "qodercn" ? Math.max(...rems) > 20 : Math.min(...rems) > 20;
}

function renderOverview(s) {
  const accounts = s.accounts || [];
  let errCount = 0;
  const byProvider = [];
  for (const a of accounts) {
    if (!a.ok) errCount++;
    let g = byProvider.find((x) => x.provider === a.provider);
    if (!g) { g = { provider: a.provider, ready: 0, total: 0 }; byProvider.push(g); }
    g.total++;
    if (isAccountReady(a)) g.ready++;
  }

  const nodes = [el("span", "ov-pill", `${accounts.length} 账号`)];
  for (const g of byProvider) {
    const cls = g.ready === 0 ? "ov-pill warn" : "ov-pill";
    const pill = el("span", cls);
    const dot = el("i", "ov-dot");
    dot.style.background = PROVIDER_COLORS[g.provider] || "#5b8def";
    const name = PROVIDER_TITLES[g.provider] || g.provider;
    pill.append(dot, document.createTextNode(`${name} ${g.ready}/${g.total} 充裕`));
    nodes.push(pill);
  }
  if (errCount) nodes.push(el("span", "ov-pill alert", `${errCount} 读数异常`));

  const nextJob = (s.jobs || [])
    .filter((j) => j.next)
    .map((j) => ({ name: j.name, ts: Date.parse(j.next) / 1000 }))
    .sort((a, b) => a.ts - b.ts)[0];
  if (nextJob) {
    nodes.push(el("span", null, `下次调度：${nextJob.name} · ${fmtTime(nextJob.ts)}`));
  }
  nodes.push(el("span", "ov-hint", "点击窗口可展开趋势图"));
  overviewEl.replaceChildren(...nodes);
}

function renderCard(a) {
  const card = el("div", "card" + (a.ok ? "" : " err"));
  const head = el("div", "card-head");
  const titleRow = el("div", "card-title-row");
  const acctEl = el("span", "acct", a.account);
  acctEl.title = a.account;
  titleRow.append(acctEl);
  if (a.plan) titleRow.append(el("span", "plan", a.plan));
  head.append(titleRow);

  if (a.tags && a.tags.length) {
    const tagsEl = el("div", "card-tags");
    for (const t of a.tags) tagsEl.append(el("span", "tag", t));
    head.append(tagsEl);
  }
  card.append(head);

  if (!a.ok) card.append(el("div", "errmsg", "⚠ " + (a.error || "读取失败")));

  for (const w of a.windows) {
    const winKey = `${a.provider}/${a.account}/${w.id}`;
    const balMode = isBalanceWindow(w);
    const rem = Number.isFinite(w.used_percent)
      ? Math.max(0, Math.min(100, Math.round(100 - w.used_percent))) : null;
    const canExpand = Boolean(a.ok && (balMode || rem != null));
    const lowBal = balMode && w.alert_below != null && w.remaining < w.alert_below;
    const tier = balMode ? (lowBal ? "depleted" : "") : remTier(rem);
    const box = el("div", "win" + (canExpand ? " expandable" : "") + (tier === "depleted" ? " depleted" : ""));

    const top = el("div", "win-top");
    const lbl = el("span", "win-label");
    if (canExpand) lbl.append(el("span", "win-chevron", "▸"));
    lbl.append(document.createTextNode(w.label || w.id));
    top.append(lbl);

    const remText = balMode
      ? fmtMoney(w.remaining, w.unit)
      : ((w.remaining != null && w.total != null)
        ? `剩余 ${fmtNum(w.remaining)} / ${fmtNum(w.total)}`
        : (rem == null ? "余量未知" : "剩余 " + rem + "%"));
    top.append(el("span", "win-remaining" + (balMode ? " balance-num" : "") + (tier ? " " + tier : ""), remText));

    const sub = el("div", "win-sub");
    if (balMode) {
      const c = a.credits;
      if (c && c.kind === "money") {
        const sym = currencySymbol(c.currency);
        const parts = [];
        if (Number.isFinite(c.topped_up)) parts.push(`充值 ${sym}${Number(c.topped_up).toFixed(2)}`);
        if (c.granted > 0) parts.push(`赠金 ${sym}${Number(c.granted).toFixed(2)}`);
        if (lowBal) parts.push(`低于警戒线 ${sym}${w.alert_below}`);
        if (parts.length) sub.append(el("span", lowBal ? "expired" : null, parts.join(" · ")));
      }
      const ch = balanceChangeFromPrev(w);
      if (ch) sub.append(el("span", "usage-change", ch));
      box.append(top, sub);
    } else {
      const bar = el("div", "bar");
      bar.setAttribute("aria-hidden", "true");
      const fill = el("i", tier);
      fill.style.width = (rem == null ? 0 : rem) + "%";
      bar.append(fill);

      if (w.resets_at) {
        const rInfo = fmtReset(w.resets_at);
        const cd = el("span", "countdown" + (rInfo.expired ? " expired" : ""), rInfo.text);
        cd.dataset.reset = w.resets_at;
        cd.dataset.expired = rInfo.expired ? "1" : "0";
        cd.title = `重置时间 ${fmtTime(w.resets_at)}`;
        sub.append(cd);
      } else if (w.span_seconds && rem == null) {
        sub.append(el("span", null, "窗口未激活"));
      }
      const change = usageChangeFromPrev(w);
      if (change) sub.append(el("span", "usage-change", change));
      box.append(top, bar, sub);
    }

    if (canExpand) {
      const defaultHours = balMode ? 720 : 24;
      box.tabIndex = 0;
      box.setAttribute("role", "button");
      box.setAttribute("aria-expanded", "false");
      const sparkBox = el("div", "spark-box");
      sparkBox.hidden = true;
      sparkBox.addEventListener("click", (e) => e.stopPropagation());
      box.append(sparkBox);

      const openSpark = (hours) => {
        box.classList.add("open");
        box.setAttribute("aria-expanded", "true");
        sparkBox.hidden = false;
        renderSparkBox(sparkBox, a, w, hours);
      };
      const toggleSpark = () => {
        if (expandedWindows.has(winKey)) {
          expandedWindows.delete(winKey);
          box.classList.remove("open");
          box.setAttribute("aria-expanded", "false");
          sparkBox.hidden = true;
        } else {
          expandedWindows.set(winKey, defaultHours);
          openSpark(defaultHours);
        }
      };
      if (expandedWindows.has(winKey)) {
        openSpark(expandedWindows.get(winKey));
      }
      box.addEventListener("click", toggleSpark);
      box.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          toggleSpark();
        }
      });
    }
    card.append(box);
  }

  const meta = el("div", "meta");
  const c = a.credits;
  if (c && c.kind === "cards") {
    const exps = (c.cards || []).map((x) => x.expires_at).filter(Boolean).sort((x, y) => x - y);
    const label = c.available == null ? "重置卡数量未知" : `重置卡 ${c.available} 张`;
    meta.append(el("div", null, `🎁 ${label}` +
      (exps.length ? `（最近 ${fmtTime(exps[0])} 到期）` : "")));
  } else if (c && c.kind === "balance") {
    meta.append(el("div", null, `💎 AI Credits 剩余 ${c.remaining}`));
  }
  const ci = a.checkin;
  if (ci && ci.status) {
    let txt;
    if (ci.status === "claimed" || ci.status === "already") {
      const amt = ci.amount != null ? ` +${ci.amount}` : "";
      const vd = ci.validity_days ? `（${ci.validity_days}天有效）` : "";
      const nr = ci.next_refresh ? ` · 下一窗 ${fmtTime(ci.next_refresh)}` : "";
      txt = `签到 本窗已领${amt}${vd}${nr}`;
    } else if (ci.status === "unavailable") {
      txt = `签到 ${ci.message || "无活动"}`;
    } else {
      txt = `签到 失败：${ci.message || ""}`;
    }
    meta.append(el("div", null, txt));
  }
  const lp = a.last_ping;
  if (lp) {
    const line = el("div");
    line.append(el("span", lp.ok ? "ok" : "fail", lp.ok ? "ping OK" : "ping FAIL"));
    line.append(document.createTextNode(` ${lp.verdict || ""} · ${fmtTime(lp.ts)}`));
    meta.append(line);
  }
  if (a.fetched_at) meta.append(el("div", null, "读数 " + fmtTime(a.fetched_at)));
  card.append(meta);
  return card;
}

async function loadSummary() {
  try {
    const res = await fetch("/api/summary");
    if (!res.ok) throw new Error(res.statusText);
    const s = await res.json();
    renderOverview(s);

    const groups = [];
    for (const a of s.accounts) {
      let g = groups.find((x) => x.provider === a.provider);
      if (!g) { g = { provider: a.provider, accounts: [] }; groups.push(g); }
      g.accounts.push(a);
    }
    groupsEl.replaceChildren(...groups.map((g) => {
      const sec = el("section", "group");
      sec.dataset.provider = g.provider;
      const head = el("div", "group-head");
      head.append(
        document.createTextNode(PROVIDER_TITLES[g.provider] || g.provider),
        el("span", "group-count", `· ${g.accounts.length}`)
      );
      const grid = el("div", "cards");
      grid.append(...g.accounts.map(renderCard));
      sec.append(head, grid);
      return sec;
    }));

    jobsEl.replaceChildren(...s.jobs.map((j) => {
      const li = el("li");
      li.append(
        el("span", "job-name", j.name),
        el("span", null, j.next ? fmtTime(Date.parse(j.next) / 1000) : "未启动")
      );
      return li;
    }));
    $("#updated").textContent = "更新 " + fmtTime(s.ts);
  } catch {
    $("#updated").textContent = "面板离线";
  }
}

function isNoiseEvent(ev) {
  if (ev.type === "card") return true;
  if (ev.type === "info" && (ev.text || "").includes("手动刷新完成")) return true;
  return false;
}

function isQuotaLevelEvent(ev) {
  return (ev.type === "warn" || ev.type === "alert") && /剩余\s*\d|≤\s*\d+%/.test(ev.text || "");
}

function isFaultEvent(ev) {
  if (ev.type === "ping") return /FAIL|失败|异常|超时/i.test(ev.text || "");
  if (ev.type === "warn" || ev.type === "alert") return !isQuotaLevelEvent(ev);
  return ev.level === "alert" && !isQuotaLevelEvent(ev);
}

function isImportantEvent(ev) {
  if (isFaultEvent(ev)) return true;
  return ["model_watch", "rollover", "checkin", "daily_summary"].includes(ev.type);
}

function isPingRoundEvent(ev) {
  return ev.type === "ping" || (ev.type === "info" && (ev.text || "").includes("本轮并行耗时"));
}

function collapseEvents(events) {
  const result = [];
  const dupMap = new Map();
  let activePingBatch = null;

  for (const ev of events) {
    if (ev.pinned) {
      result.push({ kind: "single", id: `pin:${ev.key || ev.ts}`, lead: ev, items: [ev] });
      continue;
    }
    if (isPingRoundEvent(ev)) {
      if (activePingBatch && Math.abs(activePingBatch.lead.ts - ev.ts) <= 90) {
        activePingBatch.items.push(ev);
      } else {
        activePingBatch = { kind: "ping-batch", id: `ping:${Math.round(ev.ts / 90)}`, lead: ev, items: [ev] };
        result.push(activePingBatch);
      }
      continue;
    }
    const sig = `${ev.type}\0${ev.text || ""}`;
    const existing = dupMap.get(sig);
    if (existing) {
      existing.items.push(ev);
    } else {
      const grp = { kind: "dup", id: `dup:${sig}`, lead: ev, items: [ev] };
      dupMap.set(sig, grp);
      result.push(grp);
    }
  }
  return result;
}

function eventGroupNode(grp) {
  const ev = grp.lead;
  const items = grp.items;
  const isBatch = grp.kind === "ping-batch" && items.length > 1;
  const isDup = grp.kind === "dup" && items.length > 1;

  let tone = "";
  if (isBatch) {
    const pings = items.filter((x) => x.type === "ping");
    const fails = pings.filter((x) => isFaultEvent(x));
    tone = fails.length ? "fault" : "";
  } else if (isFaultEvent(ev)) {
    tone = "fault";
  } else if (["model_watch", "rollover", "checkin"].includes(ev.type)) {
    tone = "notice";
  }

  const cls = [tone, ev.pinned ? "pinned" : ""].filter(Boolean).join(" ");
  const li = el("li", cls);

  const t = el("div", "t");
  const meta = el("span", "ev-meta");
  const typeLabel = isBatch ? "ping 轮次" : ev.type;
  meta.append(el("span", null, `${fmtTime(ev.ts)} · ${typeLabel}`));
  if (isDup) meta.append(el("span", "ev-count", `×${items.length}`));
  else if (isBatch) {
    const pings = items.filter((x) => x.type === "ping");
    meta.append(el("span", "ev-count", `${pings.length} 账号`));
  }
  t.append(meta);

  const keys = items.map((x) => x.key).filter(Boolean);
  if (keys.length) {
    const acts = el("span", "ev-actions");
    if (ev.key && !isBatch) {
      const pin = el("button", ev.pinned ? "on" : "", ev.pinned ? "已置顶" : "置顶");
      pin.type = "button";
      pin.addEventListener("click", async () => {
        try {
          await postApi(`/api/events/${encodeURIComponent(ev.key)}/pin?pinned=${!ev.pinned}`);
          await loadEvents();
        } catch {
          showToast("操作失败");
        }
      });
      acts.append(pin);
    }
    const del = el("button", null, "✕");
    del.type = "button";
    del.title = keys.length > 1 ? `关闭本组全部 ${keys.length} 条` : "关闭";
    del.addEventListener("click", async () => {
      try {
        await Promise.all(keys.map((k) => postApi(`/api/events/${encodeURIComponent(k)}/dismiss`)));
        const keySet = new Set(keys);
        allEvents = allEvents.filter((x) => !keySet.has(x.key));
        renderEvents();
      } catch {
        showToast("关闭失败");
      }
    });
    acts.append(del);
    t.append(acts);
  }
  li.append(t);

  let summaryText = ev.text || "";
  if (isBatch) {
    const pings = items.filter((x) => x.type === "ping");
    const fails = pings.filter((x) => isFaultEvent(x)).length;
    const timing = items.find((x) => x.type === "info" && (x.text || "").includes("本轮并行耗时"));
    const durMatch = timing ? (timing.text || "").match(/([\d.]+s)/) : null;
    const dur = durMatch ? ` · ${durMatch[1]}` : "";
    summaryText = fails
      ? `本轮 ping ${pings.length - fails}/${pings.length} OK（${fails} 失败）${dur}`
      : `本轮 ping ${pings.length}/${pings.length} OK${dur}`;
  }

  const collapsible = isBatch || isDup;
  const body = el("div", "ev-body" + (collapsible ? " collapsible" : ""), summaryText);
  li.append(body);

  if (collapsible) {
    const details = el("div", "ev-details");
    details.hidden = !expandedEventGroups.has(grp.id);
    if (isBatch) {
      for (const item of items) {
        const row = el("div", "ev-detail-row");
        row.append(el("span", "ev-detail-ts", fmtClock(item.ts)), el("span", null, item.text || ""));
        details.append(row);
      }
    } else {
      const times = items.map((x) => fmtTime(x.ts)).join("、");
      details.append(el("div", null, `重复出现 ${items.length} 次：${times}`));
    }
    body.addEventListener("click", () => {
      const open = details.hidden;
      details.hidden = !open;
      if (open) expandedEventGroups.add(grp.id);
      else expandedEventGroups.delete(grp.id);
    });
    li.append(details);
  }
  return li;
}

function renderEvents(resetScroll = false) {
  const prevTop = resetScroll ? 0 : eventsEl.scrollTop;
  let groups;
  if (eventFilter === "clean") {
    const list = allEvents.filter((ev) => ev.pinned || !isNoiseEvent(ev));
    groups = collapseEvents(list);
  } else if (eventFilter === "important") {
    // 先按完整流归组，再按重要条件筛组，避免同轮 ping 的成功数与耗时被裁掉
    groups = collapseEvents(allEvents).filter((grp) => grp.items.some(isImportantEvent));
  } else if (eventFilter === "pinned") {
    groups = allEvents
      .filter((ev) => Boolean(ev.pinned))
      .map((ev) => ({ kind: "single", id: `raw:${ev.key || ev.ts}`, lead: ev, items: [ev] }));
  } else {
    groups = allEvents.map((ev) => ({ kind: "single", id: `raw:${ev.key || ev.ts}`, lead: ev, items: [ev] }));
  }

  if (!groups.length) {
    const msgs = {
      clean: "暂无动态",
      important: "暂无异常或状态变更",
      pinned: "暂无置顶事件",
      raw: "暂无事件",
    };
    eventsEl.replaceChildren(el("li", "empty", msgs[eventFilter] || "暂无事件"));
    return;
  }

  eventsEl.replaceChildren(...groups.map(eventGroupNode));
  eventsEl.scrollTop = prevTop;
}

async function loadEvents() {
  try {
    const res = await fetch("/api/events?limit=80");
    if (!res.ok) return;
    allEvents = await res.json();
    renderEvents();
  } catch {
    // 网络暂不可达时保留当前列表
  }
}

function addEvent(ev) {
  if (ev.key && allEvents.some((x) => x.key === ev.key)) return;
  const firstUnpinned = allEvents.findIndex((x) => !x.pinned);
  if (firstUnpinned === -1) allEvents.push(ev);
  else allEvents.splice(firstUnpinned, 0, ev);
  while (allEvents.length > 200 && !allEvents[allEvents.length - 1].pinned) {
    allEvents.pop();
  }
  renderEvents();
}

function scheduleReload(delay = 800) {
  clearTimeout(reloadTimer);
  reloadTimer = setTimeout(loadSummary, delay);
}

function connectSSE() {
  const es = new EventSource("/api/stream");
  es.onopen = () => {
    $("#conn").classList.add("on");
    $("#conn-text").textContent = "实时在线";
    if (sseEverOpened) {
      loadSummary();
      loadEvents();
    }
    sseEverOpened = true;
  };
  es.onerror = () => {
    $("#conn").classList.remove("on");
    $("#conn-text").textContent = "重连中";
  };
  es.onmessage = (m) => {
    const ev = JSON.parse(m.data);
    addEvent(ev);
    if (ev.data && ev.data.source === "manual_refresh" && isRefreshing) {
      setRefreshing(false);
      if (ev.level === "warn" || ev.level === "alert") showToast(ev.text || "手动刷新异常");
      scheduleReload(200);
      return;
    }
    if (["ping", "daily_summary", "rollover", "alert", "warn", "model_watch", "info", "checkin", "card"].includes(ev.type)) {
      scheduleReload(1000);
    }
  };
}

$("#event-filters").addEventListener("click", (e) => {
  const btn = e.target.closest(".filter-btn");
  if (!btn) return;
  eventFilter = btn.dataset.filter;
  document.querySelectorAll("#event-filters .filter-btn").forEach((b) => {
    const active = b === btn;
    b.classList.toggle("on", active);
    b.setAttribute("aria-selected", active ? "true" : "false");
  });
  renderEvents(true);
});

let clearConfirmTimer = null;
const clearEventsBtn = $("#clear-events");
clearEventsBtn.addEventListener("click", async () => {
  if (!clearEventsBtn.classList.contains("confirm")) {
    clearEventsBtn.classList.add("confirm");
    clearEventsBtn.textContent = "确认?";
    clearTimeout(clearConfirmTimer);
    clearConfirmTimer = setTimeout(() => {
      clearEventsBtn.classList.remove("confirm");
      clearEventsBtn.textContent = "清空";
    }, 3000);
    return;
  }
  clearTimeout(clearConfirmTimer);
  clearEventsBtn.classList.remove("confirm");
  clearEventsBtn.textContent = "清空";
  clearEventsBtn.disabled = true;
  try {
    await postApi("/api/events/clear");
    allEvents = allEvents.filter((x) => x.pinned);
    expandedEventGroups.clear();
    renderEvents(true);
    showToast("已清空未置顶事件");
  } catch {
    showToast("清空失败");
  } finally {
    clearEventsBtn.disabled = false;
  }
});

refreshBtn.addEventListener("click", async () => {
  if (isRefreshing) return;
  setRefreshing(true);
  try {
    const data = await postApi("/api/refresh");
    if (data.started === false && data.reason === "busy") {
      showToast("后台正在刷新中，请稍候…");
    }
  } catch {
    setRefreshing(false);
    showToast("无法连接面板服务");
  }
});

setInterval(() => {
  let crossedZero = false;
  document.querySelectorAll(".countdown").forEach((e) => {
    if (!e.dataset.reset) return;
    const info = fmtReset(Number(e.dataset.reset));
    e.textContent = info.text;
    e.classList.toggle("expired", info.expired);
    if (info.expired && e.dataset.expired === "0") {
      e.dataset.expired = "1";
      crossedZero = true;
    }
  });
  if (crossedZero) scheduleReload(2000);
}, 1000);

// 静默采样无事件时也定期保底刷新，避免长开面板停留在旧读数
setInterval(loadSummary, 5 * 60 * 1000);

(async () => {
  await loadEvents();
  await loadSummary();
  connectSSE();
})();
