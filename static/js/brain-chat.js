document.addEventListener("alpine:init", () => {
    const placeholder = "00000000-0000-0000-0000-000000000000";
    const allPages = () => ({ notes: [], tags: [], starred_only: false });
    const handoffKey = "pageyard-chat-draft";

    Alpine.data("brainChat", () => ({
        id: "", question: "", panel: "", search: "", error: "",
        threads: [], messages: [], choices: { notes: [], tags: [] },
        selected: allPages(), filters: allPages(), expanded: { notes: true, tags: true },
        incomplete: false, searching: false, optionsError: "",
        loading: false, sending: false, drawer: false, urls: {}, timer: null,
        generation: 0, optionsRequest: 0, attempt: null, labels: {}, moreThreads: false, moreMessages: false,
        prompts: [
            { text: "What questions have I left open?", icon: "M9 9a3 3 0 1 1 4 3c-1 .5-1 1-1 2m0 3v.1M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0" },
            { text: "Which ideas keep coming up?", icon: "M9 15l6-6M7 11l-2 2a4 4 0 0 0 6 6l2-2m4-4 2-2a4 4 0 0 0-6-6l-2 2" },
            { text: "List the tasks I still need to do.", icon: "m3 7 2 2 4-4m-6 11 2 2 4-4m3-7h9m-9 9h9" }
        ],
        get title() { return this.threads.find(t => t.id === this.id)?.title || "Ask your notes"; },
        get selectedLabels() {
            return [...this.filters.notes, ...this.filters.tags].map(id => this.labels[id]).filter(Boolean).join(", ");
        },
        get startsNewChat() {
            return !!this.id && (this.filters.starred_only !== this.selected.starred_only ||
                ["notes", "tags"].some(group => this.filters[group].length !== this.selected[group].length ||
                    this.filters[group].some(id => !this.selected[group].includes(id))));
        },
        get summary() {
            const n = this.selected.notes.length, t = this.selected.tags.length;
            const filters = [n && n + (n === 1 ? " page" : " pages"),
                t && t + (t === 1 ? " tag" : " tags"), this.selected.starred_only && "Starred"];
            return filters.filter(Boolean).join(", ") || "All pages";
        },

        init() {
            this.urls = { ...this.$el.dataset };
            this.drawer = this.urls.drawer === "yes";
            if (!this.drawer) {
                this.id = this.urls.id;
                this.restoreDraft();
                this.load(this.id);
                this.options();
            }
        },
        destroy() { clearTimeout(this.timer); },
        active(msg) { return ["queued", "running"].includes(msg.status); },
        get busy() { return this.sending || this.messages.some(m => this.active(m)); },
        threadUrl() { return this.urls.home + (this.id ? this.id + "/" : ""); },
        openChat() {
            if (this.drawer) {
                this.$root.closest("dialog").showModal();
                if (!this.generation) this.load("");
                this.options();
            }
            this.closePanel();
            this.$nextTick(() => this.$refs.question.focus());
        },
        expand(event) {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            if (this.sending || this.loading) return event.preventDefault();
            const { notes, tags, starred_only } = this.selected;
            if (!this.question && (this.id || !(notes.length || tags.length || starred_only))) return;
            // Transfer only this tab's unsent question and filters. Keep them out of URLs.
            try {
                sessionStorage.setItem(handoffKey, JSON.stringify({
                    owner: this.urls.owner, id: this.id, time: Date.now(),
                    question: this.question, selected: this.selected, attempt: this.attempt
                }));
            } catch {
                if (!confirm("This browser can’t transfer your draft. Open the workspace without it?"))
                    event.preventDefault();
            }
        },
        restoreDraft() {
            try {
                const value = sessionStorage.getItem(handoffKey);
                sessionStorage.removeItem(handoffKey);
                const draft = JSON.parse(value);
                if (!draft || draft.owner !== this.urls.owner || draft.id !== this.id || Date.now() - draft.time > 30000) return;
                this.question = draft.question;
                this.attempt = draft.attempt;
                if (!this.id) this.selected = draft.selected;
            } catch { /* Storage may be disabled. */ }
        },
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
        showPanel(name) {
            this.panel = name;
            this.$nextTick(() => (name === "sources" ? this.$refs.search : this.$refs.closePanel).focus());
        },
        closePanel() {
            if (!this.panel) return;
            const trigger = this.$refs[this.panel + "Button"];
            this.panel = "";
            this.$nextTick(() => trigger.focus());
        },
        async options() {
            const request = ++this.optionsRequest;
            const search = this.search;
            this.searching = true;
            this.optionsError = "";
            try {
                const data = await this.request(this.urls.options + "?q=" + encodeURIComponent(search));
                if (request !== this.optionsRequest || search !== this.search) return;
                this.choices = data;
                for (const item of [...data.notes, ...data.tags]) this.labels[item.id] = item.title || item.name;
                this.incomplete = data.incomplete;
                if (search) this.expanded = { notes: true, tags: true };
                this.$refs.results.scrollTop = 0;
            } catch (err) {
                if (request === this.optionsRequest && search === this.search) this.optionsError = err.message;
            } finally {
                if (request === this.optionsRequest) this.searching = false;
            }
        },
        clearFilters() { this.filters = allPages(); },
        pick() {
            this.filters = { ...this.selected, notes: [...this.selected.notes], tags: [...this.selected.tags] };
            this.search = "";
            this.expanded = { notes: true, tags: true };
            this.showPanel("sources");
            this.options();
        },
        applyFilters() {
            if (this.startsNewChat) return this.start(this.filters);
            this.selected = this.filters;
            this.panel = "";
            this.$nextTick(() => this.$refs.question.focus());
        },
        start(filters = null) {
            if (this.sending) return;
            if (!filters) this.question = "";
            this.selected = filters || allPages();
            this.id = "";
            this.messages = [];
            this.moreMessages = false;
            this.attempt = null;
            this.load("");
        },
        async load(id, background = false) {
            if (this.sending) return;
            const generation = ++this.generation;
            clearTimeout(this.timer);
            this.loading = true;
            if (!background) this.panel = "";
            this.error = "";
            try {
                const data = await this.request(this.urls.history + (id ? "?id=" + id : ""));
                if (generation !== this.generation) return;
                if (id !== this.id) this.question = "";
                this.id = id;
                this.messages = data.messages || [];
                this.threads = data.threads;
                this.moreThreads = data.more_threads;
                this.moreMessages = data.more_messages;
                if (data.scope) {
                    this.selected = { notes: data.scope.note_ids, tags: data.scope.tag_ids,
                        starred_only: data.scope.starred_only };
                }
                if (!this.drawer) history.replaceState(null, "", this.threadUrl());
                this.$nextTick(() => {
                    this.$refs.log.scrollTop = this.messages.length ? this.$refs.log.scrollHeight : 0;
                    if (!background && !this.panel) this.$refs.question.focus();
                });
                const pending = this.messages.find(m => this.active(m));
                if (pending) this.poll(pending.id, generation, 1000);
            } catch (err) { if (generation === this.generation) this.error = err.message; }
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
                    if (!this.active(data)) return this.load(this.id, true);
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
                tag_ids: this.selected.tags, starred_only: this.selected.starred_only };
            // Reuse the same id if the browser lost the response to a successful POST.
            const key = JSON.stringify(payload);
            try {
                if (key !== this.attempt?.key) this.attempt = { key, id: crypto.randomUUID() };
                const data = await this.request(this.urls.ask, { ...payload, request_id: this.attempt.id });
                if (this.question.trim() === question) this.question = "";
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
