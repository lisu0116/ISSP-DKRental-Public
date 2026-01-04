function renderMarkdownSafe(text) {
  if (!text) return "";
  const escaped = text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
  return escaped
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>") // **bold**
    .replace(/\*(.+?)\*/g, "<em>$1</em>")             // *italic*
    .replace(/`([^`]+?)`/g, "<code>$1</code>")        // `code`
    .replace(/\n/g, "<br>");                          // line breaks
}

function fmtDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function renderEvidence(container, evidence) {
  container.innerHTML = "";
  if (!evidence) return;

  // emails
  const emails = (evidence.emails_checked || [])
    .map((e) => {
      const sender =
        e?.sender?.emailAddress?.address ||
        e?.sender?.emailAddress?.name ||
        "Unknown";
      const subject = e?.subject || "(no subject)";
      const preview = e?.bodyPreview || "";
      const when = fmtDate(e?.receivedDateTime);
      return `
        <div class="card">
          <div class="meta">${when} • ${sender}</div>
          <div><strong>${subject}</strong></div>
          <div>${preview ? renderMarkdownSafe(preview) : ""}</div>
        </div>
      `;
    })
    .join("");

  // onedrive
  const files = (evidence.onedrive_checked || [])
    .map((f) => {
      const name = f?.name || "(unnamed)";
      const when = fmtDate(f?.lastModifiedDateTime);
      const size =
        f?.fileSize != null ? `${f.fileSize.toLocaleString()} bytes` : "";
      const link = f?.webUrl
        ? `<a href="${f.webUrl}" target="_blank" rel="noopener">Open</a>`
        : "";
      return `
        <div class="card">
          <div class="meta">${when} • ${size}</div>
          <div><strong>${name}</strong></div>
          <div>${link}</div>
        </div>
      `;
    })
    .join("");

  container.innerHTML = emails + files;
}

const form = document.getElementById("chat-form");
const promptEl = document.getElementById("prompt");
const statusEl = document.getElementById("status");
const chatLogEl = document.getElementById("chat-log");
const evidenceEl = document.getElementById("evidence");
const sendBtn = document.getElementById("send");

// before the first question
function ensureChatMode() {
  if (document.body.classList.contains("empty")) {
    document.body.classList.remove("empty");
    document.body.classList.add("chat-mode");
  }
}

// ---- Chat helpers ----
function appendMessage(role, text) {
  if (!text) return;
  const div = document.createElement("div");
  div.classList.add("msg");
  div.classList.add(role === "user" ? "user" : "bot");
  div.innerHTML = renderMarkdownSafe(text);
  chatLogEl.appendChild(div);
  // always scroll to bottom
  chatLogEl.scrollTop = chatLogEl.scrollHeight;
}

async function postChat(userQuestion) {
  const res = await fetch("/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_question: userQuestion }),
  });
  return res;
}

// ---- Enter = send, Shift+Enter = newline ----
function updateSendState() {
  const hasText = promptEl.value.trim().length > 0;

  if (hasText) {
    sendBtn.disabled = false;
    sendBtn.textContent = "➤";  
    sendBtn.classList.add("active");
  } else {
    sendBtn.disabled = true;
    sendBtn.textContent = "D";  
    sendBtn.classList.remove("active");
  }
}
promptEl.addEventListener("input", updateSendState);
updateSendState();

promptEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();      // prevent newline
    form.requestSubmit();    // trigger submit
  }
});

// ---- Form submit handler ----
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const userQuestion = promptEl.value.trim();
  if (!userQuestion) return;

  // if its the first question, change the screen mode
  ensureChatMode();

  // add the user's message
  appendMessage("user", userQuestion);

  sendBtn.disabled = true;
  statusEl.textContent = "Sending…";
  evidenceEl.innerHTML = "";

  try {
    const res = await postChat(userQuestion);
    const data = await res.json().catch(() => ({}));
    statusEl.textContent = res.ok ? "Done" : `HTTP ${res.status}`;

    const botText = data.answer || data.error || "";
    appendMessage("bot", botText);
    renderEvidence(evidenceEl, data.evidence);
  } catch (err) {
    statusEl.textContent = "Error";
    appendMessage("bot", String(err));
  } finally {
    promptEl.value = "";
    promptEl.focus();
    updateSendState();
  }
});
