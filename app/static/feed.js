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

for (const group of document.querySelectorAll("[data-reactions]")) {
    const buttons = group.querySelectorAll("[data-reaction]");
    const status = group.nextElementSibling;
    const key = group.dataset.reactions;

    let selected = null;
    let voteKey = null;

    function markVote(reaction) {
        selected = reaction;
        for (const button of buttons) {
            button.setAttribute("aria-pressed", String(button.dataset.reaction === reaction));
        }
    }

    function readVote() {
        try {
            const saved = localStorage.getItem(key);
            if (saved === "like" || saved === "dislike") {
                markVote(saved);
            } else if (saved) {
                const vote = JSON.parse(saved);
                voteKey = vote.vote_key;
                markVote(vote.reaction);
            }
        } catch {
            // Без локального хранилища выбор сохраняется до перезагрузки.
        }
    }

    readVote();
    window.addEventListener("storage", event => {
        if (event.key === key) readVote();
    });

    for (const button of buttons) {
        button.addEventListener("animationend", event => {
            if (event.target.classList.contains("reaction-icon")) {
                button.classList.remove("reacting", "removing");
            }
        });
        button.addEventListener("click", async () => {
            const reaction = selected === button.dataset.reaction ? null : button.dataset.reaction;
            const legacy = voteKey ? null : selected;
            voteKey ??= Array.from(crypto.getRandomValues(new Uint8Array(16)),
                byte => byte.toString(16).padStart(2, "0")).join("");
            const vote = { vote_key: voteKey, reaction };
            button.classList.remove("reacting", "removing");
            button.classList.add(reaction ? "reacting" : "removing");
            for (const item of buttons) item.disabled = true;
            status.textContent = "";
            try {
                const response = await fetch(key, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ ...vote, legacy_reaction: legacy }),
                });
                if (!response.ok) throw new Error();
                const counts = await response.json();
                for (const item of buttons) {
                    item.querySelector("[data-count]").textContent = counts[item.dataset.reaction + "s"] || "";
                }
                markVote(reaction);
            } catch {
                if (legacy) voteKey = null;
                status.textContent = "Не удалось сохранить голос. Попробуйте ещё раз.";
                return;
            } finally {
                for (const item of buttons) item.disabled = false;
            }
            try {
                localStorage.setItem(key, JSON.stringify(vote));
            } catch {
                // Голос уже учтён на сервере.
            }
        });
    }
}
