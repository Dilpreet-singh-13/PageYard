document.addEventListener("alpine:init", () => {
    const root = document.documentElement;

    Alpine.store("theme", {
        light: root.dataset.themeLight,
        dark: root.dataset.themeDark,
        current: root.dataset.theme,
        toggle() {
            this.current = this.current === this.dark ? this.light : this.dark;
            root.dataset.theme = this.current;
            try {
                localStorage.setItem("pageyard-theme", this.isDark ? "dark" : "light");
            } catch { /* Keep the selection for this page when storage is blocked. */ }
        },
        get isDark() {
            return this.current === this.dark;
        },
    });

    Alpine.store("tag_ui", {
        editTagId: null,
        start_edit(id) {
            this.editTagId = id;
        },
        stop_edit() {
            this.editTagId = null;
        },
    });

    Alpine.store("group_ui", {
        editGroupId: null,
        start_edit(id) {
            this.editGroupId = id;
        },
        stop_edit() {
            this.editGroupId = null;
        },
    });

    Alpine.data("toastManager", () => ({
        toasts: [],
        counter: 0,
        init() {
            const messagesElement = document.getElementById("django-messages-json");
            if (!messagesElement) return;

            JSON.parse(messagesElement.textContent).forEach((message) => this.add(message));
        },
        add(detail) {
            const id = ++this.counter;
            this.toasts.push({ message: detail.message, level: detail.level, id });
            window.setTimeout(() => {
                this.toasts = this.toasts.filter((toast) => toast.id !== id);
            }, 3500);
        },
        remove(id) {
            this.toasts = this.toasts.filter((toast) => toast.id !== id);
        },
    }));
});
