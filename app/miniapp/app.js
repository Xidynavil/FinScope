"use strict";

const $ = (selector) => document.querySelector(selector);
const telegram = window.Telegram?.WebApp;
const form = $("#trade-form");
const dialog = $("#confirm-dialog");
let portfolio = null;
let currency = "RUB";
let filter = "all";
let page = "home";
let pending = null;
let busy = false;
let dirty = false;

// Use decimal strings for financial display, including values beyond Number's integer precision.
function amount(raw, code = "", signed = false) {
  const match = String(raw).match(/^(-?)(\d+)(?:\.(\d+))?$/);
  if (!match) return "—";
  const fraction = (match[3] || "").padEnd(2, "0");
  let cents = BigInt(match[2]) * 100n + BigInt(fraction.slice(0, 2));
  const rest = fraction.slice(2);
  if (rest && (rest[0] > "5" || (rest[0] === "5" && (/[1-9]/.test(rest.slice(1)) || cents % 2n === 1n)))) cents += 1n;
  const integer = (cents / 100n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, " ");
  const sign = cents === 0n ? "" : match[1] ? "−" : signed ? "+" : "";
  return sign + integer + "," + (cents % 100n).toString().padStart(2, "0") + (code ? " " + code : "");
}

function text(selector, value) { $(selector).textContent = value; }
function notice(selector, value) {
  text(selector, value || "");
  $(selector).hidden = !value;
}
function node(tag, className, value) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (value !== undefined) element.textContent = value;
  return element;
}
function tone(selector, value) {
  $(selector).classList.toggle("positive", !String(value).startsWith("-"));
  $(selector).classList.toggle("negative", String(value).startsWith("-"));
}
function moscowToday() {
  const pieces = new Intl.DateTimeFormat("en-GB", {timeZone: "Europe/Moscow", year: "numeric", month: "2-digit", day: "2-digit"}).formatToParts(new Date());
  const get = (type) => pieces.find((piece) => piece.type === type).value;
  return get("year") + "-" + get("month") + "-" + get("day");
}
function resetDate() {
  form.elements.date.value = moscowToday();
  form.elements.date.max = moscowToday();
}
function markDirty(value) {
  dirty = value;
  if (value) telegram?.enableClosingConfirmation?.();
  else telegram?.disableClosingConfirmation?.();
}

async function api(path, options = {}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 20000);
  try {
    const response = await fetch(path, {
      ...options, signal: controller.signal, cache: "no-store",
      headers: {"X-Telegram-Init-Data": telegram?.initData || "", ...options.headers},
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "Не удалось выполнить запрос.");
    return result;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("Ответ задерживается. Проверьте соединение и повторите запрос.");
    if (error instanceof TypeError) throw new Error("Нет соединения. Повторите запрос.");
    throw error;
  } finally { clearTimeout(timeout); }
}

function empty(target, title, description) {
  const wrapper = node("div", "empty");
  wrapper.append(node("strong", "", title), node("span", "", description));
  target.append(wrapper);
}
function renderHoldings() {
  const target = $("#holdings");
  target.replaceChildren();
  const positions = portfolio.positions.filter((position) => filter === "all" || position.kind === filter);
  for (const position of positions) {
    const row = node("article", "holding");
    const content = node("div", "holding-content");
    const top = node("div", "holding-top");
    top.append(node("strong", "", position.ticker), node("span", "", position.quantity + " шт."));
    content.append(top, node("p", "", position.kind === "stock" ? "Акция" : "Облигация"));
    for (const [code, value] of Object.entries(position.costs)) content.append(node("p", "", "Себестоимость " + amount(value, code)));
    content.append(node("p", "", position.average === null ? "Средняя себестоимость неизвестна" : "За бумагу " + amount(position.average, position.currency)));
    row.append(node("div", "asset-icon", position.ticker.slice(0, 2)), content);
    target.append(row);
  }
  if (!positions.length) empty(target, portfolio.positions.length ? "Таких позиций нет" : "Портфель пока пуст", "Добавьте покупку. Для уже имеющихся бумаг можно задать начальный остаток в боте.");
}

function render() {
  const currencies = Object.keys(portfolio.currencies);
  if (!currencies.includes(currency)) currency = currencies[0] || "RUB";
  const switches = $("#currencies");
  switches.replaceChildren();
  for (const code of currencies) {
    const button = node("button", "chip" + (code === currency ? " active" : ""), code);
    button.type = "button";
    button.setAttribute("aria-pressed", String(code === currency));
    button.addEventListener("click", () => { currency = code; render(); });
    switches.append(button);
  }
  const data = portfolio.currencies[currency];
  $("#demo").hidden = !portfolio.demo;
  text("#cost", data ? amount(data.cost, currency) : "—");
  text("#position-count", "Открытых позиций: " + portfolio.positions.length);
  text("#realized", data ? amount(data.realized, currency, true) : "—");
  text("#payments", data ? amount(data.payments, currency) : "—");
  text("#total", data ? amount(data.closed_total, currency, true) : "—");
  text("#fees", data ? "Комиссии " + amount(data.fees, currency) : "");
  tone("#realized", data?.realized || "0");
  tone("#total", data?.closed_total || "0");
  const missing = [];
  if (portfolio.unknown_cost) missing.push("Неполная себестоимость: " + portfolio.unknown_cost + " поз.");
  if (portfolio.skipped_sales) missing.push("Продаж вне расчёта: " + portfolio.skipped_sales);
  text("#limits", missing.join(" · "));
  $("#estimates").replaceChildren();
  $("#estimates").hidden = !data?.valued;
  if (data?.valued) {
    $("#estimates").append(node("div", "", "Оценка по ручным ценам " + amount(data.estimate, currency)));
    if (data.comparable) $("#estimates").append(node("div", "", "Нереализованный результат " + amount(data.unrealized, currency, true) + " · " + data.comparable + " поз."));
    $("#estimates").append(node("div", "note", "Оценено " + data.valued + " поз. в " + currency + " · даты цен " + portfolio.estimate_dates.join(", ")));
  }
  const recent = $("#recent");
  recent.replaceChildren();
  for (const item of portfolio.recent) {
    const row = node("article", "operation");
    const copy = node("div", "operation-copy");
    copy.append(node("p", "", item.description), node("small", "", item.date));
    row.append(node("div", "asset-icon", item.description.startsWith("Покупка") ? "+" : "·"), copy);
    recent.append(row);
  }
  if (!portfolio.recent.length) empty(recent, "Здесь начнётся ваша история", "Запишите первую покупку, чтобы увидеть показатели портфеля.");
  renderHoldings();
  $("#review-button").disabled = portfolio.demo;
  if (portfolio.demo) text("#review-button", "Запись отключена в демонстрации");
}

async function load() {
  $("#refresh").disabled = true;
  notice("#error", "");
  notice("#status", "Обновляем данные…");
  try {
    portfolio = await api("/api/portfolio");
    render();
  } catch (error) { notice("#error", error.message); }
  finally { $("#refresh").disabled = false; notice("#status", ""); }
}

function navigate(next) {
  if (!["home", "portfolio", "trade"].includes(next) || busy) return;
  if (page === "trade" && next !== "trade" && dirty && !window.confirm("Закрыть форму и сбросить введённые значения?")) return;
  if (page === "trade" && next !== "trade" && dirty) {
    form.reset(); resetDate(); pending = null; markDirty(false);
  }
  page = next;
  document.querySelectorAll(".view").forEach((element) => { element.hidden = element.id !== page; });
  document.querySelectorAll("[data-page]").forEach((button) => {
    button.classList.toggle("selected", button.dataset.page === page);
    button.setAttribute("aria-current", button.dataset.page === page ? "page" : "false");
  });
  if (page === "home") telegram?.BackButton?.hide();
  else telegram?.BackButton?.show();
  window.scrollTo(0, 0);
}

function readForm() {
  const result = Object.fromEntries(new FormData(form));
  for (const key of ["quantity", "price", "fee", "ticker"]) result[key] = result[key].trim();
  result.ticker = result.ticker.toUpperCase();
  if (!/^[0-9]{1,12}$/.test(result.quantity) || BigInt(result.quantity) === 0n) throw new Error("Введите целое положительное количество бумаг.");
  for (const key of ["price", "fee"]) {
    if (!/^[0-9]{1,12}(?:[.,][0-9]{1,8})?$/.test(result[key])) throw new Error("Проверьте цену и комиссию. До 12 цифр и 8 знаков после запятой.");
    result[key] = result[key].replace(",", ".");
  }
  if (!/[1-9]/.test(result.price)) throw new Error("Цена должна быть больше нуля.");
  if (result.date > moscowToday()) throw new Error("Укажите сегодняшнюю или прошедшую дату.");
  return result;
}

form.addEventListener("input", () => { pending = null; markDirty(true); });
form.elements.kind.addEventListener("change", () => {
  text("#price-note", form.elements.kind.value === "bond" ? "Для облигации укажите денежную цену с НКД за одну бумагу." : "Используйте код бумаги из портфеля, если позиция уже есть.");
});
form.addEventListener("submit", (event) => {
  event.preventDefault();
  notice("#error", "");
  notice("#save-error", "");
  try {
    if (!pending) pending = {...readForm(), request_id: crypto.randomUUID()};
    const entries = [
      ["Операция", pending.side === "buy" ? "Покупка" : "Продажа"],
      ["Бумага", pending.ticker + (pending.kind === "bond" ? " · облигация" : " · акция")],
      ["Дата", pending.date], ["Количество", pending.quantity + " шт."],
      ["Цена", amount(pending.price, pending.currency)], ["Комиссия", amount(pending.fee, pending.currency)],
    ];
    $("#confirmation").replaceChildren();
    for (const [label, value] of entries) $("#confirmation").append(node("dt", "", label), node("dd", "", value));
    dialog.showModal();
  } catch (error) { notice("#error", error.message); }
});

$("#save-trade").addEventListener("click", async () => {
  if (busy || !pending || portfolio?.demo) return;
  busy = true;
  $("#save-trade").disabled = true;
  $("#edit-trade").disabled = true;
  notice("#save-error", "");
  try {
    const result = await api("/api/trades", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(pending)});
    dialog.close();
    form.reset(); resetDate(); markDirty(false); pending = null;
    busy = false;
    navigate("home");
    await load();
    notice("#status", "Сделка №" + result.trade_id + " сохранена.");
    telegram?.HapticFeedback?.notificationOccurred("success");
  } catch (error) {
    notice("#save-error", error.message);
    telegram?.HapticFeedback?.notificationOccurred("error");
  } finally {
    busy = false;
    $("#save-trade").disabled = false;
    $("#edit-trade").disabled = false;
  }
});
dialog.addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
$("#edit-trade").addEventListener("click", () => { if (!busy) dialog.close(); });
$("#cancel-form").addEventListener("click", () => navigate("home"));
document.querySelectorAll("[data-page]").forEach((button) => button.addEventListener("click", () => navigate(button.dataset.page)));
document.querySelectorAll(".add-trade").forEach((button) => button.addEventListener("click", () => navigate("trade")));
document.querySelectorAll("[data-filter]").forEach((button) => button.addEventListener("click", () => {
  filter = button.dataset.filter;
  document.querySelectorAll("[data-filter]").forEach((item) => {
    item.classList.toggle("active", item === button);
    item.setAttribute("aria-pressed", String(item === button));
  });
  if (portfolio) renderHoldings();
}));
$("#refresh").addEventListener("click", load);
window.addEventListener("beforeunload", (event) => {
  if (dirty) { event.preventDefault(); event.returnValue = ""; }
});
function theme() {
  document.body.classList.toggle("dark", telegram?.colorScheme === "dark");
  telegram?.setHeaderColor?.(telegram?.colorScheme === "dark" ? "#17231e" : "#f4f6f5");
}
telegram?.ready();
telegram?.expand();
telegram?.onEvent("themeChanged", theme);
telegram?.BackButton?.onClick(() => {
  if (dialog.open && !busy) dialog.close();
  else navigate("home");
});
theme();
resetDate();
load();
