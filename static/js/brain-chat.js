document.addEventListener("alpine:init", () => {
    const placeholder = "00000000-0000-0000-0000-000000000000";
    Alpine.data("brainChat", () => ({
        id: "", question: "", panel: "", search: "", error: "",
        threads: [], messages: [], choices: { notes: [], tags: [] },
        selected: { notes: [], tags: [] }, starred: false, incomplete: false,
        loading: false, sending: false, drawer: false, urls: {}, timer: null,
        generation: 0, attempt: null, labels: {}, moreThreads: false, moreMessages: false,
        get selectedLabels() {
            return [...this.selected.notes, ...this.selected.tags].map(id => this.labels[id]).join(" · ");
        },

        init() {
            this.urls = { ...this.$el.dataset };
            this.drawer = this.urls.drawer === "yes";
            if (!this.drawer) this.load(this.urls.id);
        },
        destroy() { clearTimeout(this.timer); },
        active(msg) { return ["queued", "running"].includes(msg.status); },
        get busy() { return this.sending || this.messages.some(m => this.active(m)); },
        get summary() {
            const n = this.selected.notes.length, t = this.selected.tags.length;
            const filters = [n && n + (n === 1 ? " page" : " pages"),
                t && t + (t === 1 ? " tag" : " tags"), this.starred && "Starred"];
            return (filters.filter(Boolean).join(" · ") || "All pages") + (this.id ? " · New scope ↗" : " ▾");
        },
        threadUrl() { return this.urls.home + (this.id ? this.id + "/" : ""); },
        async request(url, payload) {
            const response = await fetch(url, payload ? {
                method: "POST", body: JSON.stringify(payload),
                headers: { "Content-Type": "application/json",
                    "X-CSRFToken": this.$root.querySelector("[name=csrfmiddlewaretoken]").value }
            } : {});
            if (response.redirected) throw Error("Sign in again to continue.");
            if (response.status === 404) throw Error("This chat is unavailable.");
            if (!response.headers.get("Content-Type")?.includes("application/json"))
                throw Error("Couldn’t reach chat. Refresh the page and try again.");
            const data = await response.json();
            if (!response.ok) throw Error(data.error || "Couldn’t load chat.");
            return data;
        },
        resetScope() { this.selected = { notes: [], tags: [] }; this.starred = false; },
        async options() {
            const search = this.search;
            try {
                const data = await this.request(this.urls.options + "?q=" + encodeURIComponent(search));
                if (search !== this.search) return;
                this.choices = data;
                for (const item of [...data.notes, ...data.tags]) this.labels[item.id] = item.title || item.name;
                this.incomplete = data.incomplete;
            } catch (err) { this.error = err.message; }
        },
        async pick() {
            if (this.sending) return;
            if (this.id) {
                if (!confirm("Start a new chat to change which pages are used?")) return;
                await this.load("");
                if (this.id) return;
            }
            this.panel = this.panel === "sources" ? "" : "sources";
            if (this.panel) {
                this.options();
                this.$nextTick(() => this.$refs.search.focus());
            }
        },
        start() {
            if (this.sending) return;
            this.question = "";
            this.load("");
        },
        async load(id) {
            if (this.sending) return;
            const generation = ++this.generation;
            clearTimeout(this.timer);
            this.loading = true;
            this.panel = this.error = "";
            try {
                const data = await this.request(this.urls.history + (id ? "?id=" + id : ""));
                if (generation !== this.generation) return;
                this.id = id;
                this.messages = data.messages || [];
                this.threads = data.threads;
                this.moreThreads = data.more_threads;
                this.moreMessages = data.more_messages;
                this.resetScope();
                if (data.scope) {
                    this.selected = { notes: data.scope.note_ids, tags: data.scope.tag_ids };
                    this.starred = data.scope.starred_only;
                }
                if (!this.drawer) history.replaceState(null, "", this.threadUrl());
                this.$nextTick(() => {
                    this.$refs.log.scrollTop = this.$refs.log.scrollHeight;
                    this.$refs.question.focus();
                });
                const pending = this.messages.find(m => this.active(m));
                if (pending) this.poll(pending.id, generation, 1000);
                if (!id) this.options();
            } catch (err) { this.error = err.message; }
            finally { if (generation === this.generation) this.loading = false; }
        },
        async olderThreads() {
            const generation = this.generation;
            try {
                const data = await this.request(this.urls.history + "?offset=" + this.threads.length);
                if (generation !== this.generation) return;
                const seen = new Set(this.threads.map(t => t.id));
                this.threads.push(...data.threads.filter(t => !seen.has(t.id)));
                this.moreThreads = data.more_threads;
            } catch (err) { this.error = err.message; }
        },
        async olderMessages() {
            const first = this.messages[0].id;
            try {
                const data = await this.request(this.urls.history + "?id=" + this.id + "&before=" + first);
                if (first !== this.messages[0]?.id) return;
                const height = this.$refs.log.scrollHeight;
                this.messages.unshift(...data.messages);
                this.moreMessages = data.more_messages;
                this.$nextTick(() => { this.$refs.log.scrollTop += this.$refs.log.scrollHeight - height; });
            } catch (err) { this.error = err.message; }
        },
        poll(message, generation, delay) {
            this.timer = setTimeout(async () => {
                try {
                    const data = await this.request(this.urls.status.replace(placeholder, message));
                    if (generation !== this.generation) return;
                    if (!this.active(data)) return this.load(this.id);
                    this.messages.find(m => m.id === message).status = data.status;
                    this.poll(message, generation, Math.min(delay * 1.4, 4500));
                } catch (err) { if (generation === this.generation) this.error = err.message; }
            }, delay);
        },
        async send() {
            const question = this.question.trim();
            if (this.busy || this.loading || !question) return;
            this.sending = true;
            this.panel = this.error = "";
            const payload = { question, session_id: this.id };
            if (!this.id) payload.scope = { note_ids: this.selected.notes,
                tag_ids: this.selected.tags, starred_only: this.starred };
            // Reuse the same id if the browser lost the response to a successful POST.
            const key = JSON.stringify(payload);
            try {
                if (key !== this.attempt?.key) this.attempt = { key, id: crypto.randomUUID() };
                const data = await this.request(this.urls.ask, { ...payload, request_id: this.attempt.id });
                this.question = "";
                this.attempt = null;
                this.id = data.session_id;
                this.sending = false;
                await this.load(this.id);
            } catch (err) { this.error = err.message; }
            finally { this.sending = false; }
        },
        async remove() {
            if (!this.id || this.sending || !confirm("Permanently delete this chat and all its messages?")) return;
            try {
                await this.request(this.urls.delete.replace(placeholder, this.id), {});
                this.start();
            } catch (err) { this.error = err.message; }
        }
    }));
});
