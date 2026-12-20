#!/usr/bin/env node
// Скилл mail: почта ТОЛЬКО на чтение. IMAP с паролем приложения или папка с файлами .eml (учебный набор).
// Ничего не отправляет, не удаляет, не помечает прочитанным: ящик открывается в режиме «только чтение».
// Запуск из BOOST/projects/assistant:
//   node ../../2-personal-agent/skills/mail/mail.mjs check [--dir папка-с-eml]
//   node ../../2-personal-agent/skills/mail/mail.mjs list [--days 3] [--limit 20] [--unseen] [--dir папка-с-eml]
//   node ../../2-personal-agent/skills/mail/mail.mjs read <номер> [--dir папка-с-eml]
// Доступ - только в .env текущей рабочей папки: MAIL_ADDRESS, MAIL_APP_PASSWORD, при необходимости MAIL_IMAP_HOST.
// С --dir .env не читается, подключения к почте нет; --days и --unseen относятся только к IMAP.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SKILL_DIR = path.dirname(fileURLToPath(import.meta.url));

const argv = process.argv.slice(2);
const cmd = argv.shift();
const opts = {};
const pos = [];
for (let i = 0; i < argv.length; i++) {
  const a = argv[i];
  if (a.startsWith("--")) opts[a.slice(2)] = argv[i + 1] && !argv[i + 1].startsWith("--") ? argv[++i] : true;
  else pos.push(a);
}

function fail(msg, code = 1) {
  console.error(msg);
  process.exit(code);
}

for (const key of Object.keys(opts)) {
  if (!["dir", "days", "limit", "unseen"].includes(key)) fail(`Неизвестный флаг --${key}.`, 2);
}

for (const key of ["dir", "days", "limit"]) {
  if (opts[key] !== undefined && (typeof opts[key] !== "string" || !opts[key].trim())) fail(`После --${key} нужно значение.`, 2);
}

for (const key of ["days", "limit"]) {
  if (opts[key] !== undefined && (!Number.isSafeInteger(Number(opts[key])) || Number(opts[key]) < 1)) fail(`--${key}: нужно положительное целое число.`, 2);
}

async function libs() {
  try {
    const { ImapFlow } = await import("imapflow");
    const { simpleParser } = await import("mailparser");
    return { ImapFlow, simpleParser };
  } catch {
    fail(`Не установлены библиотеки скилла. Выполни один раз:\n  npm ci --ignore-scripts --prefix "${SKILL_DIR}"`);
  }
}

function loadEnv() {
  // Запускай из BOOST/projects/assistant: читаем только .env этой рабочей папки.
  const f = path.join(process.cwd(), ".env");
  if (!fs.existsSync(f)) return null;
  for (const line of fs.readFileSync(f, "utf8").split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$/);
    if (m && !process.env[m[1]]) process.env[m[1]] = m[2].trim().replace(/^["']|["']$/g, "");
  }
  return f;
}

const HOSTS = [
  [/@(yandex\.(ru|com|by|kz)|ya\.ru|narod\.ru)$/i, "imap.yandex.ru"],
  [/@(mail\.ru|bk\.ru|inbox\.ru|list\.ru|internet\.ru)$/i, "imap.mail.ru"],
  [/@(gmail\.com|googlemail\.com)$/i, "imap.gmail.com"],
  [/@(outlook\.com|hotmail\.com|live\.com)$/i, "outlook.office365.com"],
];

function access() {
  const envFile = loadEnv();
  const user = process.env.MAIL_ADDRESS;
  const pass = process.env.MAIL_APP_PASSWORD;
  if (!user || !pass) fail(`Нет доступа к почте. В .env текущей рабочей папки projects/assistant нужны MAIL_ADDRESS и MAIL_APP_PASSWORD${envFile ? ` (нашёл ${envFile})` : ""}.`, 3);
  const host = process.env.MAIL_IMAP_HOST || (HOSTS.find(([re]) => re.test(user)) || [])[1];
  if (!host) fail("Не знаю адрес IMAP для этой почты. Добавь в .env MAIL_IMAP_HOST=<адрес сервера>, его пишут в справке почты.", 3);
  return { user, pass, host };
}

const short = (s, n) => (s || "").replace(/\s+/g, " ").trim().slice(0, n);
const who = (a) => (a?.value || []).map((x) => (x.name ? `${x.name} <${x.address}>` : x.address)).join(", ") || a?.text || "";
const day = (d) => (d ? new Date(d).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "");

async function connect() {
  const { ImapFlow } = await libs();
  const { user, pass, host } = access();
  const client = new ImapFlow({ host, port: 993, secure: true, auth: { user, pass }, logger: false });
  try {
    await client.connect();
  } catch (e) {
    const t = String(e?.responseText || e?.message || e);
    fail(
      /auth|login|credentials|password/i.test(t)
        ? "Почта не пустила: проверь адрес и пароль приложения (не обычный пароль) и что в настройках почты включён доступ по IMAP."
        : `Не подключился к ${host}: ${short(t, 200)}`,
      3,
    );
  }
  await client.mailboxOpen("INBOX", { readOnly: true });
  return client;
}

async function fromDir(dir) {
  const { simpleParser } = await libs();
  const files = fs.readdirSync(dir).filter((f) => f.endsWith(".eml")).sort();
  const out = [];
  for (const f of files) out.push({ id: f, mail: await simpleParser(fs.readFileSync(path.join(dir, f))) });
  return out;
}

async function cmdCheck() {
  if (opts.dir) {
    const rows = await fromDir(opts.dir);
    console.log(`Почта читается: ${rows.length} писем (учебный набор ${opts.dir}). Подключение к IMAP не выполнялось.`);
    return;
  }
  const client = await connect();
  const st = await client.status("INBOX", { messages: true, unseen: true });
  console.log(`Подключился к почте ${process.env.MAIL_ADDRESS} только на чтение. Во «Входящих» писем: ${st.messages}, непрочитанных: ${st.unseen}.`);
  await client.logout();
}

async function cmdList() {
  const limit = Number(opts.limit || 20);
  if (opts.dir) {
    const rows = await fromDir(opts.dir);
    for (const { id, mail } of rows.slice(-limit)) console.log(`${id} | ${day(mail.date)} | ${who(mail.from)} | ${short(mail.subject, 120)}`);
    console.log(`Писем: ${rows.length} (учебный набор ${opts.dir}).`);
    return;
  }
  const client = await connect();
  const since = new Date(Date.now() - Number(opts.days || 3) * 864e5);
  const query = { since };
  if (opts.unseen) query.seen = false;
  const uids = (await client.search(query, { uid: true })) || [];
  const pick = uids.slice(-limit);
  if (!pick.length) console.log(`За ${opts.days || 3} дн. писем нет.`);
  else
    for await (const m of client.fetch(pick, { envelope: true, flags: true }, { uid: true })) {
      const e = m.envelope || {};
      const from = (e.from || []).map((x) => (x.name ? `${x.name} <${x.address}>` : x.address)).join(", ");
      console.log(`${m.uid} | ${day(e.date)} | ${from} | ${short(e.subject, 120)}${m.flags?.has("\\Seen") ? "" : " | не прочитано"}`);
    }
  console.log(`Показано ${pick.length} из ${uids.length} за ${opts.days || 3} дн. Открыть письмо: read <номер>.`);
  await client.logout();
}

async function cmdRead() {
  const id = pos[0] || fail("Нужен номер письма из list.");
  const { simpleParser } = await libs();
  let mail;
  if (opts.dir) {
    if (/[\\/]/.test(id) || !id.endsWith(".eml")) fail("Нужно имя файла .eml из list, без пути к другой папке.", 2);
    const f = path.join(opts.dir, id);
    if (!fs.existsSync(f)) fail(`Нет файла ${f}`);
    mail = await simpleParser(fs.readFileSync(f));
  } else {
    const client = await connect();
    const m = await client.fetchOne(id, { source: true }, { uid: true });
    await client.logout();
    if (!m?.source) fail(`Письмо ${id} не нашёл.`);
    mail = await simpleParser(m.source);
  }
  const text = mail.text || (mail.html ? mail.html.replace(/<[^>]+>/g, " ") : "");
  console.log(`От: ${who(mail.from)}\nКому: ${who(mail.to)}\nДата: ${day(mail.date)}\nТема: ${mail.subject || ""}`);
  if (mail.attachments?.length) console.log(`Вложения: ${mail.attachments.map((a) => a.filename).join(", ")}`);
  console.log(`\n${short(text, 4000)}`);
}

const table = { check: cmdCheck, list: cmdList, read: cmdRead };
if (!table[cmd]) {
  console.log("Команды: check [--dir папка] | list [--days 3] [--limit 20] [--unseen] [--dir папка] | read <номер> [--dir папка]");
  process.exit(cmd ? 2 : 0);
}
try {
  await table[cmd]();
} catch (e) {
  fail(`Не удалось прочитать почту: ${e.message}`);
}
