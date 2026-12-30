const editor = document.querySelector("[data-longread]");
const message = editor.querySelector("[role=status]");
const buttons = editor.querySelectorAll("[data-action]");
const text = editor.elements.body;
const size = editor.querySelector("[data-size]");
function count() { size.textContent = Array.from(text.value).length.toLocaleString("ru"); }
text.addEventListener("input", count);
count();
if (editor.querySelector("[data-busy]")) setTimeout(() => location.reload(), 10000);
for (const button of buttons) {
    button.addEventListener("click", async () => {
        const action = button.dataset.action;
        if (action === "generate" && text.value && !confirm("Сгенерировать новую версию? Для материалов из сравнения V1 останется доступна.")) return;
        if (action === "unpublish" && !confirm("Скрыть разбор с сайта?")) return;
        buttons.forEach(b => b.disabled = true);
        message.textContent = "Сохраняем…";
        try {
            const data = {action, revision: Number(editor.dataset.revision), news_version: Number(editor.dataset.version)};
            if (action === "publish" || action === "save") Object.assign(data, Object.fromEntries(new FormData(editor)));
            const response = await fetch(location.pathname, {
                method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
            });
            if (response.ok) return location.assign(location.pathname);
            const error = await response.json();
            message.textContent = typeof error.detail === "string" ? error.detail : "Проверьте длину заголовка и текста.";
        } catch {
            message.textContent = "Не удалось связаться с сервером.";
        }
        buttons.forEach(b => b.disabled = false);
    });
}
