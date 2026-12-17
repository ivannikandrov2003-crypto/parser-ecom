const refresh = document.querySelector("#refresh");
const statusBanner = document.querySelector("#refresh-status");
const resultKey = "news-feed-refresh-result";

function showStatus(message, state) {
    statusBanner.textContent = message;
    statusBanner.dataset.state = state;
    statusBanner.hidden = false;
}

try {
    const savedResult = sessionStorage.getItem(resultKey);
    if (savedResult) {
        const { message, state } = JSON.parse(savedResult);
        sessionStorage.removeItem(resultKey);
        showStatus(message, state);
    }
} catch {
    // Обновление остаётся доступным при отключённом хранилище браузера.
}

refresh.addEventListener("click", async () => {
    refresh.disabled = true;
    refresh.setAttribute("aria-busy", "true");
    showStatus("Сбор поставлен в очередь…", "loading");

    try {
        const response = await fetch(refresh.dataset.endpoint, { method: "POST" });
        if (!response.ok) {
            const error = await response.json().catch(() => ({}));
            throw new Error(error.detail || "Не удалось запустить сбор.");
        }

        const deadline = Date.now() + 120_000;
        while (Date.now() < deadline) {
            await new Promise(resolve => setTimeout(resolve, 2_000));
            const statusResponse = await fetch(refresh.dataset.endpoint);
            if (!statusResponse.ok) throw new Error("Не удалось получить состояние обработки.");

            const status = await statusResponse.json();
            if (status.state === "failed") throw new Error("Не удалось прочитать ни один источник.");
            if (status.state !== "done") {
                showStatus("Читаем источники и собираем новости…", "loading");
                continue;
            }

            const result = status.result;
            const excerpts = result.collected_excerpts ?? 0;
            const deferred = result.deferred_sources ?? 0;
            const ready = status.pending - status.retrying;
            const message = [
                `Собрано: ${result.collected}, из них по анонсам: ${excerpts}.`,
                `Отложено источников: ${deferred}.`,
                `Ожидают обработки: ${ready}. Ожидают повтора: ${status.retrying}.`,
                `Требуют проверки: ${status.needs_review}.`,
                `Ошибок загрузки статей: ${result.failed_articles}. Ошибок чтения источников: ${result.failed_sources}.`,
            ].join(" ");
            if (ready > 0) {
                showStatus(message, "loading");
                continue;
            }
            rememberResult(message, status.pending || status.needs_review || deferred || result.failed_articles || result.failed_sources ? "warning" : "success");
            return;
        }
        rememberResult("Обработка продолжается в фоне. Готовые новости появятся в ленте.", "warning");
    } catch (error) {
        const message = error instanceof TypeError ? "Не удалось связаться с сервером." : error.message;
        showStatus(message, "error");
        refresh.disabled = false;
        refresh.removeAttribute("aria-busy");
    }
});

function rememberResult(message, state) {
    try {
        sessionStorage.setItem(resultKey, JSON.stringify({ message, state }));
    } catch {
        // Переход к началу ленты доступен без временного хранилища.
    }
    window.location.assign(refresh.dataset.feed);
}

const copyStatus = document.querySelector("#copy-status");
const copyDialog = document.querySelector("#copy-dialog");
const copyText = copyDialog.querySelector("textarea");

for (const button of document.querySelectorAll("[data-copy]")) {
    let resetLabel;
    button.addEventListener("click", async () => {
        const post = button.closest(".news-card").querySelector(".news-card__post");
        const message = Array.from(post.children, paragraph => {
            const link = paragraph.querySelector("a");
            const content = paragraph.innerText.trim();
            return link ? `${content} (${link.href})` : content;
        }).join("\n\n");

        try {
            await navigator.clipboard.write([new ClipboardItem({
                "text/html": new Blob([post.innerHTML], { type: "text/html" }),
                "text/plain": new Blob([message], { type: "text/plain" }),
            })]);
        } catch {
            try {
                await navigator.clipboard.writeText(message);
            } catch {
                copyText.value = message;
                copyDialog.showModal();
                copyText.focus();
                copyText.select();
                return;
            }
        }

        button.textContent = "Скопировано";
        copyStatus.textContent = "Текст публикации скопирован.";
        clearTimeout(resetLabel);
        resetLabel = setTimeout(() => {
            button.textContent = "Скопировать";
            copyStatus.textContent = "";
        }, 2200);
    });
}

const commentTime = new Intl.DateTimeFormat("ru-RU", {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: "Europe/Moscow",
});

for (const form of document.querySelectorAll("[data-post-edit]")) {
    const title = form.elements.namedItem("title");
    const text = form.elements.namedItem("text");
    const save = form.querySelector("button");
    const status = form.querySelector("[data-edit-status]");

    form.addEventListener("submit", async event => {
        event.preventDefault();
        if (save.disabled) return;
        if (!title.value.trim() || !text.value.trim()) {
            status.textContent = "Заполните заголовок и текст.";
            return;
        }
        save.disabled = true;
        status.textContent = "Сохраняем изменения…";
        try {
            const response = await fetch(form.dataset.postEdit, {
                method: "PATCH",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ title: title.value, text: text.value, version: form.dataset.version }),
            });
            if (!response.ok) {
                const error = await response.json().catch(() => ({}));
                throw new Error(typeof error.detail === "string" ? error.detail : "Проверьте заголовок и текст.");
            }
            const card = form.closest(".news-card");
            window.history.replaceState(null, "", `#${card.id}`);
            window.location.reload();
        } catch (error) {
            status.textContent = error instanceof TypeError ? "Не удалось связаться с сервером." : error.message;
            save.disabled = false;
        }
    });
}

for (const toggle of document.querySelectorAll("[data-comments-toggle]")) {
    const panel = document.getElementById(toggle.getAttribute("aria-controls"));
    const form = panel.querySelector("form");
    const body = form.elements.body;
    const send = form.querySelector("button");
    const status = panel.querySelector("[data-comment-status]");
    const list = panel.querySelector("[data-comment-list]");
    const more = panel.querySelector("[data-comments-more]");
    const displayed = new Set();
    let loaded = false;
    let loading = false;
    let nextBefore = null;

    function showComment(comment, newest = false) {
        if (displayed.has(comment.id)) return;
        displayed.add(comment.id);

        const item = document.createElement("li");
        const date = document.createElement("time");
        date.dateTime = comment.created_at;
        date.textContent = `${commentTime.format(new Date(comment.created_at))} МСК`;
        const text = document.createElement("p");
        text.textContent = comment.body;
        item.append(date, text);
        if (newest) list.prepend(item);
        else list.append(item);
    }

    async function loadComments(before = null) {
        if (loading) return;
        loading = true;
        more.disabled = true;
        status.textContent = "Загружаем комментарии…";
        const url = new URL(panel.dataset.comments, window.location.href);
        if (before) url.searchParams.set("before", before);
        try {
            const response = await fetch(url);
            if (!response.ok) throw new Error();
            const page = await response.json();
            for (const comment of page.comments) showComment(comment);
            nextBefore = page.next_before;
            more.hidden = !nextBefore;
            loaded = true;
            status.textContent = displayed.size ? "" : "Комментариев пока нет.";
        } catch {
            status.textContent = "Не удалось загрузить комментарии.";
        } finally {
            loading = false;
            more.disabled = false;
        }
    }

    toggle.addEventListener("click", () => {
        panel.hidden = !panel.hidden;
        toggle.setAttribute("aria-expanded", String(!panel.hidden));
        if (panel.hidden) return;
        body.focus({ preventScroll: true });
        if (!loaded) loadComments();
    });

    more.addEventListener("click", () => loadComments(nextBefore));

    form.addEventListener("submit", async event => {
        event.preventDefault();
        if (send.disabled) return;
        const message = body.value.trim();
        if (!message) {
            status.textContent = "Напишите комментарий.";
            body.focus();
            return;
        }

        send.disabled = true;
        body.readOnly = true;
        status.textContent = "Отправляем комментарий…";
        try {
            const response = await fetch(panel.dataset.comments, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ body: message }),
            });
            if (!response.ok) throw new Error();
            showComment(await response.json(), true);
            form.reset();
            status.textContent = "Комментарий добавлен.";
        } catch {
            status.textContent = "Не удалось отправить комментарий. Попробуйте ещё раз.";
        } finally {
            body.readOnly = false;
            send.disabled = false;
        }
    });
}
