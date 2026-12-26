const copyStatus = document.querySelector("#copy-status");
const copyDialog = document.querySelector("#copy-dialog");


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
                const copyText = copyDialog.querySelector("textarea");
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

function initReactions(group) {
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

function initSource(card) {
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

function initCards(root) {
    root.querySelectorAll("[data-reactions]").forEach(initReactions);
    root.querySelectorAll("[data-events]").forEach(initSource);
}
initCards(document);

const navigation = document.querySelector(".day-navigation");
if (navigation) {
    const status = navigation.querySelector("[role=status]");
    const observer = "IntersectionObserver" in window ? new IntersectionObserver(entries => {
        for (const entry of entries) {
            if (entry.isIntersecting && entry.target.isConnected) loadNews(entry.target);
        }
    }, { rootMargin: "0px 0px 400px" }) : null;

    function watchNext() {
        const link = navigation.querySelector("[data-auto]");
        if (link) observer?.observe(link);
    }

    async function loadNews(link) {
        if (link.hasAttribute("aria-busy")) return;
        observer?.disconnect();
        link.setAttribute("aria-busy", "true");
        status.textContent = "Загружаем новости…";
        try {
            const response = await fetch(link.href);
            if (!response.ok) throw new Error();
            const page = new DOMParser().parseFromString(await response.text(), "text/html");
            const heading = page.querySelector(".day-heading");
            const grid = page.querySelector(".primary-feed .news-grid");
            const next = page.querySelector(".day-navigation a");
            if (!heading || !grid) {
                if (!page.querySelector("#feed-empty")) throw new Error();
                link.remove();
                status.textContent = "Более ранних публикаций нет.";
                return;
            }

            const current = navigation.previousElementSibling;
            const sameDay = current.previousElementSibling.dataset.day === heading.dataset.day;
            // После удаления новостей следующая страница может начинаться уже с другого дня.
            if (!sameDay && link.hasAttribute("data-auto")) {
                link.removeAttribute("data-auto");
                link.textContent = heading.textContent;
                status.textContent = "";
                return;
            }
            initCards(grid);
            const first = grid.firstElementChild;
            if (sameDay) current.append(...grid.children);
            else navigation.before(heading, grid);
            if (document.activeElement === link) {
                const target = sameDay ? first : heading;
                target.tabIndex = -1;
                target.focus({preventScroll: true});
            }
            if (!sameDay) heading.scrollIntoView({block: "start"});
            if (next) link.replaceWith(next);
            else link.remove();
            status.textContent = "";
            watchNext();
        } catch {
            status.textContent = "Не удалось загрузить новости. Нажмите кнопку ещё раз.";
        } finally {
            link.removeAttribute("aria-busy");
        }
    }

    navigation.addEventListener("click", event => {
        const link = event.target.closest("a");
        if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        loadNews(link);
    });
    watchNext();
}
