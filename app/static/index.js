// 目录选择页：查询每个目录最近一次巡检，并启动/复用任务
const latestCells = document.querySelectorAll(".latest");

function statusBadge(status) {
  return `<span class="badge badge-${status}">${status}</span>`;
}

async function loadLatest() {
  for (const cell of latestCells) {
    const rel = cell.dataset.rel;
    try {
      const q = rel ? `?log_dir=${encodeURIComponent(rel)}` : "";
      const resp = await fetch(`/api/tasks/latest${q}`);
      const data = await resp.json();
      if (data.task) {
        const t = data.task;
        cell.innerHTML =
          `<a class="link" href="/tasks/${t.task_no}">${statusBadge(t.status)}</a> ` +
          `<span style="color:#6b7280">${t.task_no}</span>`;
      } else {
        cell.innerHTML = `<span style="color:#9ca3af">从未巡检</span>`;
      }
    } catch (err) {
      cell.textContent = "查询失败";
    }
  }
}
loadLatest();

let selectedRel = null;
const launchCard = document.getElementById("launch-card");
const selectedDirEl = document.getElementById("selected-dir");
const startMsg = document.getElementById("start-msg");

document.querySelectorAll(".select-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    selectedRel = btn.dataset.rel;
    selectedDirEl.textContent = btn.dataset.name || "(根目录)";
    launchCard.hidden = false;
    startMsg.textContent = "";
    launchCard.scrollIntoView({ behavior: "smooth" });
  });
});

document.getElementById("start-btn").addEventListener("click", async () => {
  if (selectedRel === null) return;
  const body = {
    log_dir: selectedRel,
    delay: parseFloat(document.getElementById("delay").value || "0"),
    fail_at: parseInt(document.getElementById("fail-at").value || "0", 10),
    pattern: document.getElementById("pattern").value,
  };
  startMsg.className = "msg";
  startMsg.textContent = "提交中…";
  try {
    const resp = await fetch("/api/tasks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (!resp.ok) {
      startMsg.className = "msg err";
      startMsg.textContent = data.description || "启动失败";
      return;
    }
    startMsg.className = "msg ok";
    startMsg.textContent = data.created
      ? "已创建新巡检任务，正在跳转…"
      : "该目录已有未结束的巡检，复用原任务，正在跳转…";
    setTimeout(() => {
      window.location.href = `/tasks/${data.task.task_no}`;
    }, 600);
  } catch (err) {
    startMsg.className = "msg err";
    startMsg.textContent = `请求失败: ${err}`;
  }
});
