// Telegram-бот Scopus Monitor (Supabase Edge Function, webhook).
//
// Отвечает только владельцу (SCOPUS_BOT_CHAT_ID). Команды:
//   /mine [год]  — мои статьи в Scopus со статусом премии
//   /bonus       — мои статьи, за которые премия ещё не получена (с кнопками)
//   /add <DOI или название> — сданная статья: сообщу, когда появится в Scopus
//   /pending     — список ожидания
//   /del <номер> — убрать из списка ожидания
//   /stats       — сводка
//   /check       — запустить проверку Scopus сейчас (нужен GITHUB_DISPATCH_TOKEN)
//
// Секреты функции (с префиксом SCOPUS_, чтобы не задеть секреты других функций
// того же проекта): SCOPUS_BOT_TOKEN, SCOPUS_BOT_CHAT_ID, SCOPUS_BOT_WEBHOOK_SECRET,
// необязательно SCOPUS_GITHUB_DISPATCH_TOKEN и SCOPUS_GITHUB_REPO.
// SUPABASE_URL и SUPABASE_SERVICE_ROLE_KEY Supabase подставляет сам.

import { createClient } from "npm:@supabase/supabase-js@2";

const TOKEN = Deno.env.get("SCOPUS_BOT_TOKEN") ?? "";
const OWNERS = (Deno.env.get("SCOPUS_BOT_CHAT_ID") ?? "")
  .split(",")
  .map((s) => s.trim())
  .filter(Boolean);
const WEBHOOK_SECRET = Deno.env.get("SCOPUS_BOT_WEBHOOK_SECRET") ?? "";
const GH_TOKEN = Deno.env.get("SCOPUS_GITHUB_DISPATCH_TOKEN") ?? "";
const GH_REPO = Deno.env.get("SCOPUS_GITHUB_REPO") ?? "pavelaleks/gasu-scopus-monitor";

const db = createClient(
  Deno.env.get("SUPABASE_URL")!,
  Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!,
  { auth: { persistSession: false } },
);

const BONUS: Record<string, string> = {
  none: "⚪️",
  submitted: "📝",
  paid: "💰",
  rejected: "✖️",
};
const BONUS_TEXT: Record<string, string> = {
  none: "премия не подана",
  submitted: "подано на премию",
  paid: "премия получена",
  rejected: "отказ",
};

type Paper = {
  eid: string;
  scopus_id: string | null;
  doi: string | null;
  title: string;
  journal: string | null;
  year: number | null;
  quartile: string | null;
  bonus_status: string;
  first_seen_at: string | null;
};

const esc = (s: unknown) =>
  String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

const scopusLink = (p: Paper) =>
  p.scopus_id
    ? `https://www.scopus.com/pages/publications/${p.scopus_id}`
    : `https://www.scopus.com/record/display.uri?eid=${p.eid}&origin=resultslist`;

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

function bonusKeyboard(eid: string, status = "none") {
  const row: { text: string; callback_data: string }[] = [];
  if (status === "none") row.push({ text: "📝 Подал на премию", callback_data: `b:submitted:${eid}` });
  if (status === "none" || status === "submitted") {
    row.push({ text: "💰 Премия получена", callback_data: `b:paid:${eid}` });
  }
  if (status !== "none") row.push({ text: "↩️ Сбросить", callback_data: `b:none:${eid}` });
  return { inline_keyboard: [row] };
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
  "<b>Мониторинг Scopus</b>",
  "",
  "Каждый день проверяю Scopus и пишу, когда появляется ваша статья или статья ГАГУ.",
  "",
  "/mine — мои статьи (можно с годом: /mine 2026)",
  "/bonus — статьи, за которые премия ещё не получена",
  "/add DOI или название — сданная статья, сообщу когда проиндексируют",
  "/pending — список ожидания",
  "/del 3 — убрать №3 из списка ожидания",
  "/stats — сводка",
  "/check — проверить Scopus прямо сейчас",
  "",
  "Под каждой статьёй есть кнопки «Подал на премию» и «Премия получена».",
].join("\n");

function paperLine(p: Paper, i: number) {
  const q = p.quartile ? ` · ${p.quartile}` : "";
  return `${i}. ${BONUS[p.bonus_status] ?? ""} <a href="${scopusLink(p)}">${esc(p.title)}</a> — ${esc(p.journal)}, ${p.year ?? ""}${q}`;
}

async function cmdMine(chatId: number, arg: string) {
  let q = db.from("scopus_papers")
    .select("eid,scopus_id,doi,title,journal,year,quartile,bonus_status,first_seen_at")
    .eq("is_mine", true)
    .order("cover_date", { ascending: false, nullsFirst: false });
  const year = parseInt(arg, 10);
  if (year > 1990) q = q.eq("year", year);
  const { data, error } = await q.limit(60);
  if (error) throw error;
  const papers = (data ?? []) as Paper[];
  if (!papers.length) return send(chatId, year ? `За ${year} год статей нет.` : "Пока ни одной статьи в базе.");
  const lines = [`<b>Мои статьи в Scopus${year ? ` за ${year}` : ""}: ${papers.length}</b>`, ""];
  papers.forEach((p, i) => lines.push(paperLine(p, i + 1)));
  lines.push("", "⚪️ премия не подана · 📝 подано · 💰 получена");
  return send(chatId, lines.join("\n"));
}

async function cmdBonus(chatId: number) {
  const { data, error } = await db.from("scopus_papers")
    .select("eid,scopus_id,doi,title,journal,year,quartile,bonus_status,first_seen_at")
    .eq("is_mine", true)
    .in("bonus_status", ["none", "submitted"])
    .order("cover_date", { ascending: false, nullsFirst: false })
    .limit(15);
  if (error) throw error;
  const papers = (data ?? []) as Paper[];
  if (!papers.length) return send(chatId, "🎉 По всем вашим статьям премия получена.");
  await send(chatId, `<b>Премия ещё не получена: ${papers.length}${papers.length === 15 ? "+" : ""}</b>`);
  for (const p of papers) {
    const q = p.quartile ? ` · ${p.quartile}` : "";
    await send(
      chatId,
      `${BONUS[p.bonus_status]} <a href="${scopusLink(p)}">${esc(p.title)}</a>\n${esc(p.journal)}, ${p.year ?? ""}${q}\nСтатус: ${BONUS_TEXT[p.bonus_status]}`,
      { reply_markup: bonusKeyboard(p.eid, p.bonus_status) },
    );
  }
}

async function cmdAdd(chatId: number, arg: string) {
  const text = arg.trim();
  if (text.length < 8) {
    return send(chatId, "Пришлите DOI или название статьи: <code>/add 10.1234/abcd</code>");
  }
  const doi = extractDoi(text);
  if (doi) {
    const { data } = await db.from("scopus_papers").select("eid,scopus_id,title,bonus_status").ilike("doi", doi).limit(1);
    if (data?.length) {
      const p = data[0] as Paper;
      return send(chatId, `✅ Эта статья уже в Scopus:\n<a href="${scopusLink(p)}">${esc(p.title)}</a>`, {
        reply_markup: bonusKeyboard(p.eid, p.bonus_status),
      });
    }
  }
  const { data, error } = await db.from("scopus_watchlist")
    .insert({ query: text, doi: doi || null, title: doi ? null : text })
    .select("id")
    .single();
  if (error) throw error;
  return send(
    chatId,
    `👀 Добавил в ожидание под №${data.id}.\nПроверяю Scopus каждый день и напишу, как только статья появится.` +
      (doi ? "" : "\nИщу по названию, поэтому пришлите его точно, как в журнале. DOI надёжнее."),
  );
}

async function cmdPending(chatId: number) {
  const { data, error } = await db.from("scopus_watchlist")
    .select("id,query,added_at")
    .is("matched_at", null)
    .order("id");
  if (error) throw error;
  if (!data?.length) return send(chatId, "Список ожидания пуст. Добавить: /add DOI или название");
  const now = Date.now();
  const lines = [`<b>Ждут индексации: ${data.length}</b>`, ""];
  for (const item of data) {
    const days = Math.floor((now - Date.parse(item.added_at)) / 86_400_000);
    lines.push(`№${item.id} · ${esc(item.query)}\n    с ${ruDate(item.added_at)}, ${days} дн.`);
  }
  lines.push("", "Убрать: /del номер");
  return send(chatId, lines.join("\n"));
}

async function cmdDel(chatId: number, arg: string) {
  const id = parseInt(arg.replace(/\D/g, ""), 10);
  if (!id) return send(chatId, "Укажите номер: <code>/del 3</code>");
  const { data, error } = await db.from("scopus_watchlist").delete().eq("id", id).select("id");
  if (error) throw error;
  return send(chatId, data?.length ? `Убрал №${id} из списка ожидания.` : `№${id} не найден.`);
}

async function cmdStats(chatId: number) {
  const year = new Date().getUTCFullYear();
  const count = async (build: (q: any) => any) => {
    const { count, error } = await build(db.from("scopus_papers").select("eid", { count: "exact", head: true }));
    if (error) throw error;
    return count ?? 0;
  };
  const [mine, mineYear, gasuYear, none, submitted, paid] = await Promise.all([
    count((q) => q.eq("is_mine", true)),
    count((q) => q.eq("is_mine", true).eq("year", year)),
    count((q) => q.eq("is_gasu", true).eq("year", year)),
    count((q) => q.eq("is_mine", true).eq("bonus_status", "none")),
    count((q) => q.eq("is_mine", true).eq("bonus_status", "submitted")),
    count((q) => q.eq("is_mine", true).eq("bonus_status", "paid")),
  ]);
  const { count: pending } = await db.from("scopus_watchlist")
    .select("id", { count: "exact", head: true })
    .is("matched_at", null);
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
      `Мои статьи в Scopus: ${mine} (за ${year}: ${mineYear})`,
      `Статьи ГАГУ за ${year}: ${gasuYear}`,
      "",
      `⚪️ премия не подана: ${none}`,
      `📝 подано: ${submitted}`,
      `💰 получено: ${paid}`,
      "",
      `👀 ждут индексации: ${pending ?? 0}`,
      `Последняя проверка: ${lastText}`,
    ].join("\n"),
  );
}

async function cmdCheck(chatId: number) {
  if (!GH_TOKEN) {
    return send(chatId, "Ручной запуск не настроен (нет SCOPUS_GITHUB_DISPATCH_TOKEN). Проверка и так идёт каждый день.");
  }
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
      body: JSON.stringify({ ref: "main" }),
    },
  );
  if (res.status === 204) {
    return send(chatId, "🔄 Запустил проверку. Если найдётся новое — напишу через 2–3 минуты.");
  }
  return send(chatId, `Не получилось запустить проверку: GitHub ответил ${res.status}.`);
}

async function onCallback(cb: any) {
  const chatId = cb.message?.chat?.id;
  if (!OWNERS.includes(String(chatId))) return tg("answerCallbackQuery", { callback_query_id: cb.id });
  const [kind, status, eid] = String(cb.data ?? "").split(":");
  if (kind !== "b" || !(status in BONUS_TEXT) || !eid) {
    return tg("answerCallbackQuery", { callback_query_id: cb.id });
  }
  const { error } = await db.from("scopus_papers").update({ bonus_status: status }).eq("eid", eid);
  if (error) {
    console.error(error);
    return tg("answerCallbackQuery", { callback_query_id: cb.id, text: "Ошибка базы", show_alert: true });
  }
  await tg("editMessageReplyMarkup", {
    chat_id: chatId,
    message_id: cb.message.message_id,
    reply_markup: bonusKeyboard(eid, status),
  });
  return tg("answerCallbackQuery", { callback_query_id: cb.id, text: `${BONUS[status]} ${BONUS_TEXT[status]}` });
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
      return cmdMine(chatId, arg);
    case "/bonus":
      return cmdBonus(chatId);
    case "/add":
      return cmdAdd(chatId, arg);
    case "/pending":
      return cmdPending(chatId);
    case "/del":
      return cmdDel(chatId, arg);
    case "/stats":
      return cmdStats(chatId);
    case "/check":
      return cmdCheck(chatId);
    default:
      // Прислали DOI без команды — считаем, что это /add.
      if (!rawCmd.startsWith("/") && extractDoi(text)) return cmdAdd(chatId, text);
      return send(chatId, HELP);
  }
}

Deno.serve(async (req) => {
  if (req.method !== "POST") return new Response("ok");
  if (WEBHOOK_SECRET && req.headers.get("x-telegram-bot-api-secret-token") !== WEBHOOK_SECRET) {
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
