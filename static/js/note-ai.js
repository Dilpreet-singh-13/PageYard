document.addEventListener("alpine:init", () => {
    Alpine.data("noteAssistant", () => ({
        summarizeUrl: "",
        askUrl: "",
        transformUrl: "",
        noteLength: 0,
        maxNoteChars: 0,
        maxSelectionChars: 0,
        maxSurroundingChars: 0,
        maxChatExchanges: 0,

        mode: "chat",
        isBusy: false,
        workingLabel: "",
        errorMessage: "",
        noticeMessage: "",
        messages: [],
        messageCounter: 0,
        history: [],
        question: "",

        operations: [
            { id: "fix_grammar", label: "Fix grammar" },
            { id: "rephrase", label: "Rephrase" },
            { id: "make_concise", label: "Make concise" },
            { id: "custom", label: "Custom" },
        ],
        operation: "fix_grammar",
        customInstruction: "",
        transformState: null,
        proposedMarkdown: null,

        showSelectionButton: false,
        selectionBtnStyle: "",
        boundCodeMirror: null,
        scrollRaf: null,

        init() {
            const {
                summarizeUrl,
                askUrl,
                transformUrl,
                noteLength,
            } = this.$el.dataset;
            Object.assign(this, {
                summarizeUrl,
                askUrl,
                transformUrl,
                noteLength: Number(noteLength),
            });
            Object.assign(
                this,
                JSON.parse(document.getElementById("note-ai-limits").textContent),
            );
            this.bindEditor();
        },

        getEditor() {
            return window.pageyardEditor || null;
        },

        bindEditor() {
            const codeMirror = this.getEditor()?.codemirror;
            if (!codeMirror || codeMirror === this.boundCodeMirror) return;
            this.boundCodeMirror = codeMirror;
            codeMirror.on("cursorActivity", () => this.updateSelectionButton());
        },

        getCsrfToken() {
            return document.cookie
                .split("; ")
                .find((cookie) => cookie.startsWith("csrftoken="))
                ?.split("=")[1] ?? "";
        },

        clearMessages() {
            this.errorMessage = "";
            this.noticeMessage = "";
        },

        showError(message) {
            this.errorMessage = message;
            this.noticeMessage = "";
        },

        showNotice(message) {
            this.noticeMessage = message;
            this.errorMessage = "";
        },

        getNoteTitle() {
            return document.getElementById("note_title")?.value ?? "";
        },

        getDraftPayload() {
            const editor = this.getEditor();
            if (!editor?.codemirror) return {};
            return {
                title: this.getNoteTitle(),
                markdown: editor.value(),
            };
        },

        checkNoteSize() {
            const editor = this.getEditor();
            const len = editor?.codemirror ? editor.value().length : this.noteLength;
            if (len <= this.maxNoteChars) return true;

            this.showError(
                `This page is over the ${this.maxNoteChars.toLocaleString()}-character AI limit. ` +
                "Open Edit and select a shorter passage to use AI.",
            );
            return false;
        },

        addMessage(role, { text = "", renderedHtml = "" }, label = role === "user" ? "You" : "PageYard") {
            this.messages.push({
                id: ++this.messageCounter,
                role,
                label,
                text,
                renderedHtml,
            });
            this.$nextTick(() => {
                if (this.$refs.chatPanel) {
                    this.$refs.chatPanel.scrollTop = this.$refs.chatPanel.scrollHeight;
                }
            });
        },

        async requestAI(url, payload, statusMessage) {
            if (this.isBusy) return null;

            this.clearMessages();
            this.isBusy = true;
            this.workingLabel = statusMessage;

            const controller = new AbortController();
            const timeout = window.setTimeout(() => controller.abort(), 65_000);

            try {
                const response = await fetch(url, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {
                        "Content-Type": "application/json",
                        "X-CSRFToken": this.getCsrfToken(),
                    },
                    body: JSON.stringify(payload),
                    signal: controller.signal,
                });

                let result = {};
                try {
                    result = await response.json();
                } catch {
                    result = {};
                }

                if (!response.ok) {
                    throw new Error(result.error?.message ?? "The AI request failed. Try again.");
                }
                if (typeof result.result !== "string") {
                    throw new Error("The AI response was incomplete. Refresh the page and try again.");
                }
                return result;
            } catch (error) {
                const message = error.name === "AbortError"
                    ? "The request timed out. Try again."
                    : error instanceof TypeError
                        ? "Could not reach the AI service. Check your connection and try again."
                        : error.message;
                this.showError(message || "The AI request failed. Try again.");
                return null;
            } finally {
                window.clearTimeout(timeout);
                this.isBusy = false;
                this.workingLabel = "";
            }
        },

        async summarizeNote() {
            if (!this.checkNoteSize()) return;
            const result = await this.requestAI(
                this.summarizeUrl,
                this.getDraftPayload(),
                "Summarizing this page…",
            );
            if (!result) return;

            this.addMessage(
                "assistant",
                { text: result.result, renderedHtml: result.rendered_html ?? "" },
                "Summary",
            );
            if (!result.saved) {
                this.showNotice("This summary reflects unsaved edits. Save the page to keep it.");
            }
        },

        async askQuestion() {
            const question = this.question.trim();
            if (!question || !this.checkNoteSize()) return;

            this.addMessage("user", { text: question });
            this.question = "";

            const result = await this.requestAI(
                this.askUrl,
                {
                    question,
                    history: this.history.slice(-this.maxChatExchanges),
                    ...this.getDraftPayload(),
                },
                "Reading this page…",
            );
            if (!result) {
                this.messages.pop();
                this.question = question;
                return;
            }

            this.addMessage("assistant", {
                text: result.result,
                renderedHtml: result.rendered_html ?? "",
            });
            this.history.push({ question, answer: result.result });
            if (this.history.length > this.maxChatExchanges) this.history.shift();
        },

        getSelectionContext(codeMirror) {
            const selectedMarkdown = codeMirror.getSelection();
            const from = { ...codeMirror.getCursor("from") };
            const to = { ...codeMirror.getCursor("to") };

            let nearestHeading = "";
            for (let line = from.line; line >= 0; line -= 1) {
                const heading = codeMirror.getLine(line).match(/^\s{0,3}#{1,6}\s+.+$/);
                if (heading) {
                    nearestHeading = heading[0].trim();
                    break;
                }
            }

            const before = [];
            for (let line = Math.max(0, from.line - 3); line < from.line; line += 1) {
                before.push(codeMirror.getLine(line));
            }
            const after = [];
            for (let line = to.line + 1; line <= Math.min(codeMirror.lineCount() - 1, to.line + 3); line += 1) {
                after.push(codeMirror.getLine(line));
            }

            const surroundingMarkdown = [
                ...before,
                ...(before.length && after.length ? ["..."] : []),
                ...after,
            ].join("\n").slice(0, this.maxSurroundingChars);

            return { selectedMarkdown, from, to, nearestHeading, surroundingMarkdown };
        },

        openDialog(targetMode) {
            this.clearMessages();
            this.mode = targetMode;
            this.showSelectionButton = false;
            if (!this.$refs.dialog.open) this.$refs.dialog.showModal();
            this.$nextTick(() => {
                if (targetMode === "chat") {
                    this.$refs.questionInput?.focus();
                } else {
                    this.$refs.transformSubmit?.focus();
                }
            });
        },

        closeDialog() {
            this.$refs.dialog.close();
        },

        onDialogClose() {
            this.updateSelectionButton();
        },

        openChat() {
            this.transformState = null;
            this.proposedMarkdown = null;
            this.openDialog("chat");
        },

        switchToChat() {
            this.transformState = null;
            this.proposedMarkdown = null;
            this.clearMessages();
            this.mode = "chat";
            this.$nextTick(() => this.$refs.questionInput?.focus());
        },

        openForSelection() {
            const codeMirror = this.getEditor()?.codemirror;
            if (!codeMirror || !codeMirror.somethingSelected()) return;

            const selection = this.getSelectionContext(codeMirror);
            if (!selection.selectedMarkdown.trim()) return;

            if (selection.selectedMarkdown.length > this.maxSelectionChars) {
                this.transformState = null;
                this.proposedMarkdown = null;
                this.openDialog("transform");
                this.showError(
                    `Select no more than ${this.maxSelectionChars.toLocaleString()} characters at a time.`,
                );
                return;
            }

            this.transformState = selection;
            this.proposedMarkdown = null;
            this.operation = "fix_grammar";
            this.customInstruction = "";
            this.openDialog("transform");
        },

        selectOperation(opId) {
            this.operation = opId;
            this.proposedMarkdown = null;
            this.clearMessages();
            if (opId === "custom") {
                this.$nextTick(() => this.$refs.customInstructionInput?.focus());
            }
        },

        async generateTransform() {
            if (!this.transformState || this.isBusy) return;
            const state = this.transformState;
            const operation = this.operation;
            const customInstruction = this.customInstruction.trim();
            if (operation === "custom" && !customInstruction) {
                this.showError("Add an instruction for the custom edit.");
                this.$refs.customInstructionInput?.focus();
                return;
            }

            const result = await this.requestAI(
                this.transformUrl,
                {
                    operation,
                    selected_markdown: state.selectedMarkdown,
                    nearest_heading: state.nearestHeading,
                    surrounding_markdown: state.surroundingMarkdown,
                    custom_instruction: customInstruction,
                    title: this.getNoteTitle(),
                },
                "Preparing a suggestion…",
            );
            if (!result || state !== this.transformState) return;

            this.proposedMarkdown = result.result;
        },

        discardTransform() {
            this.proposedMarkdown = null;
            this.showNotice("Suggestion discarded. Your note is unchanged.");
        },

        applyTransform() {
            const codeMirror = this.getEditor()?.codemirror;
            if (!this.transformState || this.proposedMarkdown === null || !codeMirror) return;

            const currentSelection = codeMirror.getRange(
                this.transformState.from,
                this.transformState.to,
            );
            if (currentSelection !== this.transformState.selectedMarkdown) {
                this.showError("The selection changed. Select the text again before applying.");
                return;
            }

            codeMirror.replaceRange(
                this.proposedMarkdown,
                this.transformState.from,
                this.transformState.to,
                "+ai",
            );
            this.closeDialog();
            window.dispatchEvent(new CustomEvent("show-toast", {
                detail: {
                    message: "Suggestion applied. Save changes to keep it.",
                    level: "success",
                },
            }));
        },

        scheduleSelectionButtonUpdate() {
            if (this.scrollRaf) return;
            this.scrollRaf = window.requestAnimationFrame(() => {
                this.scrollRaf = null;
                this.updateSelectionButton();
            });
        },

        updateSelectionButton() {
            const codeMirror = this.getEditor()?.codemirror;
            if (
                !codeMirror
                || !codeMirror.somethingSelected()
                || this.$refs.dialog?.open
                || !codeMirror.getSelection().trim()
            ) {
                this.showSelectionButton = false;
                return;
            }

            const wrapper = codeMirror.getWrapperElement();
            const wrapperRect = wrapper.getBoundingClientRect();
            const toolbar = wrapper.closest(".EasyMDEContainer")?.querySelector(".editor-toolbar");
            const minTop = toolbar ? toolbar.getBoundingClientRect().bottom : wrapperRect.top;
            const maxBottom = Math.min(window.innerHeight, wrapperRect.bottom);
            const coords = codeMirror.cursorCoords(codeMirror.getCursor("from"), "window");

            if (coords.top < minTop || coords.top > maxBottom) {
                this.showSelectionButton = false;
                return;
            }

            this.showSelectionButton = true;
            this.$nextTick(() => {
                const btn = this.$refs.selectionButton;
                if (!btn) return;
                const buttonRect = btn.getBoundingClientRect();
                const left = Math.max(
                    8,
                    Math.min(window.innerWidth - buttonRect.width - 8, coords.left),
                );
                const top = Math.max(minTop + 4, coords.top - buttonRect.height - 8);
                this.selectionBtnStyle = `left: ${left}px; top: ${top}px;`;
            });
        },
    }));
});
