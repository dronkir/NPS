const $ = (id) => document.getElementById(id);

const PAGE_SIZE = 100;

const MODES = {
    network: {},
    city: { select: "city", label: "Город", all: "Выберите город" },
    group: { select: "group", label: "Группа клиник", all: "Выберите группу" },
    clinic: { select: "clinic", label: "Клиника", all: "Выберите клинику" },
    specialization: {
        select: "specialization",
        label: "Специализация (причина записи)",
        all: "Выберите специализацию",
    },
    doctor: { search: true, label: "ФИО врача", datalist: true },
    patient: { search: true, label: "ФИО пациента" },
};

const CAMPAIGNS = ["primary", "secondary", "all"];

const state = {
    campaign: "primary",
    mode: "network",
    offset: 0,
    filters: null,
};


// ============================================================
// Утилиты
// ============================================================

async function api(url) {
    const response = await fetch(url);

    if (response.status === 401) {
        goToLogin();
        throw new Error("unauthorized");
    }

    if (!response.ok) {
        let message = `HTTP ${response.status}`;

        try {
            const data = await response.json();
            message = data.error || message;
        } catch (_) { /* не JSON */ }

        throw new Error(message);
    }

    return response.json();
}

function escapeHtml(value) {
    return String(value ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
}

function avg(value) {
    return value === null || value === undefined
        ? "—"
        : Number(value).toFixed(2);
}

function scoreCell(value) {
    if (value === null || value === undefined) {
        return '<td class="score muted">—</td>';
    }

    const tone = value >= 9 ? "good" : value <= 6 ? "bad" : "mid";

    return `<td class="score"><span class="pill ${tone}">${value}</span></td>`;
}

function nps(value) {
    if (value === null || value === undefined) return "—";

    return value > 0 ? `+${value}` : String(value);
}

function dateRu(iso) {
    if (!iso) return "—";

    const [y, m, d] = iso.slice(0, 10).split("-");

    return `${d}.${m}.${y}`;
}

function orNone(text, fallback = "Не указан") {
    return text ? escapeHtml(text) : `<span class="muted">${fallback}</span>`;
}

function showError(message) {
    $("error").textContent = message;
    $("error").classList.remove("hidden");
}

function hideError() {
    $("error").classList.add("hidden");
}


// ============================================================
// Параметры
// ============================================================

function selectOptions(kind) {
    const f = state.filters;
    const none = f.none_value;

    const plain = (values) =>
        values.map((v) => ({
            value: v || none,
            text: v || "Не указан",
        }));

    if (kind === "city") return plain(f.cities);
    if (kind === "group") return plain(f.groups);

    if (kind === "specialization") {
        return f.specializations.map((v) => ({
            value: v || none,
            text: v || "Не указана",
        }));
    }

    if (kind === "clinic") {
        return f.clinics.map((c) => ({
            value: c.id,
            text: c.name,
            group: c.city || "Город не указан",
        }));
    }

    return [];
}

function fillSelect(kind, placeholder) {
    const select = $("valueSelect");
    const options = selectOptions(kind);

    let html = `<option value="">${escapeHtml(placeholder)}</option>`;
    let currentGroup = null;

    for (const o of options) {
        if (o.group !== undefined && o.group !== currentGroup) {
            if (currentGroup !== null) html += "</optgroup>";
            html += `<optgroup label="${escapeHtml(o.group)}">`;
            currentGroup = o.group;
        }

        html += `<option value="${escapeHtml(o.value)}">${escapeHtml(o.text)}</option>`;
    }

    if (currentGroup !== null) html += "</optgroup>";

    select.innerHTML = html;

    return options.length;
}

function setMode(mode, { keepValues = false } = {}) {
    state.mode = mode;

    function setCampaignTab(campaign) {
    state.campaign = campaign;

    document.querySelectorAll("#campaignTabs button").forEach((btn) => {
        const active = btn.dataset.campaign === campaign;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active);
    });
}

document.querySelectorAll("#campaignTabs button").forEach((btn) => {
    btn.addEventListener("click", async () => {
        if (btn.dataset.campaign === state.campaign) return;

        setCampaignTab(btn.dataset.campaign);

        // Списки клиник/врачей у обзвонов разные — перечитываем,
        // сохранив выбранное значение, если оно есть и в новом списке.
        const value = $("valueSelect").value;

        try {
            await loadFilters();
            setMode(state.mode, { keepValues: true });
            $("valueSelect").value = value;
        } catch (error) {
            showError(`Не удалось загрузить фильтры: ${error.message}`);
        }

        run();
    });
});

document.querySelectorAll("#modeTabs button").forEach((btn) => {
        const active = btn.dataset.mode === mode;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active);
    });

    const cfg = MODES[mode];

    $("qField").classList.toggle("hidden", !cfg.search);
    $("valueField").classList.toggle("hidden", !cfg.select);
    $("hint").classList.add("hidden");

    if (cfg.search) {
        $("qLabel").textContent = cfg.label;

        if (cfg.datalist) {
            $("qInput").setAttribute("list", "doctorList");
        } else {
            $("qInput").removeAttribute("list");
        }

        if (!keepValues) $("qInput").value = "";
    }

    if (cfg.select) {
        $("valueLabel").textContent = cfg.label;

        const count = fillSelect(cfg.select, cfg.all);

        if (cfg.select === "group" && state.filters.groups.every((g) => !g)) {
            $("hint").textContent =
                "Группы клиник не заданы. Заполните поле group в clinics.json — " +
                "файл подхватится без перезапуска.";
            $("hint").classList.remove("hidden");
        } else if (!count) {
            $("hint").textContent = "За выбранный период данных нет.";
            $("hint").classList.remove("hidden");
        }
    }
}

function params({ paged = true } = {}) {
    const p = new URLSearchParams();
    const cfg = MODES[state.mode];

    p.set("campaign", state.campaign);
    p.set("mode", state.mode);

    if (cfg.search && $("qInput").value.trim()) {
        p.set("q", $("qInput").value.trim());
    }

    if (cfg.select && $("valueSelect").value) {
        p.set("value", $("valueSelect").value);
    }

    if ($("dateFrom").value) p.set("date_from", $("dateFrom").value);
    if ($("dateTo").value) p.set("date_to", $("dateTo").value);
    if ($("sortSelect").value) p.set("sort", $("sortSelect").value);

    p.set("answered", $("answeredOnly").checked ? "1" : "0");

    if (paged) {
        p.set("limit", PAGE_SIZE);
        p.set("offset", state.offset);
    }

    return p;
}

function needsValue() {
    const cfg = MODES[state.mode];

    return cfg.select && !$("valueSelect").value;
}

function saveToUrl() {
    const p = params({ paged: false });
    // Путь страницы как есть: снаружи отчёт может жить под /nps/.
    history.replaceState(null, "", `${location.pathname}?${p}`);
}

function restoreFromUrl() {
    const p = new URLSearchParams(location.search);
    const mode = MODES[p.get("mode")] ? p.get("mode") : "network";

    setCampaignTab(CAMPAIGNS.includes(p.get("campaign")) ? p.get("campaign") : "primary");

    if (p.has("date_from")) $("dateFrom").value = p.get("date_from");
    if (p.has("date_to")) $("dateTo").value = p.get("date_to");
    if (p.has("sort")) $("sortSelect").value = p.get("sort");
    if (p.get("answered") === "0") $("answeredOnly").checked = false;

    $("qInput").value = p.get("q") || "";

    setMode(mode, { keepValues: true });

    if (p.has("value")) $("valueSelect").value = p.get("value");

    // По умолчанию — последние 30 дней.
    if (!location.search) {
        const to = new Date();
        const from = new Date();
        from.setDate(to.getDate() - 30);

        $("dateTo").value = to.toISOString().slice(0, 10);
        $("dateFrom").value = from.toISOString().slice(0, 10);
    }
}


// ============================================================
// Отрисовка
// ============================================================

function renderSummary(s) {
    $("sumTotal").textContent = s.total ?? 0;
    $("sumComments").textContent = `с комментарием: ${s.comment_count ?? 0}`;

    // Главная цифра — NPS, средняя оценка — в подписи.
    $("sumClinic").textContent = nps(s.clinic_nps);
    $("sumClinicNps").textContent =
        `Средняя оценка ${avg(s.clinic_average)} · оценок: ${s.clinic_count ?? 0}`;

    $("sumDoctor").textContent = nps(s.doctor_nps);
    $("sumDoctorNps").textContent =
        `Средняя оценка ${avg(s.doctor_average)} · оценок: ${s.doctor_count ?? 0}`;

    const from = $("dateFrom").value;
    const to = $("dateTo").value;

    $("sumPeriod").textContent =
        from || to
            ? `${from ? dateRu(from) : "…"} — ${to ? dateRu(to) : "…"}`
            : "Весь период";
}

function renderBreakdown(b) {
    const panel = $("breakdownPanel");

    if (!b || !b.rows.length) {
        panel.classList.add("hidden");
        return;
    }

    panel.classList.remove("hidden");

    $("breakdownTitle").textContent = `Итоги: ${b.title.toLowerCase()}`;
    $("breakdownHead").textContent = b.title;
    $("breakdownCount").textContent = `${b.rows.length}`;

    $("breakdownBody").innerHTML = b.rows.map((r) => `
        <tr>
            <td>${orNone(r.name)}</td>
            <td>${r.total}</td>
            <td class="score">${nps(r.clinic_nps)}</td>
            <td>${avg(r.clinic_average)}</td>
            <td class="score">${nps(r.doctor_nps)}</td>
            <td>${avg(r.doctor_average)}</td>
        </tr>
    `).join("");
}

function rowHtml(r) {
    // Разговор раскрывается отдельной строкой на всю ширину таблицы —
    // текст виден целиком, без прокрутки вбок.
    const transcript = r.transcript
        ? '<button type="button" class="link-button transcript-toggle" aria-expanded="false">▸ Показать</button>'
        : '<span class="muted">Нет записи</span>';

    const transcriptRow = r.transcript
        ? `<tr class="transcript-row hidden">
               <td colspan="10"><div class="transcript-box">
                   <div class="transcript-head">
                       Разговор: ${orNone(r.patient_name, "Без ФИО")} · ${dateRu(r.visit_date)}
                       <button type="button" class="link-button transcript-close">Свернуть</button>
                   </div>
                   <pre class="transcript">${escapeHtml(r.transcript)}</pre>
               </div></td>
           </tr>`
        : "";

    const doctor = r.doctor_name
        ? `${escapeHtml(r.doctor_name)}${
            r.doctor_position
                ? `<div class="sub">${escapeHtml(r.doctor_position)}</div>`
                : ""
        }`
        : '<span class="muted">Не указан</span>';

    return `
        <tr class="row-main">
            <td>${orNone(r.patient_name, "Без ФИО")}</td>
            <td class="nowrap">${dateRu(r.visit_date)}</td>
            <td>${orNone(r.city)}</td>
            <td>${orNone(r.specialization, "Не указана")}</td>
            <td>${orNone(r.clinic_name, "Не указана")}</td>
            ${scoreCell(r.clinic_score)}
            <td>${doctor}</td>
            ${scoreCell(r.doctor_score)}
            <td class="comment-cell">${r.comment ? escapeHtml(r.comment) : '<span class="muted">—</span>'}</td>
            <td>${transcript}</td>
        </tr>
        ${transcriptRow}
    `;
}

function renderRows(rows, total, append) {
    const body = $("rowsBody");

    if (!append) {
        body.innerHTML = rows.length
            ? ""
            : '<tr><td colspan="10" class="empty">По заданным условиям отзывов нет. Расширьте период или снимите флажок «Только состоявшиеся разговоры».</td></tr>';
    }

    body.insertAdjacentHTML("beforeend", rows.map(rowHtml).join(""));

    const shown = state.offset + rows.length;

    $("rowsCount").textContent = total ? `показано ${shown} из ${total}` : "";
    $("moreBtn").classList.toggle("hidden", shown >= total);

    syncTopScroll();
}


// ============================================================
// Разговор: раскрыть / свернуть
// ============================================================

function toggleTranscript(mainRow, open) {
    const row = mainRow?.nextElementSibling;

    if (!row || !row.classList.contains("transcript-row")) return;

    const show = open ?? row.classList.contains("hidden");
    const btn = mainRow.querySelector(".transcript-toggle");

    row.classList.toggle("hidden", !show);
    mainRow.classList.toggle("expanded", show);

    if (btn) {
        btn.textContent = show ? "▾ Скрыть" : "▸ Показать";
        btn.setAttribute("aria-expanded", show);
    }

    syncTopScroll();
}

$("rowsBody").addEventListener("click", (event) => {
    const toggle = event.target.closest(".transcript-toggle");

    if (toggle) {
        toggleTranscript(toggle.closest("tr"));
        return;
    }

    const close = event.target.closest(".transcript-close");

    if (close) {
        const mainRow = close.closest("tr").previousElementSibling;
        toggleTranscript(mainRow, false);
        mainRow.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
});


// ============================================================
// Верхняя полоса прокрутки (прилипает к верху окна)
// ============================================================

function syncTopScroll() {
    const wrap = $("rowsWrap");
    const top = $("topScroll");
    const overflow = wrap.scrollWidth > wrap.clientWidth + 1;

    top.classList.toggle("hidden", !overflow);
    wrap.style.setProperty("--wrap-w", `${wrap.clientWidth}px`);
    $("topScrollInner").style.width = `${wrap.scrollWidth}px`;
    top.scrollLeft = wrap.scrollLeft;
}

let scrollLock = false;

function mirrorScroll(from, to) {
    from.addEventListener("scroll", () => {
        if (scrollLock) return;
        scrollLock = true;
        to.scrollLeft = from.scrollLeft;
        requestAnimationFrame(() => { scrollLock = false; });
    });
}

mirrorScroll($("topScroll"), $("rowsWrap"));
mirrorScroll($("rowsWrap"), $("topScroll"));

window.addEventListener("resize", syncTopScroll);


// ============================================================
// Загрузка
// ============================================================

let requestSeq = 0;

async function run({ append = false } = {}) {
    hideError();

    if (needsValue()) {
        $("rowsBody").innerHTML =
            `<tr><td colspan="10" class="empty">${escapeHtml(MODES[state.mode].all)}, чтобы сформировать отчёт.</td></tr>`;
        $("breakdownPanel").classList.add("hidden");
        $("rowsCount").textContent = "";
        $("moreBtn").classList.add("hidden");
        return;
    }

    if (!append) state.offset = 0;

    saveToUrl();

    const seq = ++requestSeq;

    try {
        const data = await api(`/api/report?${params()}`);

        // Пришёл ответ на устаревший запрос — пропускаем.
        if (seq !== requestSeq) return;

        renderSummary(data.summary);

        if (!append) renderBreakdown(data.breakdown);

        renderRows(data.rows, data.summary.total, append);

    } catch (error) {
        console.error(error);
        showError(`Отчёт не сформирован: ${error.message}`);
    }
}

async function loadFilters() {
    state.filters = await api(
        `/api/report/filters?campaign=${encodeURIComponent(state.campaign)}`
    );

    $("doctorList").innerHTML = state.filters.doctors
        .map((d) => `<option value="${escapeHtml(d)}">`)
        .join("");
}


// ============================================================
// События
// ============================================================

function setCampaignTab(campaign) {
    state.campaign = campaign;

    document.querySelectorAll("#campaignTabs button").forEach((btn) => {
        const active = btn.dataset.campaign === campaign;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-selected", active);
    });
}

document.querySelectorAll("#campaignTabs button").forEach((btn) => {
    btn.addEventListener("click", async () => {
        if (btn.dataset.campaign === state.campaign) return;

        setCampaignTab(btn.dataset.campaign);

        // Списки клиник/врачей у обзвонов разные — перечитываем,
        // сохранив выбранное значение, если оно есть и в новом списке.
        const value = $("valueSelect").value;

        try {
            await loadFilters();
            setMode(state.mode, { keepValues: true });
            $("valueSelect").value = value;
        } catch (error) {
            showError(`Не удалось загрузить фильтры: ${error.message}`);
        }

        run();
    });
});

document.querySelectorAll("#modeTabs button").forEach((btn) => {
    btn.addEventListener("click", () => {
        setMode(btn.dataset.mode);
        run();
    });
});

$("runBtn").addEventListener("click", () => run());

$("valueSelect").addEventListener("change", () => run());

["dateFrom", "dateTo", "sortSelect", "answeredOnly"].forEach((id) =>
    $(id).addEventListener("change", () => run())
);

let searchTimer = null;

$("qInput").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => run(), 350);
});

$("qInput").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
        clearTimeout(searchTimer);
        run();
    }
});

$("moreBtn").addEventListener("click", () => {
    state.offset += PAGE_SIZE;
    run({ append: true });
});

$("csvBtn").addEventListener("click", () => {
    if (needsValue()) {
        showError(`${MODES[state.mode].all}, чтобы выгрузить отчёт.`);
        return;
    }

    window.location.href = `/api/report.csv?${params({ paged: false })}`;
});


// ============================================================
// Старт
// ============================================================

{
    const c = new URLSearchParams(location.search).get("campaign");
    if (CAMPAIGNS.includes(c)) state.campaign = c;
}

loadFilters()
    .then(() => {
        restoreFromUrl();
        return run();
    })
    .catch((error) => {
        console.error(error);
        showError(`Не удалось подключиться к серверу: ${error.message}`);
    });


// ============================================================
// Вход: кто вошёл, выход, истёкшая сессия
// ============================================================

// Сессия истекла или пользователь отключён — на страницу входа,
// после входа вернёмся сюда же.
function goToLogin() {
    location.href =
        "/registry/login?next=" +
        encodeURIComponent(location.pathname + location.search);
}

fetch("/registry/api/me")
    .then(response => response.ok ? response.json() : null)
    .then(me => {
        const badge = document.getElementById("userBadge");
        if (me && badge) badge.textContent = me.login;
    })
    .catch(() => {});

document.getElementById("logoutBtn")
    ?.addEventListener("click", async () => {
        await fetch("/registry/logout", {method: "POST"}).catch(() => {});
        location.href = "/registry/login";
    });
