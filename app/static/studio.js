"use strict";

const $ = (id) => document.getElementById(id);
const state = { data: null, current: null, role: "designer", caseId: null, request: 0, pending: null };
const status = {
  PASS: "通过", FAIL_DEADLOCK: "死锁", FAIL_INTENT: "契约违例", FAIL_LOCK: "锁字段违例",
  PARITY_MATCH: "一致", PARITY_MISMATCH: "存在偏差", READY_FOR_REVIEW: "可审阅", SCOPE_INSUFFICIENT: "超出验证范围",
  OBSERVE: "观察", DISABLED: "禁用", BLOCKING: "阻断", ACCEPT: "确认", REJECT: "驳回", CONFIRM: "确认契约", REVOKE_CONFIRMATION: "撤销确认",
  ADOPT: "记录采纳", WITHDRAW_ADOPTION: "撤销采纳", PENDING: "待人工审阅",
  APPEAL: "待复核申诉", REGISTER_NEGATIVE: "纳入回归候选", DISMISS_APPEAL: "驳回申诉",
  APPROVED: "已通过审阅", ADOPTED: "已采纳", REJECTED: "已驳回", WITHDRAWN: "已撤销采纳"
};

function label(value) { return status[value] || value || "—"; }
function element(name, text, className) {
  const result = document.createElement(name);
  if (text !== undefined) result.textContent = text;
  if (className) result.className = className;
  return result;
}
function badge(text, kind = "neutral") { return element("span", label(text), "pill " + kind); }
function card(title) {
  const node = element("section", undefined, "card");
  node.append(element("h3", title));
  return node;
}
function button(text, action, primary = false) {
  const node = element("button", text, "button" + (primary ? " primary" : ""));
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}
function buttonRow(...buttons) {
  const node = element("div", undefined, "button-row");
  node.append(...buttons);
  return node;
}
function anchor(text, url) {
  const node = element("a", text, "button");
  node.href = url;
  return node;
}
function details(fields) {
  const list = element("dl", undefined, "key-list");
  for (const [key, value] of fields) {
    const content = element("dd");
    if (value instanceof Node) content.append(value);
    else content.textContent = value || "—";
    list.append(element("dt", key), content);
  }
  return list;
}
function table(headers, rows) {
  const wrapper = element("div", undefined, "table-wrap");
  const t = element("table");
  const header = element("tr");
  for (const name of headers) {
    const heading = element("th", name);
    heading.scope = "col";
    header.append(heading);
  }
  const thead = element("thead");
  thead.append(header);
  t.append(thead);
  const tbody = element("tbody");
  for (const row of rows) {
    const tr = element("tr");
    for (const value of row) {
      const cell = element("td");
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value;
      tr.append(cell);
    }
    tbody.append(tr);
  }
  t.append(tbody);
  wrapper.append(t);
  return wrapper;
}
async function api(path, options) {
  const response = await fetch(path, options);
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === "string" ? error.detail : "操作未完成");
  }
  return response.json();
}
function renderCases() {
  const buttons = state.data.cases.map((item) => {
    const b = element("button", undefined, "case-button");
    b.type = "button";
    b.setAttribute("aria-current", String(item.id === state.caseId));
    b.append(element("strong", item.label), element("small", item.project));
    b.addEventListener("click", () => selectCase(item.id));
    return b;
  });
  $("cases").replaceChildren(...buttons);
}
async function selectCase(id, candidate = null) {
  const request = ++state.request;
  state.caseId = id;
  renderCases();
  try {
    const data = await api("/api/studio/cases/" + id + (candidate ? "?candidate_id=" + candidate : ""));
    if (request !== state.request) return;
    state.current = data;
    render();
  } catch (error) {
    if (request === state.request) $("panel").replaceChildren(element("p", error.message, "error"));
  }
}
async function start() {
  try {
    state.data = await api("/api/studio");
    $("mode-pill").textContent = label(state.data.gate.mode) + "模式";
    await selectCase(state.data.cases[0].id);
  } catch (error) { $("panel").replaceChildren(element("p", error.message, "error")); }
}
function ruleTitle(predicate) {
  if (predicate.type === "solvable") return "关卡存在可通关路线";
  if (predicate.type === "all_win_pass_zone" || predicate.type === "only_pass_zone") return "每条通关路线经过 " + predicate.zone;
  if (predicate.type === "exists_pass_zone") return "至少一条通关路线经过 " + predicate.zone;
  if (predicate.type === "locked_fields") return "保留 " + (predicate.paths || []).join("、");
  if (predicate.type === "ordered_pass") return "依次经过 " + (predicate.sequence || []).join(" → ");
  return predicate.type;
}
function ruleRows(bundle) {
  const list = element("ul", undefined, "rule-list");
  for (const item of bundle.predicate_results) {
    const row = element("li");
    row.append(badge(item.passed ? "满足" : "未满足", item.passed ? "good" : "alert"),
               element("span", ruleTitle(item.predicate)));
    list.append(row);
  }
  return list;
}
function gateRuleTitle(id) { return id.split("/").slice(0, 2).join(" / "); }
function eventTable(rows, includeRule = false) {
  if (!rows.length) return element("p", "暂无本地记录。", "small");
  const headers = ["操作者", "操作", "理由", "时间"];
  if (includeRule) headers.unshift("关卡规则");
  return table(headers, rows.map((item) => {
    const cells = [item.actor, label(item.decision), item.reason, new Date(item.created_at).toLocaleString()];
    if (includeRule) {
      const subject = element("span", gateRuleTitle(item.subject));
      subject.title = item.subject;
      cells.unshift(subject);
    }
    return cells;
  }));
}
function showDialog(title, path, payload) {
  state.pending = { path, payload };
  $("dialog-title").textContent = title;
  $("dialog-feedback").textContent = "";
  $("review-form").reset();
  $("review-dialog").showModal();
}
function gallery(data) {
  const imageCard = card("关卡实机");
  const fig = element("figure");
  const image = element("img");
  let after = true;
  function setFrame() {
    image.src = data.images[after ? "after" : "before"];
    image.alt = data.project + (after ? "终点画面" : "起点画面");
  }
  setFrame();
  const caption = element("figcaption", undefined, "figcaption");
  const text = element("span", data.image_scope, "small");
  const switcher = button("切换起点 / 终点", () => { after = !after; setFrame(); });
  caption.append(text, switcher);
  fig.append(image, caption);
  imageCard.append(fig);
  return imageCard;
}
function designer() {
  const data = state.current;
  const previous = data.review.base.repro_bundle;
  const next = data.review.candidate.repro_bundle;
  const chart = element("div", undefined, "panel-grid");
  const contract = card("关卡契约");
  contract.append(ruleRows(previous));
  const blocker = previous.predicate_results.find((item) => !item.passed);
  if (blocker) contract.append(element("p", blocker.diagnostic, "small"));
  chart.append(contract, gallery(data));

  const candidate = card("待审补丁 " + data.candidate_options.find((item) => item.candidate_id === data.candidate_id).label);
  const patch = next.patch_applied;
  candidate.append(details([
    ["修复后", label(next.overall_status)],
    ["变更", patch.operations.map((op) => op.op === "add_entity" ? "添加补给于 " + op.entity.x + ", " + op.entity.y : op.op).join("、")],
    ["证据", label(data.review.candidate.status)],
  ]), ruleRows(next));
  const observe = data.reviews.filter((item) => item.subject === data.candidate_id);
  const path = "/api/studio/cases/" + data.id + "/decisions";
  const accept = button("确认补丁", () => showDialog("确认补丁", path, { candidate_id: data.candidate_id, action: "ACCEPT" }), true);
  const reject = button("驳回补丁", () => showDialog("驳回补丁", path, { candidate_id: data.candidate_id, action: "REJECT" }));
  accept.disabled = reject.disabled = !state.data.local_reviews_enabled;
  candidate.append(buttonRow(accept, reject), eventTable(observe));
  if (data.candidate_options.length < 2) return [chart, candidate];
  const compare = card("可行补丁对比");
  compare.append(table(["补丁", "修改位置", "触及区域", "证据"], data.candidate_options.map((item) => {
    const selected = item.candidate_id === data.candidate_id;
    const view = button(selected ? "已选" : "查看", () => selectCase(data.id, item.candidate_id));
    view.disabled = selected;
    const coordinates = item.operations.map((op) => [op.entity?.x ?? op.x, op.entity?.y ?? op.y].join(", ")).join("、");
    return [item.label, coordinates, item.impact?.touched_zones.join("、") || "无", view];
  })));
  return [chart, compare, candidate];
}

function qa() {
  const data = state.current;
  const build = card("Godot 运行证据");
  const selector = element("select", undefined, "field-inline");
  selector.setAttribute("aria-label", "构建版本");
  for (const [value, text] of [["base", "修复前"], ["candidate", "修复后"]]) {
    const option = element("option", text); option.value = value; selector.append(option);
  }
  selector.value = "candidate";
  const target = element("div");
  const update = () => {
    const result = data.review[selector.value];
    const trace = result.replays || [];
    const first = trace.map((item) => item.mismatch).filter(Boolean).sort((a, b) => a.step - b.step)[0];
    const summary = details([["构建 ID", result.repro_bundle.build_id], ["引擎一致性", label(result.status)],
                             ["第一处状态偏差", first ? element("strong", mismatchTitle(first), "error") : "未发现"]]);
    const download = anchor("下载 ReproBundle v2", "/api/studio/bundles/" + data.id + "/" + selector.value + "?candidate_id=" + data.candidate_id);
    target.replaceChildren(summary, buttonRow(download));
    if (trace.length) {
      target.append(table(["轨迹", "步数", "Godot 结果"], trace.map((item) => [
        item.kind, item.steps, label(item.status)
      ])));
      const trail = element("details");
      trail.append(element("summary", "逐步运行时状态"),
                   element("pre", JSON.stringify(trace[0].runtime_trace, null, 2)));
      target.append(trail);
    }
  };
  selector.addEventListener("change", update);
  update();
  build.append(selector, target);
  const capture = gallery(data);
  const at = element("div", undefined, "panel-grid");
  at.append(build, capture);
  const command = card("重放所选复现包");
  const field = element("input", undefined, "field-inline");
  field.setAttribute("aria-label", "Godot 可执行文件路径");
  field.value = "godot";
  const preview = element("pre");
  const feedback = element("p", undefined, "small");
  feedback.setAttribute("role", "status");
  const bundlePath = element("input", undefined, "field-inline");
  bundlePath.setAttribute("aria-label", "下载的复现包路径");
  const quote = (value) => "'" + value.replaceAll("'", "''") + "'";
  const setCommand = () => {
    preview.textContent = "python cli.py replay --bundle " + quote(bundlePath.value) +
      " --project " + quote(data.replay_project) + " --godot-bin " + quote(field.value);
    preview.textContent += runtimeProfileArgument(data);
  };
  const setBundlePath = () => {
    bundlePath.value = "./" + (selector.value === "base" ? data.id + "-base-repro.json" : data.candidate_filename);
    setCommand();
  };
  field.addEventListener("input", setCommand);
  bundlePath.addEventListener("input", setCommand);
  selector.addEventListener("change", setBundlePath);
  setBundlePath();
  const copy = button("复制 PowerShell 命令", async () => {
    try { await navigator.clipboard.writeText(preview.textContent); feedback.textContent = "已复制。"; }
    catch { feedback.textContent = "剪贴板不可用，请选中命令复制。"; }
  });
  const binaryLabel = element("label", "Godot 可执行文件");
  binaryLabel.append(field);
  const bundleLabel = element("label", "下载的复现包");
  bundleLabel.append(bundlePath);
  command.append(element("p", "在 LevelProof 根目录运行。文件路径可改为下载位置。", "small"),
    binaryLabel, bundleLabel, preview, buttonRow(copy), feedback);
  const sections = [at, command];
  const control = data.diagnostic_controls?.parity;
  if (control) {
    const panel = card("Godot 偏差对照");
    const divergence = control.mismatch;
    panel.append(element("p", "控制构建调整了触发顺序。", "small"),
      details([["控制构建 ID", control.build_id], ["轨迹", control.kind], ["回放协议", control.trace_protocol],
        ["第一处状态偏差", element("strong", mismatchTitle(divergence), "error")],
        ["预期", JSON.stringify(divergence.expected)], ["实跑", JSON.stringify(divergence.actual)]]));
    sections.push(panel);
  }
  return [...sections, appealCard(data, false)];
}

function mismatchTitle(mismatch) {
  return "第 " + mismatch.step + " 步 · " + mismatch.field;
}

function runtimeProfileArgument(data) {
  if (!data.runtime_profile) return "";
  return " --approved-script-sha256 ((Get-Content -Raw './" + data.replay_project +
    "/.levelproof/runtime.sha256').Trim())";
}

function engineer() {
  const data = state.current;
  const outcome = data.review.candidate;
  const raw = outcome.repro_bundle;
  const audit = card("引擎与锁字段");
  audit.append(details([
    ["验证器版本", raw.verifier_engine_version],
    ["回放协议", Array.from(new Set(outcome.replays.map((item) => item.trace_protocol || "状态轨迹"))).join("、")],
    ["Godot 回放器 SHA-256", outcome.identity.runner_sha256],
    ["运行时脚本 SHA-256", outcome.identity.runtime_profile_sha256 || outcome.identity.script_sha256],
    ["基础场景哈希", raw.base_level_sha256],
    ["修复场景哈希", raw.patched_level_sha256],
  ]));
  const locks = raw.predicate_results.filter((row) => row.predicate.type === "locked_fields");
  for (const row of locks) audit.append(element("p", (row.passed ? "通过 · " : "失败 · ") + ruleTitle(row.predicate), "small"));
  const diff = card("候选补丁差异");
  diff.append(element("pre", data.review.unified_diff));
  const preflight = card("Godot 场景预检");
  const profile = runtimeProfileArgument(data);
  preflight.append(element("pre", "python cli.py godot-preflight --project '" + data.replay_project +
    "' --scene '" + data.replay_scene + "'" + profile));
  const control = data.diagnostic_controls?.preflight;
  if (control) {
    preflight.append(element("h4", "未建模节点对照"),
      element("p", "控制场景 · " + label(control.status), "error"),
      table(["资源", "行", "节点", "类型", "原因"], control.unsupported_nodes.map((node) => [
        node.resource, node.line, node.node_path, node.node_type, node.code
      ])));
  }
  return [audit, diff, preflight];
}

function adoptionCard(data) {
  const section = card(data.label + " · 补丁采纳");
  const options = new Map(data.candidate_options.map((item) => [item.candidate_id, item]));
  const current = options.get(data.candidate_id);
  const selection = buttonRow(...Array.from(options.values(), (item) => {
    const candidate = button("补丁 " + item.label, () => selectCase(data.id, item.candidate_id));
    candidate.setAttribute("aria-pressed", String(item === current));
    return candidate;
  }));
  const action = (event, title, available) => {
    const control = button(title, () => showDialog(title, "/api/studio/cases/" + data.id + "/decisions",
      { action: event, candidate_id: current.candidate_id }));
    control.disabled = !state.data.local_reviews_enabled || !available;
    return control;
  };
  section.append(selection,
    element("p", "补丁 " + current.label + " · " + label(current.lifecycle), "small"),
    buttonRow(action("ADOPT", "记录采纳", current.can_adopt &&
      !Array.from(options.values()).some((item) => item.lifecycle === "ADOPTED")),
    action("WITHDRAW_ADOPTION", "撤销采纳", current.lifecycle === "ADOPTED")),
    element("p", "采纳率按已记录采纳、驳回或撤销的候选计算。", "small"),
    table(["修复的规则", "候选数", "已有结论", "有效采纳", "撤销", "采纳率"],
      data.adoption_by_rule.map((row) => [gateRuleTitle(row.rule_id), row.candidates, row.decided, row.adopted,
        row.withdrawn, row.decided ? (100 * row.adopted / row.decided).toFixed(0) + "%" : "—"])));
  return section;
}

function appealCard(data, ownerView) {
  const panel = card("误报申诉");
  if (!data.appeals.length) {
    panel.append(element("p", "暂无带失败回放的规则。", "small"));
    return panel;
  }
  const path = "/api/studio/cases/" + data.id + "/appeals";
  for (const appeal of data.appeals) {
    panel.append(element("h4", ruleTitle(appeal.predicate)));
    const submit = (action, title) => showDialog(title, path, {
      candidate_id: data.candidate_id, rule_id: appeal.rule_id, action,
    });
    const latest = appeal.history[0];
    if (!latest && !ownerView) {
      const open = button("提交误报申诉", () => submit("APPEAL", "提交误报申诉"));
      open.disabled = !state.data.local_reviews_enabled;
      panel.append(buttonRow(open));
    } else if (ownerView && latest?.decision === "APPEAL") {
      panel.append(buttonRow(
        button("确认并下载回归候选", () => submit("REGISTER_NEGATIVE", "确认误报并保存回归候选"), true),
        button("驳回申诉", () => submit("DISMISS_APPEAL", "驳回误报申诉")),
      ));
    }
    panel.append(eventTable(appeal.history));
  }
  return panel;
}

function owner() {
  const matrix = card("规则门禁");
  matrix.append(element("p", "拟定模式写入本地记录。CI 生效状态以观察报告为准。", "small"));
  const latest = new Map();
  for (const event of state.data.gate_events) {
    if (event.category === "mode_request" && !latest.has(event.subject)) latest.set(event.subject, event.decision);
  }
  matrix.append(table(["关卡规则", "生效模式", "拟定模式", "构建数", "误报率", "本地确认", "审核"], state.data.gate.rules.map((row) => {
    const name = gateRuleTitle(row.rule_id);
    const action = button("查看 / 记录", () => showRule(row, name));
    return [name, label(row.reported_mode), label(latest.get(row.rule_id)), row.observed_builds,
      row.false_positive_rate === null ? "待确认" : (row.false_positive_rate * 100).toFixed(0) + "%",
      String(row.local_confirmation_count) + " 人", action];
  })));
  const history = card("本地审批与模式记录");
  history.append(eventTable(state.data.gate_events, true));
  const patchHistory = card("本地补丁记录");
  if (state.current.reviews.length) {
    const labels = new Map(state.current.candidate_options.map((item) => [item.candidate_id, item.label]));
    patchHistory.append(table(["补丁", "操作者", "操作", "理由", "时间"], state.current.reviews.map((event) => [
      labels.get(event.subject) || event.subject.slice(0, 12), event.actor, label(event.decision),
      event.reason, new Date(event.created_at).toLocaleString(),
    ])));
  } else {
    patchHistory.append(element("p", "暂无本地记录。", "small"));
  }
  return [matrix, adoptionCard(state.current), appealCard(state.current, true), patchHistory, history];
}
function showRule(row, title) {
  state.ruleFocus = row.rule_id;
  render();
  const area = $("panel");
  const rule = card(title);
  rule.append(details([["核查结果", row.eligible_for_owner_review ? "可送负责人审议" : "等待准入证据"],
                       ["本地具名确认", String(row.local_confirmation_count) + " 人"],
                       ["归档已核对确认", String(row.contract_confirmation_count) + " 人"],
                       ...(row.requires_trigger_trace ? [["触发序列已核对", String(row.window_builds_with_trigger_parity) +
                         " / " + row.latest_window_builds + " 次构建"]] : []),
                       ["缺项", row.reasons.map(reasonTitle).join("、") || "无"]]));
  const gateAction = (action, name) => {
    const control = button(name, () => showDialog(name, "/api/studio/gate-events", { action, rule_id: row.rule_id }));
    control.disabled = !state.data.local_reviews_enabled || (action === "BLOCKING" && !row.eligible_for_owner_review);
    return control;
  };
  rule.append(buttonRow(gateAction("CONFIRM", "确认契约"), gateAction("REVOKE_CONFIRMATION", "撤销我的确认"),
                        gateAction("OBSERVE", "拟定观察"),
                        gateAction("DISABLED", "拟定禁用"), gateAction("BLOCKING", "拟定阻断")));
  area.insertBefore(rule, area.lastChild);
}
function reasonTitle(reason) {
  const messages = {
    INSUFFICIENT_DISTINCT_BUILDS: "需要 20 个不同提交", INSUFFICIENT_OBSERVATION_SPAN: "观察需跨 14 天",
    MISSING_TWO_CONTRACT_CONFIRMATIONS: "等待双人确认", MISSING_INDEPENDENT_PATCH_REVIEW: "等待独立补丁审核",
    FAILURE_REPLAY_UNVERIFIED: "失败回放待复核", FALSE_POSITIVE_THRESHOLD_UNPROVEN: "误报率待确认",
    MISSING_QA_DISPOSITIONS: "等待 QA 分类", UNRESOLVED_RUNS: "存在未决构建",
    TRIGGER_SEQUENCE_EVIDENCE_MISSING: "等待触发序列一致性证据"
  };
  return messages[reason] || reason;
}
function render() {
  if (!state.current) return;
  const data = state.current;
  $("project").textContent = data.project;
  $("active-title").textContent = data.label;
  $("case-state").textContent = label(data.review.status);
  for (const b of $("roles").querySelectorAll("button")) {
    b.setAttribute("aria-pressed", String(b.dataset.role === state.role));
  }
  $("panel").replaceChildren(...({ designer, qa, engineer, owner }[state.role]()));
}
$("roles").addEventListener("click", (event) => {
  const target = event.target.closest("[data-role]");
  if (target) { state.role = target.dataset.role; render(); }
});
$("cancel-review").addEventListener("click", () => $("review-dialog").close());
$("review-dialog").addEventListener("close", () => {
  $("review-form").reset();
  state.pending = null;
});
$("review-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!state.pending) return;
  $("save-review").disabled = true;
  try {
    const request = state.pending;
    const response = await api(request.path, { method: "POST", headers: {
      "Content-Type": "application/json", "Authorization": "Bearer " + $("token").value
    }, body: JSON.stringify({ ...request.payload, reason: $("reason").value }) });
    if (response.regression_candidate) {
      const payload = JSON.stringify(response.regression_candidate, null, 2);
      const url = URL.createObjectURL(new Blob([payload], { type: "application/json" }));
      const download = document.createElement("a");
      download.href = url;
      download.download = state.caseId + "-false-positive-" + response.event.id + ".json";
      download.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    $("review-form").reset();
    $("review-dialog").close();
    state.pending = null;
    state.data = await api("/api/studio");
    await selectCase(state.caseId, state.current.candidate_id);
    if (state.role === "owner" && state.ruleFocus) {
      const rule = state.data.gate.rules.find((row) => row.rule_id === state.ruleFocus);
      if (rule) showRule(rule, gateRuleTitle(rule.rule_id));
    }
  } catch (error) { $("dialog-feedback").textContent = error.message; }
  finally { $("save-review").disabled = false; }
});
start();

