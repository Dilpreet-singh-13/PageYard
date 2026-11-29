const UPLOAD_ERRORS = {
    noFileGiven: "No file was provided.",
    typeNotAllowed: "That file type is not allowed. Use PNG, JPEG, GIF, or WebP.",
    fileTooLarge: "Image is too large. Maximum size is 5 MB.",
    invalidFileSize: "Could not read the file size.",
    invalidRequest: "Upload request was invalid.",
    presignFailed: "Could not prepare the upload. Please try again.",
    uploadMissing: "Upload could not be verified. Please retry.",
    alreadyCompleted: "This attachment was already processed.",
};

function uploadErrorMessage(code) {
    return UPLOAD_ERRORS[code] ?? "Image upload failed. Please try again.";
}

function getCsrfToken() {
    return document.cookie
        .split("; ")
        .find((cookie) => cookie.startsWith("csrftoken="))
        ?.split("=")[1] ?? "";
}

const activeUploads = new Set();
const activeAbortControllers = new Set();
const activeProgressMap = new Map();

window.addEventListener("beforeunload", () => {
    for (const xhr of activeUploads) xhr.abort();
    for (const controller of activeAbortControllers) controller.abort();
});

async function fetchWithTimeout(url, options = {}, timeoutMs = 30000) {
    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => controller.abort(), timeoutMs);

    activeAbortControllers.add(controller);

    try {
        return await fetch(url, {
            ...options,
            signal: controller.signal,
            cache: "no-store",
        });
    } catch (error) {
        if (error.name === "AbortError") throw new Error("timeout");
        throw error;
    } finally {
        window.clearTimeout(timeoutId);
        activeAbortControllers.delete(controller);
    }
}

function uploadFileToR2Async(url, file, onProgress) {
    return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        activeUploads.add(xhr);

        xhr.open("PUT", url);
        xhr.setRequestHeader("Content-Type", file.type);
        xhr.timeout = 60000;

        xhr.upload.onprogress = (event) => {
            if (event.lengthComputable) onProgress(event.loaded, event.total);
        };

        xhr.onload = () => {
            activeUploads.delete(xhr);
            xhr.upload.onprogress = null;
            xhr.onload = null;
            xhr.onerror = null;
            xhr.onabort = null;
            xhr.ontimeout = null;

            if (xhr.status >= 200 && xhr.status < 300) {
                resolve();
            } else {
                reject(new Error("storageFailed"));
            }
        };

        xhr.onerror = () => {
            activeUploads.delete(xhr);
            reject(new Error("networkError"));
        };

        xhr.ontimeout = () => {
            activeUploads.delete(xhr);
            reject(new Error("timeout"));
        };

        xhr.onabort = () => {
            activeUploads.delete(xhr);
            reject(new Error("aborted"));
        };

        xhr.send(file);
    });
}

function setEditorLoadingState(isLoading) {
    const container = document.querySelector(".EasyMDEContainer");
    const toolbar = container?.querySelector(".editor-toolbar");
    const saveButton = document.querySelector('button[type="submit"]');

    if (toolbar) {
        toolbar.style.pointerEvents = isLoading ? "none" : "";
        toolbar.style.opacity = isLoading ? "0.5" : "";
    }
    if (saveButton) saveButton.disabled = isLoading;
}

function updateAllProgress() {
    const container = document.getElementById("upload_progress_container");
    const label = document.getElementById("upload_progress_filename");
    const bar = document.getElementById("upload_progress_bar");

    if (activeProgressMap.size === 0) {
        container?.classList.add("hidden");
        setEditorLoadingState(false);
        return;
    }

    container?.classList.remove("hidden");
    setEditorLoadingState(true);

    let totalBytes = 0;
    let loadedBytes = 0;
    const filenames = [];

    for (const item of activeProgressMap.values()) {
        totalBytes += item.total;
        loadedBytes += item.loaded;
        filenames.push(item.name);
    }

    const overallPercent = totalBytes > 0
        ? Math.round((loadedBytes / totalBytes) * 100)
        : 0;

    if (label) {
        label.textContent = activeProgressMap.size === 1
            ? `Uploading ${filenames[0]}... ${overallPercent}%`
            : `Uploading ${activeProgressMap.size} images... ${overallPercent}%`;
    }
    if (bar) bar.value = overallPercent;
}

async function uploadImageToR2(file, onSuccess, onError) {
    activeProgressMap.set(file, { loaded: 0, total: file.size, name: file.name });
    updateAllProgress();

    try {
        const csrfToken = getCsrfToken();
        const presignUrl = document.getElementById("new_note_body")?.dataset.uploadUrl;
        if (!presignUrl) {
            onError("Upload is not configured for this page.");
            return;
        }

        const presignResponse = await fetchWithTimeout(
            presignUrl,
            {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": csrfToken,
                },
                body: JSON.stringify({
                    filename: file.name,
                    mime_type: file.type,
                    size: file.size,
                }),
            },
            30000,
        );

        if (!presignResponse.ok) {
            let errorCode = "";
            try {
                errorCode = (await presignResponse.json()).error;
            } catch {
                console.error("[upload] Presign response was not valid JSON.");
            }
            console.error("[upload] Presign failed:", presignResponse.status, errorCode);
            onError(uploadErrorMessage(errorCode));
            return;
        }

        const { upload_url, public_url, complete_url } = await presignResponse.json();

        await uploadFileToR2Async(upload_url, file, (loaded, total) => {
            const progress = activeProgressMap.get(file);
            if (!progress) return;
            progress.loaded = loaded;
            progress.total = total;
            updateAllProgress();
        });

        const completeResponse = await fetchWithTimeout(
            complete_url,
            {
                method: "POST",
                headers: { "X-CSRFToken": csrfToken },
            },
            30000,
        );

        let finalUrl = public_url;
        if (completeResponse.ok) {
            finalUrl = (await completeResponse.json()).url;
        } else {
            console.warn("[upload] Completion failed. Backend will reconcile later.");
        }

        onSuccess(finalUrl);
    } catch (error) {
        console.error("[upload]", error);

        const errorMessages = {
            timeout: "Upload timed out.",
            networkError: "Network error while uploading.",
            storageFailed: "Cloud storage rejected the upload.",
            aborted: "Upload cancelled.",
        };
        onError(errorMessages[error.message] ?? "Image upload failed.");
    } finally {
        activeProgressMap.delete(file);
        updateAllProgress();
    }
}

function initNoteEditor(content) {
    const element = content.matches?.("#new_note_body")
        ? content
        : content.querySelector?.("#new_note_body");
    if (!element || element.dataset.easymdeInit) return;
    element.dataset.easymdeInit = "true";

    window.pageyardEditor = new EasyMDE({
        element,
        minHeight: "480px",
        spellChecker: false,
        placeholder: "Start typing...",
        status: ["lines", "words"],
        toolbar: [
            "heading", "|",
            "bold", "italic", "strikethrough", "|",
            "quote", "unordered-list", "ordered-list", "|",
            "code", "|",
            "link", "upload-image", "table",
        ],
        uploadImage: true,
        imageUploadFunction: uploadImageToR2,
        imageAccept: "image/png, image/jpeg, image/gif, image/webp",
        // Keep aligned with MAX_IMAGE_SIZE in notes/views.py.
        imageMaxSize: 5 * 1024 * 1024,
        imagePathAbsolute: true,
        errorCallback: (message) => {
            window.dispatchEvent(new CustomEvent("show-toast", {
                detail: { message, level: "error" },
            }));
        },
    });
    window.dispatchEvent(new CustomEvent("pageyard:editor-ready"));
}

function initializeNoteEditorAndHtmx() {
    initNoteEditor(document.body);
    htmx.onLoad(initNoteEditor);
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initializeNoteEditorAndHtmx, { once: true });
} else {
    initializeNoteEditorAndHtmx();
}
