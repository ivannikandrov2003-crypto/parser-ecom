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

        recordEvent(button.closest(".news-card"), "copy");
        button.querySelector("span").textContent = "Скопировано";
        copyStatus.textContent = "Текст публикации скопирован.";
        clearTimeout(resetLabel);
        resetLabel = setTimeout(() => {
            button.querySelector("span").textContent = "Скопировать";
            copyStatus.textContent = "";
        }, 2200);
    });
}

for (const form of document.querySelectorAll("[data-post-edit]")) {
    const title = form.elements.namedItem("title");
    const text = form.elements.namedItem("text");
    const save = form.querySelector("button");
    const status = form.querySelector("[data-edit-status]");

    form.addEventListener("reset", () => {
        status.textContent = "";
        form.closest("details").open = false;
    });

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

function recordEvent(card, event) {
    if (!card.dataset.events) return;
    fetch(card.dataset.events + "?event=" + event, { method: "POST", keepalive: true }).catch(() => {});
}

for (const card of document.querySelectorAll("[data-events]")) {
    const source = card.querySelector(".news-card__link");
    source.addEventListener("click", () => recordEvent(card, "source"));
    source.addEventListener("auxclick", event => {
        if (event.button === 1) recordEvent(card, "source");
    });
}

const themeButton = document.querySelector("[data-theme]");
if (themeButton) {
    function setTheme(dark) {
        document.body.classList.toggle("dark", dark);
        themeButton.setAttribute("aria-pressed", String(dark));
    }
    themeButton.hidden = false;
    try {
        setTheme(localStorage.getItem("feed-theme") === "dark");
    } catch { /* Хранилище недоступно. */ }
    themeButton.addEventListener("click", () => {
        const dark = !document.body.classList.contains("dark");
        setTheme(dark);
        try {
            localStorage.setItem("feed-theme", dark ? "dark" : "light");
        } catch { /* Смена темы действует до перезагрузки. */ }
    });
}

const searchButton = document.querySelector("[data-search]");
if (searchButton) {
    const form = document.querySelector("#feed-search");
    searchButton.hidden = false;
    function toggleSearch(open) {
        form.hidden = !open;
        searchButton.setAttribute("aria-expanded", String(open));
        if (open) form.elements.q.focus();
        else searchButton.focus();
    }
    searchButton.addEventListener("click", () => toggleSearch(form.hidden));
    form.addEventListener("keydown", event => {
        if (event.key === "Escape") {
            event.preventDefault();
            toggleSearch(false);
        }
    });
}

const topics = document.querySelector(".topics");
if (topics) {
    const buttons = topics.querySelectorAll("[data-topic]");
    const panel = document.querySelector("#topic-feed");
    const title = document.querySelector("#topic-title");
    const links = document.querySelectorAll(".refresh-feed, .pagination a");

    const primary = document.querySelector(".primary-feed");
    const motion = matchMedia("(min-width: 52rem) and (prefers-reduced-motion: no-preference)");

    function selectTopic(topic) {
        for (const button of buttons) {
            button.setAttribute("aria-pressed", String(button.dataset.topic === topic));
        }
        panel.hidden = !topic;
        title.textContent = topic;
        for (const link of links) {
            const url = new URL(link.href);
            if (topic) url.searchParams.set("topic", topic);
            else url.searchParams.delete("topic");
            link.href = url.href;
        }
    }

    function changeTopic(topic) {
        const url = new URL(location.href);
        if (topic) url.searchParams.set("topic", topic);
        else url.searchParams.delete("topic");
        history.replaceState(null, "", url);
        const previousLeft = primary.getBoundingClientRect().left;
        const opening = panel.hidden && topic;
        selectTopic(topic);
        if (motion.matches) {
            const offset = previousLeft - primary.getBoundingClientRect().left;
            if (offset) {
                primary.animate([{ transform: `translateX(${offset}px)` }, { transform: "none" }],
                    { duration: 240, easing: "ease-out" });
            }
            if (topic) {
                panel.animate([{ opacity: 0 }, { opacity: 1 }],
                    { duration: 160, delay: opening ? 120 : 0, fill: "backwards" });
            }
        }
    }

    topics.hidden = false;
    const initial = new URL(location.href).searchParams.get("topic");
    for (const button of buttons) {
        const topic = button.dataset.topic;
        if (initial === topic) {
            selectTopic(topic);
            button.parentElement.scrollLeft = button.offsetLeft - button.parentElement.offsetLeft;
        }
        button.addEventListener("click", () => {
            changeTopic(button.getAttribute("aria-pressed") === "true" ? "" : topic);
        });
    }
    panel.querySelector("[data-close-topic]").addEventListener("click", () => {
        changeTopic("");
        buttons[0].focus();
    });
}
