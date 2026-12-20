#!/usr/bin/env node
// Скилл metrics: цифры бизнеса из таблицы CSV - для утреннего брифа. Только чтение. Курс Boost Pro (11.11.2026).
// Источник (только в .env текущей рабочей папки BOOST/projects/assistant): METRICS_CSV_URL - ссылка «Опубликовать в интернете → CSV» из Google Таблиц или любая ссылка на CSV;
// или METRICS_FILE - путь к файлу CSV. Учебный файл: --file <путь> --demo (даты сдвигаются: последняя строка = вчера).
// Первая колонка - дата (ГГГГ-ММ-ДД или ДД.ММ.ГГГГ), остальные - числа. Разделитель - запятая или точка с запятой.
// Команды: check | yesterday | week | table [--days 14]. Только встроенные модули Node.js.
// Запуск: node ../../2-personal-agent/skills/metrics/metrics.mjs yesterday --file ../../2-personal-agent/data/metrics.csv --demo
// С --file .env не читается, подключений нет. --demo сдвигает даты только в памяти; «вчера» определяется по UTC.
import fs from "node:fs";
import path from "node:path";

const argv = process.argv.slice(2);
const cmd = argv.shift();
const opts = {};
for (let i = 0; i < argv.length; i++) {
  if (argv[i].startsWith("--")) {
    const k = argv[i].slice(2);
    opts[k] = argv[i + 1] !== undefined && !argv[i + 1].startsWith("--") ? argv[++i] : true;
  }
}
const fail = (m, c = 1) => {
  console.error(m);
  process.exit(c);
};

for (const key of Object.keys(opts)) {
  if (!["file", "days", "demo"].includes(key)) fail(`Неизвестный флаг --${key}.`, 2);
}

for (const key of ["file", "days"]) {
  if (opts[key] !== undefined && (typeof opts[key] !== "string" || !opts[key].trim())) fail(`После --${key} нужно значение.`, 2);
}

if (opts.days !== undefined && (!Number.isSafeInteger(Number(opts.days)) || Number(opts.days) < 1)) fail("--days: нужно положительное целое число.", 2);

function loadEnv() {
  const f = path.join(process.cwd(), ".env");
  if (!fs.existsSync(f)) return;
  for (const line of fs.readFileSync(f, "utf8").split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$/);
    if (m && !process.env[m[1]]) process.env[m[1]] = m[2].trim().replace(/^["']|["']$/g, "");
  }
}

async function readSource() {
  if (opts.file) return { text: fs.readFileSync(path.resolve(String(opts.file)), "utf8"), from: `файл ${opts.file}` };
  loadEnv();
  if (process.env.METRICS_FILE) return { text: fs.readFileSync(path.resolve(process.env.METRICS_FILE), "utf8"), from: "файл METRICS_FILE" };
  const url = process.env.METRICS_CSV_URL;
  if (!url) fail("Нет источника цифр. Впиши в .env METRICS_CSV_URL= (ссылка на CSV) или METRICS_FILE= (путь к файлу), для учебного файла добавь --file <путь> --demo.", 3);
  const r = await fetch(url, { signal: AbortSignal.timeout(20000) }).catch((e) => fail(`Таблица не открылась: ${e.message}`, 4));
  if (!r.ok) fail(`Таблица ответила ${r.status}. Проверь, что ссылка - «Опубликовать в интернете → CSV».`, 4);
  return { text: await r.text(), from: "ссылка METRICS_CSV_URL" };
}

function parseDate(s) {
  s = s.trim();
  let m = s.match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (m) return `${m[1]}-${m[2]}-${m[3]}`;
  m = s.match(/^(\d{1,2})\.(\d{1,2})\.(\d{4})/);
  if (m) return `${m[3]}-${m[2].padStart(2, "0")}-${m[1].padStart(2, "0")}`;
  return null;
}
const num = (s) => {
  const v = String(s ?? "").replace(/[\s ₽$€%]/g, "").replace(",", ".");
  return v === "" || isNaN(Number(v)) ? null : Number(v);
};
const iso = (d) => d.toISOString().slice(0, 10);
const addDays = (s, n) => {
  const d = new Date(`${s}T12:00:00Z`);
  d.setUTCDate(d.getUTCDate() + n);
  return iso(d);
};
const DOW = ["вс", "пн", "вт", "ср", "чт", "пт", "сб"];
const ru = (s) => `${DOW[new Date(`${s}T12:00:00Z`).getUTCDay()]} ${s.slice(8, 10)}.${s.slice(5, 7)}`;
const fmt = (v) => (v === null ? "-" : Math.abs(v) >= 1000 ? Math.round(v).toLocaleString("ru-RU") : String(Math.round(v * 10) / 10).replace(".", ","));

function parse(text) {
  const lines = text.replace(/^﻿/, "").split(/\r?\n/).filter((l) => l.trim());
  if (lines.length < 2) fail("В таблице меньше двух строк.", 5);
  const sep = (lines[0].match(/;/g) || []).length > (lines[0].match(/,/g) || []).length ? ";" : ",";
  const split = (l) => l.split(sep).map((x) => x.trim().replace(/^"|"$/g, ""));
  const head = split(lines[0]);
  const rows = [];
  for (const l of lines.slice(1)) {
    const c = split(l);
    const d = parseDate(c[0] || "");
    if (!d) continue;
    rows.push({ date: d, v: head.slice(1).map((_, i) => num(c[i + 1])) });
  }
  rows.sort((a, b) => a.date.localeCompare(b.date));
  if (!rows.length) fail("Не нашёл ни одной строки с датой в первой колонке.", 5);
  return { names: head.slice(1), rows };
}

function shiftDemo(t) {
  const today = iso(new Date());
  const last = t.rows[t.rows.length - 1].date;
  const diff = Math.round((new Date(`${addDays(today, -1)}T12:00:00Z`) - new Date(`${last}T12:00:00Z`)) / 86400000);
  for (const r of t.rows) r.date = addDays(r.date, diff);
}

function pct(a, b) {
  if (a === null || b === null || !b) return null;
  return Math.round(((a - b) / Math.abs(b)) * 100);
}

async function main() {
  if (!["check", "yesterday", "week", "table"].includes(cmd)) {
    console.log("Команды: check | yesterday | week | table [--days 14]. Учебный файл: --file <путь> --demo");
    process.exit(cmd ? 2 : 0);
  }
  const { text, from } = await readSource();
  const t = parse(text);
  if (opts.demo) shiftDemo(t);
  const by = new Map(t.rows.map((r) => [r.date, r]));
  const yest = addDays(iso(new Date()), -1);
  if (cmd === "check") {
    console.log(`Цифры читаются (${from}): ${t.rows.length} строк, с ${t.rows[0].date} по ${t.rows[t.rows.length - 1].date}. Метрики: ${t.names.join("; ")}.`);
    if (!by.has(yest)) console.log(`Строки за вчера (${yest}) нет - бриф покажет последний день из таблицы.`);
    return;
  }
  if (cmd === "yesterday") {
    const day = by.get(yest) || t.rows[t.rows.length - 1];
    const prev = by.get(addDays(day.date, -7));
    const week = t.rows.filter((r) => r.date < day.date && r.date >= addDays(day.date, -7));
    console.log(`Цифры за ${ru(day.date)}${day.date !== yest ? " (последний день в таблице)" : ""}:`);
    t.names.forEach((n, i) => {
      const v = day.v[i];
      const avgVals = week.map((r) => r.v[i]).filter((x) => x !== null);
      const avg = avgVals.length ? avgVals.reduce((a, b) => a + b, 0) / avgVals.length : null;
      const p1 = prev ? pct(v, prev.v[i]) : null;
      const p2 = pct(v, avg);
      const flag = (p1 !== null && Math.abs(p1) >= 15) || (p2 !== null && Math.abs(p2) >= 15) ? " ⚠" : "";
      const parts = [];
      if (p1 !== null) parts.push(`${p1 > 0 ? "+" : ""}${p1}% к ${ru(prev.date)}`);
      if (p2 !== null) parts.push(`${p2 > 0 ? "+" : ""}${p2}% к среднему за 7 дней`);
      console.log(`- ${n}: ${fmt(v)}${parts.length ? ` (${parts.join(", ")})` : ""}${flag}`);
    });
    console.log("⚠ - отклонение 15% и больше: стоит посмотреть причину.");
    return;
  }
  if (cmd === "week" || cmd === "table") {
    const days = cmd === "week" ? 7 : Number(opts.days || 14);
    const last = t.rows[t.rows.length - 1].date;
    const rows = t.rows.filter((r) => r.date > addDays(last, -days));
    if (cmd === "table") {
      console.log(["дата", ...t.names].join(" | "));
      for (const r of rows) console.log([ru(r.date), ...r.v.map(fmt)].join(" | "));
      return;
    }
    console.log(`За 7 дней по ${ru(last)}:`);
    t.names.forEach((n, i) => {
      const vals = rows.map((r) => r.v[i]).filter((x) => x !== null);
      const sum = vals.reduce((a, b) => a + b, 0);
      const avg = fmt(vals.length ? sum / vals.length : null);
      // средние и оценки не складываем: сумма у них ничего не значит
      if (/сред|оценк|рейтинг|%|конверс|доля/i.test(n)) console.log(`- ${n}: в среднем ${avg}`);
      else console.log(`- ${n}: сумма ${fmt(sum)}, в среднем за день ${avg}`);
    });
    return;
  }
}
main().catch((e) => fail(`Не удалось прочитать таблицу: ${e.message}`));
