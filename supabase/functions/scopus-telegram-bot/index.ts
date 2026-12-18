// Telegram-бот Scopus Monitor (Supabase Edge Function, webhook).
//
// Отвечает только владельцу (SCOPUS_BOT_CHAT_ID). Команды:
//   /mine [год]   — все мои статьи (Scopus и Белый список, ✅ — и там и там)
//   /scopus [год] — только Scopus, с квартилями
//   /wl [год]     — только журналы Белого списка, по уровням
//   /doi <DOI>    — уровень журнала в Белом списке и есть ли он в Scopus; кнопка «Это моя статья»
//   /stats       — сводка
//   /list [период] — мои статьи: Word по ГОСТ, Word по APA и Excel
//   /gasu [период] — сводка по статьям ГАГУ и Excel
//   /author <ORCID или Scopus ID> [период] — публикации другого человека: сводка, ГОСТ и Excel
//   /check       — запустить проверку Scopus сейчас (нужен SCOPUS_GITHUB_DISPATCH_TOKEN)
//
// Служебные адреса (GET):
//   ?setup=1 — подключить webhook Telegram к этой функции и меню команд.
//              Безопасно открыть кому угодно: webhook всегда ставится на саму функцию.
//   ?cron=1  — запустить workflow scopus_notify.yml в GitHub (зовёт pg_cron раз в день).
//              Не чаще раза в 30 минут, чтобы посторонний не тратил лимит Scopus.
//
// Секреты функции (с префиксом SCOPUS_, чтобы не задеть секреты других функций
// того же проекта): SCOPUS_BOT_TOKEN, SCOPUS_BOT_CHAT_ID, SCOPUS_BOT_WEBHOOK_SECRET,
// необязательно SCOPUS_GITHUB_DISPATCH_TOKEN и SCOPUS_GITHUB_REPO.
// Секрет webhook по умолчанию выводится из токена бота (SCOPUS_BOT_WEBHOOK_SECRET
// задавать не обязательно).
// SUPABASE_URL и SUPABASE_SERVICE_ROLE_KEY Supabase подставляет сам.

import { createClient } from "npm:@supabase/supabase-js@2";

const TOKEN = Deno.env.get("SCOPUS_BOT_TOKEN") ?? "";
const OWNERS = (Deno.env.get("SCOPUS_BOT_CHAT_ID") ?? "")
  .split(",")
  .map((s) => s.trim())
  .filter(Boolean);
const FUNCTION_URL = `${Deno.env.get("SUPABASE_URL")}/functions/v1/scopus-telegram-bot`;
const GH_TOKEN = Deno.env.get("SCOPUS_GITHUB_DISPATCH_TOKEN") ?? "";
const GH_REPO = Deno.env.get("SCOPUS_GITHUB_REPO") ?? "pavelaleks/gasu-scopus-monitor";

const db = createClient(
  Deno.env.get("SUPABASE_URL")!,
  Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!,
  { auth: { persistSession: false } },
);

type Paper = {
  eid: string;
  scopus_id: string | null;
  doi: string | null;
  title: string;
  journal: string | null;
  year: number | null;
  quartile: string | null;
  first_seen_at: string | null;
  wl_level?: number | null;
  wl_level_now?: number | null;
  source?: string | null;
};

const PAPER_FIELDS = "eid,scopus_id,doi,title,journal,year,quartile,first_seen_at,wl_level,wl_level_now,source";

async function webhookSecret(): Promise<string> {
  const explicit = Deno.env.get("SCOPUS_BOT_WEBHOOK_SECRET") ?? "";
  if (explicit) return explicit;
  if (!TOKEN) return "";
  // То же значение вычисляет .github/workflows/supabase_setup.yml.
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`scopus-monitor:${TOKEN}`));
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("").slice(0, 48);
}

const COMMANDS = [
  { command: "mine", description: "Все мои статьи: Scopus и Белый список" },
  { command: "scopus", description: "Только Scopus: квартили" },
  { command: "wl", description: "Только Белый список: уровни" },
  { command: "list", description: "Файлы ГОСТ, APA, Excel (/list wl 2025)" },
  { command: "doi", description: "Проверить статью или журнал по DOI" },
  { command: "gasu", description: "Сводка по статьям ГАГУ" },
  { command: "author", description: "Публикации человека по ORCID / Scopus ID" },
  { command: "stats", description: "Сводка" },
  { command: "check", description: "Проверить сейчас" },
  { command: "help", description: "Справка" },
];

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body, null, 2), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });

const esc = (s: unknown) =>
  String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

const inScopus = (p: Paper) => (p.source ?? "scopus") === "scopus";

const scopusLink = (p: Paper) =>
  !inScopus(p)
    ? `https://doi.org/${p.doi ?? ""}`
    : p.scopus_id
    ? `https://www.scopus.com/pages/publications/${p.scopus_id}`
    : `https://www.scopus.com/record/display.uri?eid=${p.eid}&origin=resultslist`;

// «Scopus Q1 · БС 2», «только БС 3», «Scopus Q2 · нет в БС»
function badges(p: Paper): string {
  const parts: string[] = [];
  if (inScopus(p)) parts.push(p.quartile ? `Scopus ${p.quartile}` : "Scopus");
  if (p.wl_level) {
    const now = p.wl_level_now && p.wl_level_now !== p.wl_level ? ` (сейчас ${p.wl_level_now})` : "";
    parts.push(`${inScopus(p) ? "" : "только "}БС ${p.wl_level}${now}`);
  } else {
    parts.push("нет в БС");
  }
  return parts.join(" · ");
}

const ruDate = (iso: string | null) =>
  iso ? `${iso.slice(8, 10)}.${iso.slice(5, 7)}.${iso.slice(0, 4)}` : "";

function normalizeDoi(value: string): string {
  let text = value.trim().toLowerCase();
  for (const prefix of ["https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi.org/", "doi:"]) {
    if (text.startsWith(prefix)) text = text.slice(prefix.length);
  }
  return text.replace(/[.,;]+$/, "");
}

function extractDoi(text: string): string {
  const m = text.match(/10\.\d{4,9}\/[^\s"<>]+/i);
  return m ? normalizeDoi(m[0]) : "";
}

// Кнопка «Это моя статья» для статьи вне базы. В callback_data не больше 64 байт.
function mineKeyboard(doi: string) {
  const data = `m:${doi}`;
  if (new TextEncoder().encode(data).length > 64) return undefined;
  return { inline_keyboard: [[{ text: "➕ Это моя статья — добавить", callback_data: data }]] };
}

async function tg(method: string, payload: Record<string, unknown>) {
  const res = await fetch(`https://api.telegram.org/bot${TOKEN}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) console.error(method, res.status, await res.text());
  return res;
}

const send = (chatId: number | string, text: string, extra: Record<string, unknown> = {}) =>
  tg("sendMessage", {
    chat_id: chatId,
    text: text.length > 4000 ? text.slice(0, 3990) + "\n…" : text,
    parse_mode: "HTML",
    disable_web_page_preview: true,
    ...extra,
  });

const HELP = [
  "<b>Мониторинг Scopus и Белого списка</b>",
  "",
  "Каждый день проверяю Scopus, Crossref и OpenAlex и пишу, когда выходит ваша статья или появляется статья ГАГУ.",
  "У каждой статьи два показателя: квартиль Scopus и уровень Белого списка (БС 1 — высший, 4 — низший) на год публикации.",
  "",
  "/mine — все мои статьи; где статья и в Scopus, и в Белом списке, стоит ✅ (/mine 2026)",
  "/scopus — только статьи в Scopus, с квартилями (/scopus 2025)",
  "/wl — только статьи в журналах Белого списка, по уровням (/wl 2025)",
  "/list — файлы ГОСТ, APA и Excel: /list, /list scopus 2025, /list wl 2021-2026",
  "/doi DOI — уровень журнала в Белом списке и есть ли он в Scopus; можно просто прислать DOI",
  "/gasu — сводка по статьям ГАГУ (/gasu 2025, /gasu 2021-2026)",
  "/author ORCID или Scopus ID — публикации другого человека (можно просто прислать ORCID)",
  "/stats — сводка",
  "/check — проверить прямо сейчас",
].join("\n");

function paperLine(p: Paper, i: number) {
  const both = inScopus(p) && p.wl_level ? "✅ " : "";
  return `${i}. ${both}<a href="${scopusLink(p)}">${esc(p.title)}</a> — ${esc(p.journal)}, ${p.year ?? ""} · <i>${badges(p)}</i>`;
}

type View = "all" | "scopus" | "wl";

async function cmdPapers(chatId: number, view: View, arg: string) {
  let q = db.from("scopus_papers")
    .select(PAPER_FIELDS)
    .eq("is_mine", true)
    .order("cover_date", { ascending: false, nullsFirst: false });
  const year = parseInt(arg, 10);
  if (year > 1990) q = q.eq("year", year);
  if (view === "scopus") q = q.eq("source", "scopus");
  if (view === "wl") q = q.not("wl_level", "is", null);
  const { data, error } = await q.limit(100);
  if (error) throw error;
  let papers = (data ?? []) as Paper[];
  const period = year > 1990 ? ` за ${year}` : "";
  const what = { all: "Мои статьи", scopus: "Мои статьи в Scopus", wl: "Мои статьи в Белом списке" }[view];
  if (!papers.length) return send(chatId, `${what}${period}: нет.`);
  const lines = [`<b>${what}${period}: ${papers.length}</b>`];
  if (view === "all") {
    const scopus = papers.filter(inScopus).length;
    const wl = papers.filter((p) => p.wl_level).length;
    const both = papers.filter((p) => inScopus(p) && p.wl_level).length;
    lines.push(`В Scopus: ${scopus} · в Белом списке: ${wl} · ✅ и там и там: ${both}`);
  }
  if (view === "scopus") {
    const qs = ["Q1", "Q2", "Q3", "Q4"].map((q) => `${q} — ${papers.filter((p) => p.quartile === q).length}`);
    lines.push(`${qs.join(", ")} · в Белом списке из них: ${papers.filter((p) => p.wl_level).length}`);
  }
  if (view === "wl") {
    const lv = [1, 2, 3, 4].map((l) => `ур. ${l} — ${papers.filter((p) => p.wl_level === l).length}`);
    lines.push(`${lv.join(", ")} · в Scopus из них: ${papers.filter(inScopus).length}`);
    papers = [...papers].sort((a, b) => (a.wl_level ?? 9) - (b.wl_level ?? 9) || (b.year ?? 0) - (a.year ?? 0));
  }
  lines.push("");
  papers.forEach((p, i) => lines.push(paperLine(p, i + 1)));
  lines.push("", "БС — уровень Белого списка на год публикации (1 — высший). Файлы: /list");
  return send(chatId, lines.join("\n"));
}

async function cmdDoi(chatId: number, arg: string) {
  const doi = extractDoi(arg);
  if (!doi) return send(chatId, "Пришлите DOI: <code>/doi 10.17223/19986645/90/8</code>");
  const { data } = await db.from("scopus_papers")
    .select(`${PAPER_FIELDS},is_mine`)
    .ilike("doi", doi)
    .limit(1);
  const known = data?.[0] as (Paper & { is_mine: boolean }) | undefined;
  if (known?.is_mine) {
    return send(chatId, `✅ Это ваша статья, она уже в списке:\n<a href="${scopusLink(known)}">${esc(known.title)}</a>\n${badges(known)}`);
  }
  const work = await crossrefWork(doi);
  if (!work) {
    return send(chatId, "DOI не найден в Crossref: статья ещё не вышла или DOI с ошибкой.");
  }
  const journal = await findJournal(work.issns, work.journal);
  const level = journal ? levelForYear(journal, work.year, work.date) : null;
  const lines = [
    `<a href="https://doi.org/${esc(doi)}">${esc(work.title)}</a>`,
    `${esc(work.journal)}, ${work.year ?? ""}`,
    "",
  ];
  if (journal && level) {
    const now = journal.level_now && journal.level_now !== level ? ` (сейчас ${journal.level_now})` : "";
    lines.push(`📗 Белый список: уровень ${level}${now}`);
  } else if (journal) {
    lines.push(`📗 Белый список: на год публикации журнала в списке не было${journal.level_now ? ` (сейчас уровень ${journal.level_now})` : ""}`);
  } else {
    lines.push("📗 Белый список: журнала нет");
  }
  if (known) {
    lines.push(`Scopus: статья проиндексирована${known.quartile ? `, ${known.quartile}` : ""}`);
  } else if (journal) {
    lines.push(`Scopus: журнал ${journal.in_scopus ? "индексируется" : "не индексируется"}`);
  }
  // Свою статью можно добавить в список, если её не нашли по ORCID (издатель не передал ORCID).
  const canAdd = Boolean(known) || Boolean(journal && level);
  return send(chatId, lines.join("\n"), canAdd ? { reply_markup: mineKeyboard(doi) } : {});
}

async function addMine(doi: string): Promise<string> {
  const { data } = await db.from("scopus_papers").select("eid").ilike("doi", doi).limit(1);
  if (data?.length) {
    const { error } = await db.from("scopus_papers").update({ is_mine: true }).eq("eid", data[0].eid);
    if (error) throw error;
    return "Добавил в ваши статьи";
  }
  const work = await crossrefWork(doi);
  if (!work) return "Crossref не ответил, попробуйте позже";
  const journal = await findJournal(work.issns, work.journal);
  const level = journal ? levelForYear(journal, work.year, work.date) : null;
  if (!journal || !level) return "Журнала нет в Белом списке — не добавляю";
  const { error } = await db.from("scopus_papers").upsert({
    eid: await nonScopusEid(doi),
    doi,
    title: work.title,
    journal: work.journal,
    cover_date: work.date || null,
    year: work.year,
    volume: work.volume,
    issue: work.issue,
    pages: work.pages,
    authors: work.authors,
    issns: work.issns,
    is_mine: true,
    is_gasu: false,
    source: "crossref",
    wl_level: level,
    wl_level_now: journal.level_now,
    wl_title: journal.title,
    first_seen_at: new Date().toISOString(),
    notified_at: new Date().toISOString(),
  }, { onConflict: "eid" });
  if (error) throw error;
  return "Добавил в ваши статьи (/wl)";
}

type WlJournal = {
  title: string;
  levels: Record<string, number>;
  level_now: number | null;
  discontinued: string | null;
  in_scopus: boolean;
};

const normIssn = (v: string) => v.toUpperCase().replace(/[^0-9X]/g, "");

async function findJournal(issns: string[], title: string): Promise<WlJournal | null> {
  for (const issn of issns) {
    const { data } = await db.from("scopus_whitelist")
      .select("title,levels,level_now,discontinued,in_scopus")
      .contains("issns", [issn])
      .limit(1);
    if (data?.length) return data[0] as WlJournal;
  }
  if (title) {
    const { data } = await db.from("scopus_whitelist")
      .select("title,levels,level_now,discontinued,in_scopus")
      .ilike("title", title.replace(/[%_]/g, " "))
      .limit(1);
    if (data?.length) return data[0] as WlJournal;
  }
  return null;
}

// Как whitelist.Journal.level_for_year: последний пересмотр не позже года публикации (не раньше 2023).
function levelForYear(j: WlJournal, year: number | null, pubDate: string): number | null {
  if (j.discontinued) {
    const when = pubDate || (year ? `${year}-12-31` : "");
    if (!when || when >= j.discontinued) return null;
  }
  const target = year ? Math.max(year, 2023) : Infinity;
  const revisions = Object.entries(j.levels).map(([y, l]) => [Number(y), Number(l)]).sort((a, b) => b[0] - a[0]);
  for (const [revYear, level] of revisions) if (revYear <= target) return level;
  return null;
}

// Тот же ключ, что openalex.nonscopus_eid: "wl-" + первые 16 знаков sha1(DOI).
async function nonScopusEid(doi: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-1", new TextEncoder().encode(normalizeDoi(doi)));
  return "wl-" + Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("").slice(0, 16);
}

async function crossrefWork(doi: string) {
  try {
    const res = await fetch(`https://api.crossref.org/works/${encodeURIComponent(doi)}`, {
      headers: { "User-Agent": "scopus-monitor-bot" },
    });
    if (!res.ok) return null;
    const m = (await res.json())?.message ?? {};
    const parts: number[] = (m.issued ?? m["published-print"] ?? m["published-online"])?.["date-parts"]?.[0] ?? [];
    const year = parts[0] ?? null;
    const date = parts.length === 3 ? `${parts[0]}-${String(parts[1]).padStart(2, "0")}-${String(parts[2]).padStart(2, "0")}` : "";
    const initials = (given: string) => given.split(/[\s.-]+/).filter(Boolean).map((g) => `${g[0].toUpperCase()}.`).join("");
    return {
      title: String(m.title?.[0] ?? "").replace(/\s+/g, " ").trim(),
      journal: String(m["container-title"]?.[0] ?? ""),
      issns: [...new Set((m.ISSN ?? []).map(normIssn).filter((i: string) => i.length === 8))] as string[],
      year,
      date,
      volume: m.volume ?? null,
      issue: m.issue ?? null,
      pages: m.page ?? null,
      authors: (m.author ?? [])
        .map((a: any) => [a.family, initials(a.given ?? "")].filter(Boolean).join(" "))
        .filter(Boolean)
        .slice(0, 50)
        .join(", ") || null,
    };
  } catch (err) {
    console.error("Crossref", err);
    return null;
  }
}

async function cmdStats(chatId: number) {
  const year = new Date().getUTCFullYear();
  const count = async (build: (q: any) => any) => {
    const { count, error } = await build(db.from("scopus_papers").select("eid", { count: "exact", head: true }));
    if (error) throw error;
    return count ?? 0;
  };
  const mine = (q: any) => q.eq("is_mine", true);
  const [all, allYear, scopus, wl, both, wlYear, gasuYear, ...levels] = await Promise.all([
    count(mine),
    count((q) => mine(q).eq("year", year)),
    count((q) => mine(q).eq("source", "scopus")),
    count((q) => mine(q).not("wl_level", "is", null)),
    count((q) => mine(q).eq("source", "scopus").not("wl_level", "is", null)),
    count((q) => mine(q).not("wl_level", "is", null).eq("year", year)),
    count((q) => q.eq("is_gasu", true).eq("year", year)),
    ...[1, 2, 3, 4].map((l) => count((q) => mine(q).eq("wl_level", l))),
  ]);
  const { data: runs } = await db.from("scopus_runs")
    .select("started_at,ok,error")
    .order("id", { ascending: false })
    .limit(1);
  const last = runs?.[0];
  const lastText = last
    ? `${ruDate(last.started_at)} ${last.started_at.slice(11, 16)} UTC — ${last.ok ? "успешно" : last.ok === false ? "ошибка" : "идёт"}`
    : "ещё не было";
  return send(
    chatId,
    [
      "<b>Сводка</b>",
      "",
      `Мои статьи: ${all} (за ${year}: ${allYear})`,
      `• в Scopus: ${scopus}`,
      `• в Белом списке: ${wl} (за ${year}: ${wlYear})`,
      `  ур. 1 — ${levels[0]}, ур. 2 — ${levels[1]}, ур. 3 — ${levels[2]}, ур. 4 — ${levels[3]}`,
      `• ✅ и там и там: ${both}`,
      `Статьи ГАГУ за ${year}: ${gasuYear}`,
      "",
      `Последняя проверка: ${lastText}`,
    ].join("\n"),
  );
}

async function dispatchWorkflow(inputs?: Record<string, string>): Promise<number> {
  const res = await fetch(
    `https://api.github.com/repos/${GH_REPO}/actions/workflows/scopus_notify.yml/dispatches`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${GH_TOKEN}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "scopus-monitor-bot",
      },
      body: JSON.stringify(inputs ? { ref: "main", inputs } : { ref: "main" }),
    },
  );
  if (res.status !== 204) console.error("GitHub dispatch", res.status, await res.text());
  return res.status;
}

async function cmdCheck(chatId: number) {
  if (!GH_TOKEN) {
    return send(chatId, "Ручной запуск не настроен (нет SCOPUS_GITHUB_DISPATCH_TOKEN). Проверка и так идёт каждый день.");
  }
  const status = await dispatchWorkflow({ report: "true" });
  if (status === 204) {
    return send(chatId, "🔄 Запустил проверку. Итог пришлю через 1–2 минуты.");
  }
  return send(chatId, `Не получилось запустить проверку: GitHub ответил ${status}.`);
}

const PERIOD_RE = /^(\d{4})(?:\s*[-–—]\s*(\d{4}))?$/;

const LIST_KINDS: Record<string, string> = { scopus: "scopus", "скопус": "scopus", wl: "wl", "бс": "wl", "белый": "wl" };

async function cmdTask(chatId: number, task: "list" | "gasu", arg: string) {
  const words = arg.trim().split(/\s+/).filter(Boolean);
  const kind = task === "list" ? LIST_KINDS[words[0]?.toLowerCase() ?? ""] ?? "" : "";
  const period = (kind ? words.slice(1) : words).join(" ");
  if (period && !PERIOD_RE.test(period)) {
    return send(chatId, `Не понял период «${esc(period)}». Пример: <code>/${task} 2025</code> или <code>/${task} 2021-2026</code>` +
      (task === "list" ? "\nТолько Scopus или только Белый список: <code>/list scopus 2025</code>, <code>/list wl 2025</code>" : ""));
  }
  if (!GH_TOKEN) {
    return send(chatId, "Не настроен запуск задач (нет SCOPUS_GITHUB_DISPATCH_TOKEN).");
  }
  const status = await dispatchWorkflow({ task, args: `${kind} ${period}`.trim() });
  if (status !== 204) return send(chatId, `Не получилось запустить: GitHub ответил ${status}.`);
  const what = task === "list"
    ? `Готовлю список ваших статей${kind === "scopus" ? " в Scopus" : kind === "wl" ? " в Белом списке" : ""}${period ? ` за ${period}` : ""}: ГОСТ, APA и Excel.`
    : `Готовлю сводку по ГАГУ за ${period || "текущий год"}.`;
  return send(chatId, `⏳ ${what}\nПришлю через 1–3 минуты.`);
}

const ORCID_RE = /\b(\d{4}-\d{4}-\d{4}-\d{3}[\dXx])\b/;

async function cmdAuthor(chatId: number, arg: string) {
  const text = arg.trim().replace(/https?:\/\/orcid\.org\//i, "");
  const orcid = text.match(ORCID_RE);
  const authid = text.match(/^(\d{8,})\b/);
  const ident = orcid?.[1] ?? authid?.[1] ?? "";
  const period = (orcid ? text.replace(orcid[0], "") : text.slice(ident.length)).trim();
  if (!ident) {
    return send(
      chatId,
      "Пришлите ORCID или Scopus Author ID:\n<code>/author 0000-0002-1825-0097</code>\n<code>/author 57190000000 2021-2026</code>",
    );
  }
  if (period && !PERIOD_RE.test(period)) {
    return send(chatId, `Не понял период «${esc(period)}». Пример: <code>/author ${ident} 2021-2026</code>`);
  }
  if (!GH_TOKEN) return send(chatId, "Не настроен запуск задач (нет SCOPUS_GITHUB_DISPATCH_TOKEN).");
  const status = await dispatchWorkflow({ task: "author", args: `${ident} ${period}`.trim() });
  if (status !== 204) return send(chatId, `Не получилось запустить: GitHub ответил ${status}.`);
  return send(chatId, `⏳ Ищу публикации ${esc(ident)}${period ? ` за ${period}` : ""} в Scopus.\nПришлю сводку, ГОСТ и Excel через 1–3 минуты.`);
}

async function onCallback(cb: any) {
  const chatId = cb.message?.chat?.id;
  if (!OWNERS.includes(String(chatId))) return tg("answerCallbackQuery", { callback_query_id: cb.id });
  const data = String(cb.data ?? "");
  if (data.startsWith("m:")) {
    const text = await addMine(data.slice(2));
    await tg("editMessageReplyMarkup", { chat_id: chatId, message_id: cb.message.message_id, reply_markup: { inline_keyboard: [] } });
    return tg("answerCallbackQuery", { callback_query_id: cb.id, text });
  }
  // Старые кнопки премии: отметки больше не ведём, просто убираем кнопки.
  await tg("editMessageReplyMarkup", { chat_id: chatId, message_id: cb.message.message_id, reply_markup: { inline_keyboard: [] } });
  return tg("answerCallbackQuery", { callback_query_id: cb.id, text: "Отметки о премии больше не ведутся" });
}

async function onMessage(msg: any) {
  const chatId = msg.chat?.id;
  const text: string = (msg.text ?? "").trim();
  if (!OWNERS.includes(String(chatId))) {
    return send(chatId, `Это личный бот. Ваш chat_id: <code>${chatId}</code>`);
  }
  const [rawCmd] = text.split(/\s+/);
  const cmd = rawCmd.toLowerCase().replace(/@.*$/, "");
  const arg = text.slice(rawCmd.length).trim();
  switch (cmd) {
    case "/start":
    case "/help":
      return send(chatId, HELP);
    case "/mine":
      return cmdPapers(chatId, "all", arg);
    case "/scopus":
      return cmdPapers(chatId, "scopus", arg);
    case "/wl":
    case "/bs":
      return cmdPapers(chatId, "wl", arg);
    case "/doi":
    case "/add":
      return cmdDoi(chatId, arg);
    case "/stats":
      return cmdStats(chatId);
    case "/check":
      return cmdCheck(chatId);
    case "/list":
      return cmdTask(chatId, "list", arg);
    case "/gasu":
      return cmdTask(chatId, "gasu", arg);
    case "/author":
      return cmdAuthor(chatId, arg);
    default:
      // Прислали DOI без команды — это /doi.
      if (!rawCmd.startsWith("/") && extractDoi(text)) return cmdDoi(chatId, text);
      // Прислали ORCID без команды — это /author.
      if (!rawCmd.startsWith("/") && ORCID_RE.test(text)) return cmdAuthor(chatId, text);
      return send(chatId, HELP);
  }
}

async function setup() {
  if (!TOKEN) return json({ ok: false, error: "Секрет SCOPUS_BOT_TOKEN не задан" }, 500);
  const hook = await tg("setWebhook", {
    url: FUNCTION_URL,
    secret_token: await webhookSecret(),
    allowed_updates: ["message", "callback_query"],
  });
  const commands = await tg("setMyCommands", { commands: COMMANDS });
  const me = await (await fetch(`https://api.telegram.org/bot${TOKEN}/getMe`)).json();
  return json({
    ok: hook.ok && commands.ok,
    bot: me?.result?.username ?? null,
    webhook: hook.ok ? "подключён" : "ошибка",
    owners_configured: OWNERS.length > 0,
    github_dispatch_configured: Boolean(GH_TOKEN),
  });
}

async function cron() {
  if (!GH_TOKEN) return json({ ok: false, error: "SCOPUS_GITHUB_DISPATCH_TOKEN не задан" }, 500);
  const since = new Date(Date.now() - 30 * 60_000).toISOString();
  const { data } = await db.from("scopus_runs").select("id").gte("started_at", since).limit(1);
  if (data?.length) return json({ ok: true, skipped: "проверка уже была за последние 30 минут" });
  const status = await dispatchWorkflow();
  return json({ ok: status === 204, github_status: status }, status === 204 ? 200 : 502);
}

Deno.serve(async (req) => {
  if (req.method === "GET") {
    const params = new URL(req.url).searchParams;
    if (params.has("setup")) return setup();
    if (params.has("cron")) return cron();
    return new Response("ok");
  }
  if (req.method !== "POST") return new Response("ok");
  const secret = await webhookSecret();
  if (!secret || req.headers.get("x-telegram-bot-api-secret-token") !== secret) {
    return new Response("forbidden", { status: 401 });
  }
  const update = await req.json().catch(() => ({}));
  try {
    if (update.callback_query) await onCallback(update.callback_query);
    else if (update.message) await onMessage(update.message);
  } catch (err) {
    console.error(err);
    const chatId = update.message?.chat?.id ?? update.callback_query?.message?.chat?.id;
    if (chatId && OWNERS.includes(String(chatId))) {
      await send(chatId, `⚠️ Ошибка: <code>${esc((err as Error)?.message ?? err)}</code>`);
    }
  }
  // Telegram всегда получает 200, иначе будет повторять одно и то же сообщение.
  return new Response("ok");
});
