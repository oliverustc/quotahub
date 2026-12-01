"use strict";
const $ = (s) => document.querySelector(s);
const groupsEl = $("#groups"), jobsEl = $("#jobs"), eventsEl = $("#events");
const PROVIDER_TITLES = { codex: "Codex", antigravity: "Antigravity", qodercn: "Qoder CN" };
let reloadTimer = null;

function fmtReset(ts) {
  const seconds = Math.ceil(ts - Date.now() / 1000);
  if (seconds <= 0) return "已到重置时间";
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (days) return `距重置 ${days}天 ${hours}时`;
  if (hours) return `距重置 ${hours}时 ${minutes}分`;
  if (minutes) return `距重置 ${minutes}分`;
  return `距重置 ${seconds}秒`;
}
function fmtTime(ts) {
  if (!ts) return "-";
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function fmtNum(n) {
  return Number.isInteger(n) ? String(n) : String(Math.round(n * 10) / 10);
}

function usageChange(w, fetchedAt, rows) {
  // 历史按时间升序；只比较与卡片同一窗口、且早于当前读数的样本。
  for (let i = rows.length - 1; i >= 0; i--) {
    const prev = rows[i];
    if (prev.ts >= fetchedAt || prev.resets_at !== w.resets_at ||
        !Number.isFinite(prev.used_percent)) continue;
    const reference = `较 ${fmtTime(prev.ts)}`;
    const delta = Math.round((w.used_percent - prev.used_percent) * 100) / 100;
    if (delta === 0) return `${reference} 用量持平`;
    const change = delta > 0 ? "增加" : "减少";
    return `${reference} 用量${change} ${Math.abs(delta)} 个百分点`;
  }
  return "";
}

function renderCard(a) {
  const card = el("div", "card" + (a.ok ? "" : " err"));
  const head = el("div", "card-head");
  head.append(el("span", "acct", a.account));
  for (const t of a.tags || []) head.append(el("span", "tag", t));
  if (a.plan) head.append(el("span", "plan", a.plan));
  card.append(head);
  if (!a.ok) card.append(el("div", "errmsg", "⚠️ " + (a.error || "读取失败")));

  for (const w of a.windows) {
    const box = el("div", "win");
    const top = el("div", "win-top");
    top.append(el("span", "win-label", w.label || w.id));
    const rem = Number.isFinite(w.used_percent)
      ? Math.max(0, Math.min(100, Math.round(100 - w.used_percent))) : null;
    // 有绝对量的 provider（qodercn）直接显示具体数值，百分比仅留给只有 % 的窗口
    const remText = (w.remaining != null && w.total != null)
      ? `剩余 ${fmtNum(w.remaining)} / ${fmtNum(w.total)}`
      : (rem == null ? "余量未知" : "剩余 " + rem + "%");
    top.append(el("span", "win-remaining", remText));
    const bar = el("div", "bar");
    bar.setAttribute("aria-hidden", "true");
    const fill = el("i");
    fill.style.width = (rem == null ? 0 : rem) + "%";
    if (rem != null && rem <= 5) fill.className = "alert";
    else if (rem != null && rem <= 20) fill.className = "warn";
    bar.append(fill);
    const sub = el("div", "win-sub");
    if (w.resets_at) {
      const cd = el("span", "countdown", fmtReset(w.resets_at));
      cd.dataset.reset = w.resets_at;
      cd.title = `重置时间 ${fmtTime(w.resets_at)}`;
      sub.append(cd);
    } else if (w.span_seconds && rem == null) {
      sub.append(el("span", null, "窗口未激活"));
    }
    box.append(top, bar, sub);
    card.append(box);
    if (a.ok && a.fetched_at && w.resets_at > Date.now() / 1000 && rem != null) {
      const query = new URLSearchParams({provider: a.provider, account: a.account, window: w.id, hours: 24});
      fetch(`/api/history?${query}`)
        .then((r) => r.ok ? r.json() : [])
        .then((rows) => {
          const change = usageChange(w, a.fetched_at, rows);
          if (change) sub.append(el("span", "usage-change", change));
        }).catch(() => {});
    }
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
    const s = await (await fetch("/api/summary")).json();
    const groups = [];
    for (const a of s.accounts) {
      let g = groups.find((x) => x.provider === a.provider);
      if (!g) { g = { provider: a.provider, accounts: [] }; groups.push(g); }
      g.accounts.push(a);
    }
    groupsEl.replaceChildren(...groups.map((g) => {
      const sec = el("section", "group");
      sec.append(el("div", "group-head", PROVIDER_TITLES[g.provider] || g.provider));
      const grid = el("div", "cards");
      grid.style.setProperty("--n", g.accounts.length);
      grid.append(...g.accounts.map(renderCard));
      sec.append(grid);
      return sec;
    }));
    jobsEl.replaceChildren(...s.jobs.map((j) => {
      const li = el("li");
      li.append(el("span", null, j.name), el("span", null, j.next ? fmtTime(Date.parse(j.next) / 1000) : "未启动"));
      return li;
    }));
    $("#updated").textContent = "更新 " + fmtTime(s.ts);
  } catch (e) {
    $("#updated").textContent = "面板离线";
  }
}

function eventNode(ev) {
  const li = el("li", (ev.level === "alert" ? "alert" : ev.level === "warn" ? "warn" : "") +
    (ev.pinned ? " pinned" : ""));
  const t = el("div", "t");
  t.append(el("span", null, `${fmtTime(ev.ts)} · ${ev.type}`));
  if (ev.key) {
    const acts = el("span", "ev-actions");
    const pin = el("button", ev.pinned ? "on" : "", ev.pinned ? "已置顶" : "置顶");
    pin.addEventListener("click", async () => {
      await fetch(`/api/events/${encodeURIComponent(ev.key)}/pin?pinned=${!ev.pinned}`, { method: "POST" }).catch(() => {});
      loadEvents();
    });
    const del = el("button", null, "✕");
    del.title = "关闭";
    del.addEventListener("click", async () => {
      await fetch(`/api/events/${encodeURIComponent(ev.key)}/dismiss`, { method: "POST" }).catch(() => {});
      li.remove();
    });
    acts.append(pin, del);
    t.append(acts);
  }
  li.append(t, document.createTextNode(ev.text));
  return li;
}

async function loadEvents() {
  const evs = await (await fetch("/api/events?limit=80")).json().catch(() => []);
  eventsEl.replaceChildren(...evs.map(eventNode));   // 服务端已按 置顶优先、时间倒序 排好
}

function addEvent(ev) {
  const li = eventNode(ev);
  const firstUnpinned = [...eventsEl.children].find((x) => !x.classList.contains("pinned"));
  firstUnpinned ? eventsEl.insertBefore(li, firstUnpinned) : eventsEl.append(li);
  while (eventsEl.children.length > 200 && !eventsEl.lastChild.classList.contains("pinned")) {
    eventsEl.lastChild.remove();
  }
}

function scheduleReload() {
  clearTimeout(reloadTimer);
  reloadTimer = setTimeout(loadSummary, 1200);
}

function connectSSE() {
  const es = new EventSource("/api/stream");
  es.onopen = () => $("#conn").classList.add("on");
  es.onerror = () => $("#conn").classList.remove("on");
  es.onmessage = (m) => {
    const ev = JSON.parse(m.data);
    addEvent(ev);
    if (["ping", "daily_summary", "rollover", "alert", "warn", "model_watch", "info", "checkin", "card"].includes(ev.type)) scheduleReload();
  };
}

$("#refresh").addEventListener("click", async () => {
  const btn = $("#refresh");
  btn.disabled = true;
  try { await fetch("/api/refresh", { method: "POST" }); } catch (e) {}
  setTimeout(() => { btn.disabled = false; loadSummary(); }, 6000);
});

setInterval(() => {
  document.querySelectorAll(".countdown").forEach((e) => {
    if (e.dataset.reset) e.textContent = fmtReset(Number(e.dataset.reset));
  });
}, 1000);

// 静默采样无事件时也定期保底刷新，避免长开面板停留在旧读数
setInterval(loadSummary, 5 * 60 * 1000);

(async () => {
  await loadEvents();
  await loadSummary();
  connectSSE();
})();
