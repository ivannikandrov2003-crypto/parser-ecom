const share = document.querySelector("[data-share]");
share?.addEventListener("click", async () => {
    const url = document.querySelector('link[rel="canonical"]').href;
    try {
        if (navigator.share) await navigator.share({ title: document.title, url });
        else {
            await navigator.clipboard.writeText(url);
            share.textContent = "Ссылка скопирована";
        }
    } catch (error) {
        if (error.name !== "AbortError") window.prompt("Ссылка на разбор", url);
    }
});
const back = document.querySelector("[data-return]");
if (back && document.referrer) {
    const from = new URL(document.referrer);
    if (from.origin === location.origin && from.pathname === "/") {
        back.href = from.href;
        back.addEventListener("click", event => {
            if (history.length > 1 && !location.hash && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
                event.preventDefault();
                history.back();
            }
        });
    }
}
