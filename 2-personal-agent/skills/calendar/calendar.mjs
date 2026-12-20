#!/usr/bin/env node
// Скилл calendar: календарь ТОЛЬКО на чтение. Ничего не создаёт, не меняет и не удаляет.
// Источник - одно из трёх (первое найденное):
//   1) файл .ics: --file путь (учебный календарь);
//   2) ссылка iCal: CALENDAR_ICS_URL (Google: «Секретный адрес в формате iCal»);
//   3) CalDAV: CALDAV_USER и CALDAV_APP_PASSWORD, адрес CALDAV_URL (по умолчанию https://caldav.yandex.ru).
// Команды:
// Запуск из BOOST/projects/assistant:
//   node ../../2-personal-agent/skills/calendar/calendar.mjs check [--from ГГГГ-ММ-ДД] [--file путь.ics]
//   node ../../2-personal-agent/skills/calendar/calendar.mjs today | tomorrow
//   node ../../2-personal-agent/skills/calendar/calendar.mjs list [--days 7] [--from ГГГГ-ММ-ДД] [--details]
// Доступ - только в .env текущей рабочей папки. Часовой пояс - CALENDAR_TZ, по умолчанию Europe/Moscow.
// С --file .env не читается, подключений нет. --from задаёт выбранный день, в том числе для today/tomorrow/check.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SKILL_DIR = path.dirname(fileURLToPath(import.meta.url));
const argv = process.argv.slice(2);
const cmd = argv.shift();
const opts = {};
for (let i = 0; i < argv.length; i++) {
  const a = argv[i];
  if (a.startsWith("--")) opts[a.slice(2)] = argv[i + 1] && !argv[i + 1].startsWith("--") ? argv[++i] : true;
}

function fail(msg, code = 1) {
  console.error(msg);
  process.exit(code);
}

for (const key of Object.keys(opts)) {
  if (!["file", "from", "days", "details"].includes(key)) fail(`Неизвестный флаг --${key}.`, 2);
}

for (const key of ["file", "from", "days"]) {
  if (opts[key] !== undefined && (typeof opts[key] !== "string" || !opts[key].trim())) fail(`После --${key} нужно значение.`, 2);
}

async function lib() {
  try {
    const mod = await import("node-ical");
    return mod.default || mod;
  } catch {
    fail(`Не установлены библиотеки скилла. Выполни один раз:\n  npm ci --ignore-scripts --prefix "${SKILL_DIR}"`);
  }
}

// ---------- доступ ----------
function loadEnv() {
  const f = path.join(process.cwd(), ".env");
  if (!fs.existsSync(f)) return [];
  for (const line of fs.readFileSync(f, "utf8").split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$/);
    if (m && !process.env[m[1]]) process.env[m[1]] = m[2].trim().replace(/^["']|["']$/g, "");
  }
  return [f];
}

function source() {
  if (typeof opts.file === "string") return { kind: "file", file: path.resolve(opts.file), name: `файл ${path.basename(opts.file)}` };
  const envFiles = loadEnv();
  const url = process.env.CALENDAR_ICS_URL;
  if (url) return { kind: "ics", url, name: "ссылка iCal" };
  const user = process.env.CALDAV_USER;
  const pass = process.env.CALDAV_APP_PASSWORD;
  if (user && pass) return { kind: "caldav", base: process.env.CALDAV_URL || "https://caldav.yandex.ru", user, pass, name: "CalDAV" };
  fail(
    "Нет доступа к календарю. В .env текущей рабочей папки projects/assistant нужна строка CALENDAR_ICS_URL (Google: «Секретный адрес в формате iCal») " +
      "или CALDAV_USER и CALDAV_APP_PASSWORD (Яндекс: пароль приложения «Календарь»). Учебный календарь: --file <путь к .ics>" +
      (envFiles.length ? `\nНашёл .env: ${envFiles.join(", ")}` : ""),
    3,
  );
}

// ---------- время в часовом поясе ----------
let TZ;

function partsIn(date) {
  const p = Object.fromEntries(
    new Intl.DateTimeFormat("en-US", { timeZone: TZ, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" })
      .formatToParts(date)
      .map((x) => [x.type, x.value]),
  );
  return { y: +p.year, m: +p.month, d: +p.day, h: +p.hour, mi: +p.minute, s: +p.second };
}

// Полночь дня (y, m, d) в поясе TZ - как момент времени.
function midnight(y, m, d) {
  let t = Date.UTC(y, m - 1, d);
  for (let i = 0; i < 3; i++) {
    const p = partsIn(new Date(t));
    const shown = Date.UTC(p.y, p.m - 1, p.d, p.h, p.mi, p.s);
    t -= shown - Date.UTC(y, m - 1, d);
  }
  return new Date(t);
}

function dayKey(date) {
  const p = partsIn(date);
  return `${p.y}-${String(p.m).padStart(2, "0")}-${String(p.d).padStart(2, "0")}`;
}

const pad = (n) => String(n).padStart(2, "0");
const hm = (date) => {
  const p = partsIn(date);
  return `${pad(p.h)}:${pad(p.mi)}`;
};
const WD = ["Вс", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб"];
function dayTitle(key) {
  const [y, m, d] = key.split("-").map(Number);
  const wd = new Date(Date.UTC(y, m - 1, d, 12)).getUTCDay();
  return `${WD[wd]} ${pad(d)}.${pad(m)}.${y}`;
}

function range() {
  const today = partsIn(new Date());
  let y = today.y, m = today.m, d = today.d;
  if (typeof opts.from === "string") {
    const mm = opts.from.match(/^(\d{4})-(\d{2})-(\d{2})$/) || fail("Дата --from в виде ГГГГ-ММ-ДД, например 2026-11-05", 2);
    const date = new Date(`${opts.from}T12:00:00Z`);
    if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 10) !== opts.from) fail("Несуществующая дата --from.", 2);
    [y, m, d] = [+mm[1], +mm[2], +mm[3]];
  }
  let days = Number(opts.days || 7);
  if (cmd === "today") days = 1;
  if (cmd === "tomorrow") {
    const t = new Date(Date.UTC(y, m - 1, d + 1));
    [y, m, d] = [t.getUTCFullYear(), t.getUTCMonth() + 1, t.getUTCDate()];
    days = 1;
  }
  if (cmd === "check") days = 7;
  if (!(Number.isInteger(days) && days >= 1 && days <= 62)) fail("--days: целое число от 1 до 62", 2);
  const end = new Date(Date.UTC(y, m - 1, d + days));
  return { from: midnight(y, m, d), to: midnight(end.getUTCFullYear(), end.getUTCMonth() + 1, end.getUTCDate()) };
}

// ---------- чтение календаря ----------
async function fetchText(url, init = {}) {
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), 20000);
  try {
    const res = await fetch(url, { ...init, signal: ac.signal, redirect: init.headers?.Authorization ? "error" : "follow" });
    return { status: res.status, text: await res.text() };
  } catch (e) {
    fail(`Не достучался до ${new URL(url).host}: ${e.name === "AbortError" ? "нет ответа за 20 секунд" : e.message}`, 4);
  } finally {
    clearTimeout(timer);
  }
}

async function icsFromUrl(url) {
  const { status, text } = await fetchText(url, { headers: { "User-Agent": "pro-calendar-skill/1.0" } });
  if (status === 404 || status === 410) fail("Ссылка на календарь не работает (404). Возьми свежий «Секретный адрес в формате iCal» в настройках календаря.", 4);
  if (status === 401 || status === 403) fail("Календарь не открылся по ссылке (нет доступа). Нужна секретная ссылка iCal, а не обычная ссылка на календарь.", 4);
  if (status >= 400) fail(`Календарь ответил ошибкой ${status}.`, 4);
  if (!/BEGIN:VCALENDAR/.test(text)) fail("По ссылке не календарь (нет BEGIN:VCALENDAR). Нужна ссылка в формате iCal, она заканчивается на .ics.", 4);
  return [text];
}

// --- CalDAV (RFC 4791), только чтение: PROPFIND и REPORT ---
const xmlUnescape = (s) => s.replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, '"').replace(/&apos;/g, "'").replace(/&#13;/g, "\r").replace(/&#10;/g, "\n").replace(/&amp;/g, "&");
const tag = (name) => new RegExp(`<(?:[A-Za-z0-9_-]+:)?${name}(?:\\s[^>]*)?>([\\s\\S]*?)</(?:[A-Za-z0-9_-]+:)?${name}>`, "g");
const firstTag = (xml, name) => {
  const m = tag(name).exec(xml);
  return m ? m[1] : null;
};

async function dav(src, method, url, depth, body) {
  const auth = "Basic " + Buffer.from(`${src.user}:${src.pass}`).toString("base64");
  const r = await fetchText(url, { method, headers: { Authorization: auth, Depth: String(depth), "Content-Type": "application/xml; charset=utf-8" }, body });
  if (r.status === 401 || r.status === 403)
    fail(
      "CalDAV не пустил. Проверь логин (почта целиком) и пароль приложения типа «Календарь» - обычный пароль не подойдёт. " +
        "Новый пароль приложения Яндекса может начать работать через 2-3 часа.",
      3,
    );
  if (r.status >= 400) fail(`CalDAV ответил ошибкой ${r.status} на ${method} ${new URL(url).pathname}.`, 4);
  return r.text;
}

const utcStamp = (d) => d.toISOString().replace(/[-:]/g, "").replace(/\.\d{3}/, "");

async function icsFromCaldav(src, from, to) {
  const base = src.base.endsWith("/") ? src.base : src.base + "/";
  const origin = new URL(base);
  const href = (h) => {
    const target = new URL(xmlUnescape(h.trim()), origin);
    if (target.protocol !== "https:" || target.origin !== origin.origin || target.username || target.password)
      fail("Нужен проверенный HTTPS-адрес того же сервера CalDAV.", 4);
    return target.href;
  };
  href("");
  const p1 = await dav(src, "PROPFIND", base, 0, `<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>`);
  const principalXml = firstTag(p1, "current-user-principal");
  const principal = principalXml && firstTag(principalXml, "href") ? href(firstTag(principalXml, "href")) : base;
  const p2 = await dav(src, "PROPFIND", principal, 0, `<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><c:calendar-home-set/></d:prop></d:propfind>`);
  const homeXml = firstTag(p2, "calendar-home-set");
  const home = homeXml && firstTag(homeXml, "href") ? href(firstTag(homeXml, "href")) : principal;
  const p3 = await dav(
    src,
    "PROPFIND",
    home,
    1,
    `<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:resourcetype/><d:displayname/><c:supported-calendar-component-set/></d:prop></d:propfind>`,
  );
  const calendars = [];
  for (const m of p3.matchAll(tag("response"))) {
    const r = m[1];
    const rt = firstTag(r, "resourcetype") || "";
    if (!/calendar\s*\/?>/.test(rt) && !/<(?:[A-Za-z0-9_-]+:)?calendar\b/.test(rt)) continue;
    const comps = firstTag(r, "supported-calendar-component-set");
    if (comps && !/VEVENT/.test(comps)) continue;
    calendars.push({ url: href(firstTag(r, "href") || ""), name: xmlUnescape((firstTag(r, "displayname") || "").trim()) || "без названия" });
  }
  if (!calendars.length) fail("CalDAV пустил, но календарей с событиями не нашёл.", 4);
  const texts = [];
  for (const cal of calendars) {
    const rep = await dav(
      src,
      "REPORT",
      cal.url,
      1,
      `<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><c:calendar-data/></d:prop>` +
        `<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT"><c:time-range start="${utcStamp(from)}" end="${utcStamp(to)}"/></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>`,
    );
    for (const m of rep.matchAll(tag("calendar-data"))) {
      const t = xmlUnescape(m[1].replace(/^<!\[CDATA\[|\]\]>$/g, ""));
      if (/BEGIN:VCALENDAR/.test(t)) texts.push(t);
    }
  }
  src.calendars = calendars.map((c) => c.name);
  return texts;
}

async function events(src, from, to) {
  const ical = await lib();
  let texts;
  if (src.kind === "file") {
    if (!fs.existsSync(src.file)) fail(`Нет файла ${src.file}`);
    texts = [fs.readFileSync(src.file, "utf8")];
  } else if (src.kind === "ics") texts = await icsFromUrl(src.url);
  else texts = await icsFromCaldav(src, from, to);

  const out = [];
  const seen = new Set();
  for (const text of texts) {
    if (!/^BEGIN:VCALENDAR\r?$/m.test(text) || !/^END:VCALENDAR\r?$/m.test(text)) fail("Это не календарь: нужны BEGIN:VCALENDAR и END:VCALENDAR в файле .ics.", 5);
    const data = ical.sync.parseICS(text);
    for (const ev of Object.values(data)) {
      if (!ev || ev.type !== "VEVENT" || ev.recurrenceid) continue; // изменённые повторы придут через основное событие
      if (String(ev.status || "").toUpperCase() === "CANCELLED") continue;
      let list;
      try {
        list = ical.expandRecurringEvent(ev, { from, to, expandOngoing: true });
      } catch (e) {
        console.error(`Пропустил событие «${ev.summary || "без названия"}»: ${e.message}`);
        continue;
      }
      for (const it of list) {
        const start = new Date(it.start);
        const end = it.end ? new Date(it.end) : start;
        if (it.isFullDay) {
          const k = localKey(start);
          if (k < dayKey(from) || k >= dayKey(to)) continue;
        } else if (end <= from || start >= to) continue;
        const summary = String(it.summary || ev.summary || "без названия").replace(/\s+/g, " ").trim();
        const id = `${ev.uid || summary}|${start.toISOString()}`;
        if (seen.has(id)) continue;
        seen.add(id);
        out.push({ start, end, allDay: Boolean(it.isFullDay), summary, location: String(ev.location || "").replace(/\s+/g, " ").trim(), description: String(ev.description || "").replace(/\s+/g, " ").trim() });
      }
    }
  }
  return out.sort((a, b) => a.start - b.start || Number(b.allDay) - Number(a.allDay));
}

// Событие «весь день» хранит дату без времени: node-ical ставит его на полночь пояса компьютера,
// поэтому день берём по местному времени компьютера - это та дата, что записана в календаре.
function localKey(date) {
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

async function main() {
  if (!["check", "today", "tomorrow", "list"].includes(cmd)) {
    console.log(`Команды:
  check                        проверить доступ и показать события на 7 дней
  today | tomorrow             события на сегодня или завтра
  list [--days 7] [--from ГГГГ-ММ-ДД] [--details]
  --file путь.ics              учебный календарь вместо своего`);
    process.exit(cmd ? 2 : 0);
  }
  const src = source();
  TZ = process.env.CALENDAR_TZ || "Europe/Moscow";
  try {
    new Intl.DateTimeFormat("ru-RU", { timeZone: TZ });
  } catch {
    fail(`Не знаю часовой пояс «${TZ}». Пример: CALENDAR_TZ=Europe/Moscow`);
  }
  const { from, to } = range();
  const list = await events(src, from, to);
  const head = `Календарь: ${src.name}${src.calendars ? ` (${src.calendars.join(", ")})` : ""} · пояс ${TZ}`;
  if (cmd === "check") console.log(`${head}\nДоступ есть. Событий на 7 дней: ${list.length}.`);
  else console.log(head);
  const byDay = new Map();
  for (const e of list) {
    const k = e.allDay ? localKey(e.start) : dayKey(e.start);
    if (!byDay.has(k)) byDay.set(k, []);
    byDay.get(k).push(e);
  }
  if (!list.length) {
    console.log("Событий нет.");
    return;
  }
  for (const [k, items] of [...byDay.entries()].sort()) {
    console.log(`\n${dayTitle(k)}`);
    for (const e of items) {
      const when = e.allDay ? "весь день  " : `${hm(e.start)}-${hm(e.end)}`;
      let line = `  ${when}  ${e.summary}`;
      if (e.location) line += `  (${e.location.slice(0, 80)})`;
      console.log(line);
      if (opts.details && e.description) console.log(`               ${e.description.slice(0, 200)}`);
    }
  }
}

main().catch((e) => fail(`Не удалось прочитать календарь: ${e.message}`));
