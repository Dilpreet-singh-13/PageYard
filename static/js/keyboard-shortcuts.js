document.addEventListener("keydown", (event) => {
    const shortcutsDialog = document.getElementById("keyboard_shortcuts_modal");
    if (!shortcutsDialog) return;

    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        const searchInput = document.getElementById("sidebar-quick-search");
        if (searchInput) {
            window.dispatchEvent(new CustomEvent("open-sidebar-for-search"));
            searchInput.focus();
            searchInput.select();
        } else {
            window.location.href = shortcutsDialog.dataset.searchUrl;
        }
        return;
    }

    const target = event.target;
    if (
        target instanceof HTMLElement &&
        (["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName) || target.isContentEditable)
    ) {
        return;
    }

    if (event.key === "?" && !event.ctrlKey && !event.metaKey) {
        event.preventDefault();
        if (!shortcutsDialog.open) shortcutsDialog.showModal();
    }

    if (
        event.key === "n" &&
        !event.ctrlKey &&
        !event.metaKey &&
        !event.altKey
    ) {
        event.preventDefault();
        if (!event.repeat && !document.querySelector("dialog[open]")) {
            document.getElementById("new-page")?.requestSubmit();
        }
    }
});
