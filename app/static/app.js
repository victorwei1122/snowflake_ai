const form = document.getElementById("chat-form");
const messageInput = document.getElementById("message");
const messages = document.getElementById("messages");
const threadMeta = document.getElementById("thread-meta");
const latencyMeta = document.getElementById("latency-meta");
const sendButton = document.getElementById("send-button");
const resetButton = document.getElementById("reset-thread");
const promptButtons = document.querySelectorAll(".prompt");

let threadId = null;
let pendingBubble = null;

function escapeHtml(value) {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

function renderInline(text) {
  return text
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/\*([^*]+)\*/g, "<em>$1</em>");
}

function parseTable(block) {
  const lines = block.split("\n").filter((line) => line.trim());
  if (lines.length < 2) {
    return null;
  }

  const separator = lines[1].replace(/\|/g, "").trim();
  if (!/^:?-{3,}:?(?:\s+:?-{3,}:?)*$/.test(separator)) {
    return null;
  }

  const cells = (line) =>
    line
      .trim()
      .replace(/^\|/, "")
      .replace(/\|$/, "")
      .split("|")
      .map((part) => renderInline(escapeHtml(part.trim())));

  const headers = cells(lines[0]);
  const rows = lines.slice(2).map(cells);
  const head = `<thead><tr>${headers.map((cell) => `<th>${cell}</th>`).join("")}</tr></thead>`;
  const body = `<tbody>${rows
    .map((row) => `<tr>${row.map((cell) => `<td>${cell}</td>`).join("")}</tr>`)
    .join("")}</tbody>`;
  return `<table>${head}${body}</table>`;
}

function renderMarkdown(text) {
  const blocks = text.split(/\n\n+/);
  const html = [];
  let inList = false;

  for (const block of blocks) {
    if (!block.trim()) {
      continue;
    }

    if (block.startsWith("```") && block.endsWith("```")) {
      if (inList) {
        html.push("</ul>");
        inList = false;
      }
      const code = block.replace(/^```[a-zA-Z0-9_-]*\n?/, "").replace(/\n```$/, "");
      html.push(`<pre><code>${escapeHtml(code)}</code></pre>`);
      continue;
    }

    const table = parseTable(block);
    if (table) {
      if (inList) {
        html.push("</ul>");
        inList = false;
      }
      html.push(table);
      continue;
    }

    const lines = block.split("\n").map((line) => line.trim()).filter(Boolean);
    const allList = lines.every((line) => /^[-*]\s+/.test(line));
    if (allList) {
      if (!inList) {
        html.push("<ul>");
        inList = true;
      }
      for (const line of lines) {
        html.push(`<li>${renderInline(escapeHtml(line.replace(/^[-*]\s+/, "")))}</li>`);
      }
      continue;
    }

    if (inList) {
      html.push("</ul>");
      inList = false;
    }

    if (/^###\s+/.test(block.trim())) {
      html.push(`<h3>${renderInline(escapeHtml(block.trim().replace(/^###\s+/, "")))}</h3>`);
      continue;
    }

    if (/^##\s+/.test(block.trim())) {
      html.push(`<h2>${renderInline(escapeHtml(block.trim().replace(/^##\s+/, "")))}</h2>`);
      continue;
    }

    html.push(`<p>${renderInline(escapeHtml(block).replace(/\n/g, "<br>"))}</p>`);
  }

  if (inList) {
    html.push("</ul>");
  }

  return html.join("");
}

function renderBubble(role, text, meta = "") {
  const bubble = document.createElement("article");
  bubble.className = `bubble ${role}`;
  const label = role === "user" ? "You" : "Agent";
  bubble.innerHTML = `
    <div class="bubble-label">${label}</div>
    <div class="bubble-content">${role === "assistant" ? renderMarkdown(text) : `<p>${escapeHtml(text)}</p>`}</div>
    ${meta ? `<div class="bubble-meta">${escapeHtml(meta)}</div>` : ""}
  `;
  messages.appendChild(bubble);
  messages.scrollTop = messages.scrollHeight;
  return bubble;
}

function updateThreadMeta() {
  if (!threadId) {
    threadMeta.textContent = "Thread not started yet.";
    return;
  }
  threadMeta.textContent = `Local conversation ${threadId}`;
}

function setBusy(busy) {
  sendButton.disabled = busy;
  sendButton.textContent = busy ? "Working..." : "Ask agent";
  latencyMeta.textContent = busy
    ? "Running Snowflake agent, retrieval, and model reasoning..."
    : latencyMeta.textContent;
}

async function sendMessage(message) {
  renderBubble("user", message);
  setBusy(true);
  pendingBubble = renderBubble("assistant", "Working on it...", "Fetching grounded context from Snowflake.");
  pendingBubble.classList.add("pending");

  try {
    const response = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message,
        thread_id: threadId,
      }),
    });

    const data = await response.json();
    if (!response.ok) {
      throw new Error(data.detail || "Request failed");
    }

    threadId = data.thread_id;
    updateThreadMeta();
    latencyMeta.textContent = `Last response in ${(data.elapsed_ms / 1000).toFixed(1)}s using ${data.history_messages_sent} message(s) of context.`;
    pendingBubble.remove();
    pendingBubble = null;
    renderBubble(
      "assistant",
      data.response,
      `Completed in ${(data.elapsed_ms / 1000).toFixed(1)}s. Sent ${data.history_messages_sent} message(s) of context to Snowflake.`
    );
  } catch (error) {
    if (pendingBubble) {
      pendingBubble.remove();
      pendingBubble = null;
    }
    latencyMeta.textContent = "The request failed.";
    renderBubble("assistant", `Error: ${error.message}`);
  } finally {
    setBusy(false);
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const message = messageInput.value.trim();
  if (!message) {
    return;
  }
  messageInput.value = "";
  await sendMessage(message);
});

resetButton.addEventListener("click", () => {
  threadId = null;
  messages.innerHTML = "";
  updateThreadMeta();
  latencyMeta.textContent = "Waiting for your first question.";
});

for (const button of promptButtons) {
  button.addEventListener("click", async () => {
    const prompt = button.textContent.trim();
    messageInput.value = prompt;
    await sendMessage(prompt);
  });
}

updateThreadMeta();
