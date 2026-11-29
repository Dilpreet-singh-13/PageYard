function renderNoteContent(root) {
    if (window.renderMathInElement) {
        window.renderMathInElement(root, {
            delimiters: [
                { left: "\\(", right: "\\)", display: false },
                { left: "\\[", right: "\\]", display: true },
            ],
        });
    }

    if (window.mermaid) {
        window.mermaid.initialize({
            startOnLoad: false,
            theme: "neutral",
        });

        window.mermaid.run({
            nodes: root.querySelectorAll(".mermaid"),
        });
    }
}

document.addEventListener("DOMContentLoaded", () => {
    const root = document.querySelector(".note-rendered-content");
    if (root) renderNoteContent(root);
});

htmx.onLoad((content) => {
    const root = content.matches?.(".note-rendered-content")
        ? content
        : content.querySelector?.(".note-rendered-content");

    if (root) renderNoteContent(root);
});
