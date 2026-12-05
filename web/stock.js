function stockMode(profile) {
  return appState.useServerApi && Boolean(profile?.inventory?.length);
}

function clientKey(shopId, client) {
  return client === 2 ? shopId + ":2" : shopId;
}

function getClientSession(profile, client, mode = getActiveModeKey()) {
  const key = clientKey(profile.shopId, client);
  return appState.sessionsByMode[mode][key] ??= createInitialSession(profile, key, mode);
}

function selectClient(client) {
  appState.currentClient = stockMode(getCurrentProfile()) ? client : 1;
  render();
}

async function showClientOrder(client) {
  const profile = getCurrentProfile();
  selectClient(client);
  await refreshPurchases(getClientSession(profile, client));
  await refreshInventory(profile);
  render();
}

function approvalKey(session, payload) {
  const fingerprint = JSON.stringify(payload);
  const storageKey = "zks_approval:" + session.key;
  let saved = session.approvalRequest;
  try {
    saved ||= JSON.parse(localStorage.getItem(storageKey) || "null");
  } catch (_error) {
    // Continue with the in-memory key if storage is unavailable.
  }
  if (saved?.fingerprint !== fingerprint) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const requestId = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
    saved = { fingerprint, requestId };
  }
  session.approvalRequest = saved;
  try {
    localStorage.setItem(storageKey, JSON.stringify(saved));
  } catch (_error) {
    // The request can still be retried in this tab.
  }
  return saved.requestId;
}

function clearApprovalKey(session) {
  session.approvalRequest = null;
  try {
    localStorage.removeItem("zks_approval:" + session.key);
  } catch (_error) {
    // The in-memory key is already cleared.
  }
}

async function refreshInventory(profile) {
  if (!stockMode(profile)) return false;
  const shop = profile.shopId;
  const sequence = (appState.inventorySequence[shop] || 0) + 1;
  appState.inventorySequence[shop] = sequence;
  try {
    const stock = await apiRequest("GET", "/api/inventory?shopId=" + encodeURIComponent(shop));
    if (sequence === appState.inventorySequence[shop]) {
      const changed = Boolean(appState.inventoryErrors[shop]) ||
        JSON.stringify(appState.inventoryByShop[shop]) !== JSON.stringify(stock.materials);
      appState.inventoryByShop[shop] = stock.materials;
      appState.inventoryErrors[shop] = "";
      return changed;
    }
  } catch (error) {
    if (sequence === appState.inventorySequence[shop]) {
      const changed = appState.inventoryErrors[shop] !== error.message;
      delete appState.inventoryByShop[shop];
      appState.inventoryErrors[shop] = error.message;
      return changed;
    }
  }
  return false;
}

function renderInventory(profile) {
  const panel = document.getElementById("inventory-panel");
  panel.classList.toggle("hidden", !stockMode(profile));
  if (!stockMode(profile)) return;
  const rows = appState.inventoryByShop[profile.shopId] || [];
  document.getElementById("inventory-error").textContent = appState.inventoryErrors[profile.shopId] || "";
  document.getElementById("inventory-balances").innerHTML = rows.map(row =>
    `<div class="rounded-xl border border-slate-200 bg-slate-50 p-2 text-xs">
      <strong>${escapeHtml(row.name)}: доступно ${row.available} ${escapeHtml(row.unit)}</strong>
      <div class="text-slate-600">На складе ${row.onHand} · Резерв ${row.held} · Заказано ${row.committed}</div>
    </div>`
  ).join("");
  const inputs = document.getElementById("inventory-inputs");
  const values = JSON.stringify(rows.map(row => [profile.shopId, row.materialId, row.onHand]));
  if (inputs.dataset.values === values) return;
  inputs.dataset.values = values;
  inputs.innerHTML = rows.map(row =>
    `<label class="grid text-xs gap-1">${escapeHtml(row.name)}
      <input type="number" step="1" min="0" required name="${escapeHtml(row.materialId)}"
        value="${row.onHand}" class="w-24 rounded-lg border border-slate-300 px-2 py-1.5">
    </label>`
  ).join("");
}

async function saveInventory(event) {
  event.preventDefault();
  const profile = getCurrentProfile();
  if (!stockMode(profile)) return;
  const form = event.currentTarget;
  const submit = form.querySelector('button[type="submit"]');
  submit.disabled = true;
  try {
    const materials = Array.from(new FormData(form), ([materialId, onHand]) => ({
      materialId, onHand: Number(onHand)
    }));
    ++appState.inventorySequence[profile.shopId];
    const stock = await apiRequest("PUT", "/api/inventory", { shopId: profile.shopId, materials });
    appState.inventoryByShop[profile.shopId] = stock.materials;
    await refreshInventory(profile);
    document.getElementById("inventory-editor").open = false;
  } catch (error) {
    appState.inventoryErrors[profile.shopId] = error.message;
  } finally {
    submit.disabled = false;
    render();
  }
}

function showStockOffer(session, stock) {
  if (!stock || stock.available) {
    session.stockOffer = null;
    return false;
  }
  session.pendingClarification = null;
  const missing = stock.shortages.map(row =>
    `${row.name.toLowerCase()} — доступно ${row.available} из ${row.needed} ${row.unit.replace(/\.$/, "")}`
  ).join(", ");
  const last = session.messages.findLast(message => message.role === "user");
  const onlyWhite = /только бел|без розовых|ничего кроме бел/i.test(
    (last?.text || "") + " " + session.draft.requirements
  );
  const offer = onlyWhite ? null : stock.alternative;
  session.stockOffer = offer;
  let text = `Сейчас нужного количества не хватает: ${missing}.`;
  if (offer) {
    const items = offer.quote.items.map(item => item.name + (item.quantity > 1 ? ` × ${item.quantity}` : "")).join(" + ");
    const date = formatIsoDateRu(offer.quote.dueDate);
    const time = offer.quote.dueAt.slice(11, 16);
    const due = Math.max(0, offer.quote.requiredPrepaymentKopecks - (session.order?.paidKopecks || 0));
    text += ` Могу собрать «${items}» к тому же сроку — ${date} в ${time}. Итог ${formatRub(offer.quote.totalKopecks)}, к оплате ${formatRub(due)}. Согласны на замену и оформление заказа?`;
  } else {
    text += " Сейчас могу оставить заказ без оформления. Ссылка на оплату пока не создаётся.";
  }
  session.messages.push({ role: "assistant", text });
  return true;
}

async function acceptStockOffer(profile, session) {
  const offer = session.stockOffer;
  if (!offer || session.isBusy) return;
  session.stockOffer = null;
  session.draft = hydrateDraftFromOrder({ snapshot: offer.quote });
  session.quote = offer.quote;
  if (await approveDraftAsVersion(true, session, profile) && session.order.dueKopecks > 0) {
    await createPaymentLink(false, true, session);
  }
}

function declineStockOffer(session) {
  session.stockOffer = null;
  session.messages.push({
    role: "assistant",
    text: "Оставляю запрос на белые розы. Сейчас нужного количества нет, оплату не запрашиваю."
  });
  render();
}

function chatStatus(session, profile) {
  if (session.stockOffer) return "Предложена замена";
  if (session.isBusy || session.chatProcessing) return "Обрабатываю…";
  if (!session.order) return "Черновик";
  const order = session.order;
  const labels = Object.fromEntries(profile.inventory.map(row => [row.id, row.name.toLowerCase()]));
  const roses = (order.reservations || []).map(row => `${labels[row.materialId] || row.materialId} × ${row.quantity}`).join(", ");
  if (order.state === "active") return "Закреплено за заказом" + (roses ? " · " + roses : "");
  if (order.state === "canceled") return "Платёж отменён, временный резерв снят";
  if (order.state === "creating" || order.state === "review") return "Резерв сохранён, требуется сверка";
  return "Резерв до оплаты" + (roses ? " · " + roses : "");
}

function renderClientActions(session, profile, client) {
  const order = session.order;
  const active = appState.currentClient === client;
  const link = order?.state !== "canceled" && order?.dueKopecks > 0 && order?.payment?.url;
  const disabled = session.isBusy || session.chatProcessing ? "disabled" : "";
  const actionClass = "rounded-lg border border-slate-200 px-2 py-1 text-[11px] font-medium text-indigo-700 disabled:opacity-50";
  return `<div class="rounded-lg ${active ? "bg-indigo-50" : "bg-slate-50"} p-2 text-[11px]">
    <p class="font-medium text-slate-700">${escapeHtml(chatStatus(session, profile))}</p>
    <div class="mt-1 flex flex-wrap gap-1">
      <button type="button" class="${actionClass}" onclick="showClientOrder(${client})">Заказ клиента ${client}</button>
      ${link ? `<a class="${actionClass}" href="${escapeHtml(link)}" target="_blank" rel="noopener noreferrer">Оплатить ${formatRub(order.dueKopecks)}</a>` : ""}
      ${order?.payment && order.state !== "canceled" ? `<button type="button" class="${actionClass}" ${disabled} onclick="checkClient(${client})">Проверить оплату клиента ${client}</button>` : ""}
      ${session.stockOffer ? `
        <button type="button" class="${actionClass}" ${disabled} onclick="sendStockDecision(${client}, true)">Согласиться на замену</button>
        <button type="button" class="${actionClass}" ${disabled} onclick="sendStockDecision(${client}, false)">Оставить только белые</button>` : ""}
    </div>
  </div>`;
}

function checkClient(client) {
  const profile = getCurrentProfile();
  selectClient(client);
  return checkPaymentStatus(getClientSession(profile, client));
}

function sendStockDecision(client, accepted) {
  const profile = getCurrentProfile();
  selectClient(client);
  return submitChat(accepted ? "Да, согласен на замену." : "Нет, хочу только белые.", getClientSession(profile, client), profile);
}

async function refreshStockWorkspace() {
  const profile = getCurrentProfile();
  if (!stockMode(profile) || appState.stockRefreshInFlight) return;
  appState.stockRefreshInFlight = true;
  try {
    const sessions = [getClientSession(profile, 1), getClientSession(profile, 2)];
    let orderChanged = false;
    await Promise.all(sessions.map(async session => {
      const previous = session.order;
      if (!previous?.payment || ["active", "canceled"].includes(previous.state)) return;
      if (session.isBusy || session.chatProcessing) return;
      try {
        const order = await apiRequest("GET", "/api/orders/" + encodeURIComponent(previous.orderId));
        if (session.order !== previous || session.isBusy || session.chatProcessing) return;
        if (order.state === previous.state && order.payment?.status === previous.payment.status) return;
        session.order = order;
        orderChanged = true;
        if (order.state === "active") {
          session.messages.push({role: "assistant", text: "ЮKassa подтвердила оплату. Цветы закреплены за заказом."});
        } else if (order.state === "canceled") {
          session.messages.push({role: "assistant", text: "ЮKassa отменила платёж. Временный резерв снят."});
        }
      } catch (_error) {
        // Keep the last confirmed state while the connection recovers.
      }
    }));
    const inventoryChanged = await refreshInventory(profile);
    if (orderChanged) await Promise.all(sessions.map(session => refreshPurchases(session)));
    if (orderChanged || inventoryChanged) render();
  } finally {
    appState.stockRefreshInFlight = false;
  }
}
