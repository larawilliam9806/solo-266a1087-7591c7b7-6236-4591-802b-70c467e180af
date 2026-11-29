// 任务详情页：轮询状态、逐条浏览命中行、增量拉取完整输出
const taskNo = window.TASK_NO;
const TERMINAL = ["done", "failed", "error"];

const els = {
  status: document.getElementById("m-status"),
  no: document.getElementById("m-no"),
  dir: document.getElementById("m-dir"),
  exit: document.getElementById("m-exit"),
  hits: document.getElementById("m-hits"),
  created: document.getElementById("m-created"),
  started: document.getElementById("m-started"),
  ended: document.getElementById("m-ended"),
  params: document.getElementById("m-params"),
  error: document.getElementById("m-error"),
  tip: document.getElementById("recover-tip"),
  hitPos: document.getElementById("hit-pos"),
  hitTotal: document.getElementById("hit-total"),
  hitLoc: document.getElementById("hit-loc"),
  hitContent: document.getElementById("hit-content"),
  output: document.getElementById("output"),
  outputTip: document.getElementById("output-tip"),
};

function fmtTime(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
}
function badge(status) {
  return `<span class="badge badge-${status}">${status}</span>`;
}

let currentTask = null;
let hitIndex = 1; // 当前查看第几条（1 起）
let outputOffset = 0;
let outputPollTimer = null;
let taskPollTimer = null;

async function refreshTask() {
  const resp = await fetch(`/api/tasks/${encodeURIComponent(taskNo)}`);
  if (resp.status === 404) {
    els.status.textContent = "任务不存在";
    stopPolling();
    return null;
  }
  const data = await resp.json();
  currentTask = data.task;
  renderTask(currentTask);
  return currentTask;
}

function renderTask(t) {
  els.no.textContent = t.task_no;
  els.dir.textContent = t.log_dir;
  els.status.innerHTML = badge(t.status);
  els.exit.textContent = t.exit_code === null || t.exit_code === undefined ? "-" : t.exit_code;
  els.hits.textContent = t.hit_total;
  els.created.textContent = fmtTime(t.created_at);
  els.started.textContent = fmtTime(t.started_at);
  els.ended.textContent = fmtTime(t.ended_at);
  els.params.textContent = JSON.stringify(t.params_obj || {}, null, 0);
  els.error.textContent = t.error || "-";
  els.hitTotal.textContent = t.hit_total;

  if (TERMINAL.includes(t.status)) {
    stopPolling();
    if (t.status === "done") {
      els.tip.hidden = false;
      els.tip.textContent = `巡检已正常结束，退出码 ${t.exit_code}，共命中 ${t.hit_total} 行。`;
      els.outputTip.hidden = true;
    } else {
      els.tip.hidden = false;
      els.tip.textContent = `巡检以状态 ${t.status} 结束，退出码 ${t.exit_code ?? "-"}：${t.error || "见完整输出"}`;
      // 仅输出文件类失败时磁盘上才可能残留截断尾行；普通脚本失败输出完整
      if (t.output_truncated) {
        els.outputTip.hidden = false;
        els.outputTip.textContent =
          `巡检失败，完整输出在故障点截断：仅显示此前已完整写出的日志与命中，` +
          `截断的尾行不展示。失败原因：${t.error || "未知错误"}`;
      } else {
        els.outputTip.hidden = true;
        els.outputTip.textContent = "";
      }
    }
  } else {
    els.tip.hidden = false;
    els.tip.textContent = "巡检进行中，页面每 1.5 秒自动刷新；即使网页重启，任务也会在后台继续。";
    els.outputTip.hidden = true;
  }

  // 命中数变化时校正当前位置
  if (t.hit_total === 0) {
    els.hitPos.textContent = 0;
    els.hitLoc.textContent = "暂无命中行";
    els.hitContent.textContent = "";
  } else if (hitIndex > t.hit_total) {
    hitIndex = t.hit_total;
    loadHit(hitIndex);
  } else if (els.hitContent.textContent === "" && t.hit_total > 0) {
    loadHit(hitIndex);
  }
}

async function loadHit(pos) {
  if (!currentTask || currentTask.hit_total === 0) return;
  pos = Math.min(Math.max(1, pos), currentTask.hit_total);
  hitIndex = pos;
  const resp = await fetch(
    `/api/tasks/${encodeURIComponent(taskNo)}/hits?limit=1&offset=${pos - 1}`
  );
  const data = await resp.json();
  els.hitPos.textContent = pos;
  if (!data.items.length) {
    els.hitLoc.textContent = "命中行尚未写入，稍候自动刷新…";
    els.hitContent.textContent = "";
    return;
  }
  const h = data.items[0];
  els.hitLoc.textContent = `📄 ${h.file_path} : 第 ${h.line_no} 行（序号 ${h.seq}）`;
  els.hitContent.textContent = h.content;
}

async function refreshOutput() {
  try {
    const resp = await fetch(
      `/api/tasks/${encodeURIComponent(taskNo)}/output?tail=${outputOffset}`
    );
    if (!resp.ok) return;
    const text = await resp.text();
    if (text) {
      const atBottom =
        els.output.scrollTop + els.output.clientHeight >= els.output.scrollHeight - 8;
      els.output.textContent += text;
      outputOffset += new TextEncoder().encode(text).length;
      if (atBottom && document.getElementById("auto-scroll").checked) {
        els.output.scrollTop = els.output.scrollHeight;
      }
    }
    const size = parseInt(resp.headers.get("X-Output-Size") || "0", 10);
    if (size) outputOffset = Math.max(outputOffset, size);
  } catch (err) {
    // 网络抖动（含网页重启）时下个周期继续，offset 不丢
  }
}

document.getElementById("prev-hit").addEventListener("click", () => loadHit(hitIndex - 1));
document.getElementById("next-hit").addEventListener("click", () => loadHit(hitIndex + 1));
document.getElementById("jump-btn").addEventListener("click", () => {
  const v = parseInt(document.getElementById("jump-to").value, 10);
  if (!Number.isNaN(v)) loadHit(v);
});
document.addEventListener("keydown", (e) => {
  if (e.target.tagName === "INPUT") return;
  if (e.key === "ArrowLeft") loadHit(hitIndex - 1);
  if (e.key === "ArrowRight") loadHit(hitIndex + 1);
});
document.getElementById("refresh-output").addEventListener("click", refreshOutput);

function stopPolling() {
  if (taskPollTimer) clearInterval(taskPollTimer);
  if (outputPollTimer) clearInterval(outputPollTimer);
  taskPollTimer = outputPollTimer = null;
}

async function start() {
  const t = await refreshTask();
  await refreshOutput();
  if (t && !TERMINAL.includes(t.status)) {
    taskPollTimer = setInterval(refreshTask, 1500);
    outputPollTimer = setInterval(refreshOutput, 1500);
  } else {
    // 终态任务也再拉一次，确保网页停机期间产生的输出全部补齐
    refreshOutput();
  }
}
start();
