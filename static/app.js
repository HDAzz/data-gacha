const $ = id => document.getElementById(id);
const verdicts = {pass: "合格", flag: "待议", reject: "剔除"};
const standardTags = ["格式异常", "事实错误", "提示泄露", "截断/未收尾", "重复/死循环", "跑题/低质", "多模态异常"];
const state = {tab: "review", cards: [], index: 0, page: 1, overview: null, busy: false};
const number = n => n.toLocaleString("zh-CN");
const percent = ratio => (ratio * 100).toFixed(1).replace(/\.0$/, "") + "%";
const pretty = value => JSON.stringify(value, null, 2);
const uidPath = card => encodeURIComponent(card.record_uid);

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
}
function button(text, action, cls) {
  const node = el("button", cls, text);
  node.type = "button";
  node.onclick = () => run(action);
  return node;
}
function toast(text, error = false) {
  $("toast").className = error ? "error" : "";
  $("toast").textContent = text;
  $("toast").hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => $("toast").hidden = true, 4200);
}
async function run(action) {
  try { await action(); }
  catch (err) { toast(err.message, true); }
}
async function api(path, method = "GET", body) {
  const opts = {method};
  if (body instanceof FormData) opts.body = body;
  else if (body) {
    opts.headers = {"Content-Type": "application/json"};
    opts.body = JSON.stringify(body);
  }
  const res = await fetch("/api/" + path, opts);
  const data = await res.json().catch(() => null);
  if (!res.ok || !data) throw new Error(data?.error || "请求失败，HTTP " + res.status);
  return data;
}

// A small Markdown renderer. No sample text is inserted as HTML.
function inline(node, text) {
  const pattern = /\x60([^\x60\n]+)\x60|\*\*([^*\n]+)\*\*|\*([^*\n]+)\*|~~([^~\n]+)~~|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g;
  let start = 0;
  for (const m of text.matchAll(pattern)) {
    node.append(text.slice(start, m.index));
    const part = el(m[1] ? "code" : m[2] ? "strong" : m[3] ? "em" : m[4] ? "del" : "a",
                    "", m[1] || m[2] || m[3] || m[4] || m[5]);
    if (m[6]) {
      part.href = m[6];
      part.target = "_blank";
      part.rel = "noopener noreferrer";
    }
    node.append(part);
    start = m.index + m[0].length;
  }
  node.append(text.slice(start));
}
function markdown(text) {
  const box = el("div", "markdown");
  let code = null, list = null;
  for (const line of text.split(/\r?\n/)) {
    if (/^\s*\x60{3}/.test(line)) {
      if (code) { box.append(el("pre", "", code.join("\n"))); code = null; }
      else code = [];
      list = null;
      continue;
    }
    if (code) { code.push(line); continue; }
    const m = line.match(/^(#{1,6}|>|[-+*]|\d+\.)\s+(.*)$/);
    if (m && !/^[#>]/.test(m[1])) {
      const type = /^\d/.test(m[1]) ? "ol" : "ul";
      if (list?.localName !== type) { list = el(type); box.append(list); }
      inline(list.appendChild(el("li")), m[2]);
    } else {
      list = null;
      const row = el(m ? (m[1] === ">" ? "blockquote" : "h" + m[1].length) : "div");
      inline(row, m ? m[2] : line || "\u00a0");
      box.append(row);
    }
  }
  if (code) box.append(el("pre", "", code.join("\n")));
  return box;
}
function fold(label, content) {
  const details = el("details");
  details.append(el("summary", "", label));
  if (typeof content === "function") {
    details.ontoggle = () => {
      if (!details.open) return;
      details.append(content());
      details.ontoggle = null;
    };
  } else details.append(content);
  return details;
}
function thumbnail(url) {
  if (typeof url !== "string" || !/^data:image\/(png|jpe?g|gif|webp|bmp|avif);base64,/i.test(url)) {
    return el("code", "", typeof url === "string" ? url : pretty(url));
  }
  const img = el("img", "thumb");
  img.alt = "内嵌图片";
  img.src = url;
  img.loading = "lazy";
  img.tabIndex = 0;
  img.onclick = () => {
    $("lightbox").querySelector("img").src = img.src;
    $("lightbox").showModal();
  };
  img.onkeydown = e => { if (e.key === "Enter") img.click(); };
  return img;
}
$("lightbox").onclick = () => $("lightbox").close();
$("lightbox").onclose = () => $("lightbox").querySelector("img").removeAttribute("src");

function content(value) {
  const out = el("div");
  for (const part of Array.isArray(value) ? value : [value]) {
    const picture = part?.image_url ?? part?.image;
    const text = part?.text ?? part;
    if (picture != null) out.append(thumbnail(picture.url ?? picture));
    else if (typeof text === "string" && text.startsWith("data:image/")) out.append(thumbnail(text));
    else if (typeof text === "string") {
      const chunks = text.split(/<think>/i);
      if (chunks[0].trim()) out.append(markdown(chunks[0]));
      for (const chunk of chunks.slice(1)) {
        const [reason, rest] = chunk.split(/<\/think>/i);
        out.append(fold("思维链 · Thinking", markdown(reason.trim())));
        if (rest?.trim()) out.append(markdown(rest.trim()));
      }
    } else if (part != null) out.append(el("pre", "", pretty(part)));
  }
  return out;
}
function tools(calls) {
  const formatted = (Array.isArray(calls) ? calls : [calls]).map(call => {
    const fn = call?.function;
    if (typeof fn?.arguments !== "string") return call;
    try { return {...call, function: {...fn, arguments: JSON.parse(fn.arguments)}}; }
    catch { return call; }
  });
  return fold("工具调用 · Tool Calls (" + formatted.length + ")", () => el("pre", "", pretty(formatted)));
}
function message(msg) {
  if (!msg || typeof msg !== "object") return content(msg);
  const role = String(msg.role || "message");
  const section = el("section", "message");
  if (["assistant", "user", "system", "tool"].includes(role)) section.classList.add(role);
  const label = [role.charAt(0).toUpperCase() + role.slice(1), msg.name, msg.tool_call_id].filter(Boolean).join(" · ");
  if (role === "tool" && typeof msg.content === "string" && msg.content.length > 800 &&
      !msg.content.startsWith("data:image/")) {
    section.append(fold(label + " · 展开长输出 (" + number(msg.content.length) + " 字)",
                        () => el("pre", "", msg.content)));
    return section;
  }
  const body = el("div");
  const reasoning = msg.reasoning_content || msg.reasoning;
  if (reasoning) body.append(fold("思维链 · Reasoning", () => content(reasoning)));
  if (msg.content != null) body.append(content(msg.content));
  if (msg.tool_calls) body.append(tools(msg.tool_calls));
  if (!body.childNodes.length) body.append(el("pre", "", pretty(msg)));
  if (role === "system" || (role === "tool" && body.textContent.length > 800)) {
    section.append(fold(label + (role === "tool" ? " · 展开长输出" : ""), body));
  } else section.append(el("span", "role", label), body);
  return section;
}
function renderData(data) {
  const box = el("div");
  if (Array.isArray(data?.messages) && data.messages.length) {
    if (data.image_url || data.image) box.append(content(data));
    if (data.reasoning || data.reasoning_content) box.append(fold("思维链 · Reasoning", content(data.reasoning || data.reasoning_content)));
    for (const msg of data.messages) box.append(message(msg));
    if (data.tool_calls) box.append(tools(data.tool_calls));
  } else if (data && typeof data === "object" && !Array.isArray(data)) {
    for (const [key, value] of Object.entries(data)) {
      const field = el("div", "field");
      field.append(el("b", "", key));
      if (["reasoning", "reasoning_content"].includes(key)) field.append(fold("思维链 · Reasoning", content(value)));
      else if (key === "tool_calls") field.append(tools(value));
      else if (["image", "image_url"].includes(key)) field.append(thumbnail(value?.url ?? value));
      else if (typeof value === "string" || (Array.isArray(value) && value.some(v => v?.image_url || v?.image))) field.append(content(value));
      else field.append(el("pre", "", pretty(value)));
      box.append(field);
    }
    if (!box.childNodes.length) box.append("{}");
  } else box.append(el("pre", "", pretty(data)));
  return box;
}

// Each editor serializes writes. Navigation flushes the 400 ms debounce.
const editors = new Map();
async function flush() {
  await Promise.all([...editors.values()].map(editor => editor.flush()));
}
document.querySelectorAll(".exports a").forEach(link => {
  link.onclick = e => {
    e.preventDefault();
    run(async () => {
      await flush();
      window.location.assign(link.href);
    });
  };
});
function editorFor(card) {
  const node = el("div", "editor");
  const actions = el("div", "verdicts"), tags = el("div", "tags");
  const status = el("small", "", card.annotation ? "已保存 ✓" : "未标注");
  const note = el("textarea");
  note.rows = 2;
  note.placeholder = "补充备注…  选择结论后自动保存";
  note.value = card.annotation?.note || "";
  let verdict = card.annotation?.verdict;
  const selected = new Set(card.annotation?.tags || []);
  const options = new Set([...standardTags, ...selected]);
  let timer, dirty = false, pending = Promise.resolve(), version = 0;

  async function save() {
    clearTimeout(timer);
    if (!dirty) return pending;
    dirty = false;
    const revision = ++version;
    const payload = verdict ? {verdict, tags: [...selected], note: note.value, annotator: $("who").value} : null;
    status.textContent = "保存中…";
    pending = pending.catch(() => {}).then(async () => {
      try {
        const result = await api("annotations/" + uidPath(card), payload ? "PUT" : "DELETE", payload);
        card.annotation = result.annotation;
        for (const sibling of state.cards) {
          if (sibling.record_uid === card.record_uid) sibling.annotation = result.annotation;
        }
        if (revision === version && !dirty) status.textContent = payload ? "已保存 ✓" : "已撤销";
        updateRail();
        run(async () => {
          await refresh();
          if (state.tab === "labels" && node.isConnected) {
            const entry = node.closest(".entry");
            if (entry && result.annotation && revision === version) {
              updateRow(entry.firstChild, {...card, ...result.annotation});
              await loadLabels(true);
            }
            if (!result.annotation && revision === version) await search(state.page);
          }
        });
      } catch (err) {
        if (revision === version) {
          dirty = true;
          status.textContent = "保存失败，请重试";
        }
        throw err;
      }
    });
    return pending;
  }
  function change(immediate = false, remove = false) {
    clearTimeout(timer);
    if (!verdict && !remove) { status.textContent = "请先选择结论"; return; }
    dirty = true;
    if (immediate) return save();
    status.textContent = "待保存…";
    timer = setTimeout(() => run(save), 400);
  }
  function mark(key) {
    verdict = verdict === key ? null : key;
    for (const btn of actions.querySelectorAll("button")) btn.classList.toggle("selected", btn.dataset.key === verdict);
    return change(true, !verdict);
  }
  Object.entries(verdicts).forEach(([key, label], i) => {
    const btn = button(["✓ ", "△ ", "× "][i] + label, () => mark(key), key);
    btn.dataset.key = key;
    if (state.tab === "review") btn.append(el("kbd", "", i + 1));
    btn.title = "再次点击当前结论可撤销标注";
    btn.classList.toggle("selected", key === verdict);
    actions.append(btn);
  });
  if (state.tab === "labels") actions.append(button("撤销标注", () => verdict && mark(verdict), "link undo"));
  actions.append(status);
  const custom = el("form", "custom"), input = el("input");
  input.placeholder = "自定义标签";
  custom.append(input, el("button", "", "+"));
  function renderTags() {
    tags.replaceChildren();
    for (const tag of options) {
      const btn = button(tag, () => {
        if (selected.has(tag)) selected.delete(tag);
        else selected.add(tag);
        btn.classList.toggle("selected", selected.has(tag));
        return change(true);
      }, "tag" + (selected.has(tag) ? " selected" : ""));
      tags.append(btn);
    }
    tags.append(custom);
  }
  custom.onsubmit = e => {
    e.preventDefault();
    const tag = input.value.trim();
    if (!tag) return;
    options.add(tag);
    selected.add(tag);
    input.value = "";
    renderTags();
    run(() => change(true));
  };
  renderTags();
  note.oninput = () => change();
  note.onblur = () => run(save);
  node.append(actions, tags, note);
  editors.set(node, {flush: save, mark});
  return node;
}
function renderCard(card) {
  const article = el("article", "panel card");
  const meta = el("div", "meta"), head = el("div", "row"), badges = el("div", "badges");
  const body = el("div", "body");
  const rendered = renderData(card.data);
  let raw = false;
  const toggle = button("原始 JSON", () => {
    raw = !raw;
    toggle.textContent = raw ? "Markdown" : "原始 JSON";
    body.replaceChildren(raw ? el("pre", "", pretty(card.data)) : rendered);
    body.scrollTop = 0;
  });
  head.append(el("b", "", card.display_id), toggle);
  const pictures = rendered.querySelectorAll("img").length;
  for (const value of [card.source_name + " · L" + card.line_no, card.stratum,
    "≈ " + number(card.est_tokens) + " tokens", card.msg_count + " 条消息",
    pictures ? pictures + " 张图片" : card.has_images ? "含图片" : "",
    card.has_tools ? "工具调用" : "", card.has_reasoning ? "思维链" : "", "已抽 " + card.draw_count + " 次"]) {
    if (value) badges.append(el("span", "badge" + (value === card.stratum ? " layer" : ""), value));
  }
  meta.append(head, badges);
  body.append(rendered);
  article.append(meta, body, editorFor(card));
  return article;
}

function choices(id, placeholder, values) {
  const node = $(id), before = node.value;
  node.replaceChildren(new Option(placeholder, ""));
  for (const [value, label] of values) node.add(new Option(label, value));
  node.value = before;
  if (node.selectedIndex < 0) node.selectedIndex = 0;
}
function options() {
  const form = new FormData($("controls"));
  const data = Object.fromEntries(form);
  data.source_ids = data.source ? [Number(data.source)] : [];
  data.exclude_annotated = form.has("exclude");
  data.count = Number(data.count);
  for (const key of ["has_tools", "has_reasoning"]) data[key] = data[key] === "" ? null : data[key] === "1";
  return data;
}
let previewVersion = 0, refreshVersion = 0;
function showProgress(progress) {
  $("matched").textContent = number(progress.total);
  $("left").textContent = number(progress.remaining);
  $("cycle").textContent = "第 " + progress.current_cycle + " 轮覆盖";
  $("bar").value = progress.coverage_rate;
  $("rate").textContent = percent(progress.coverage_rate);
}
async function preview() {
  const version = ++previewVersion;
  const result = await api("deck/preview", "POST", options());
  if (version === previewVersion) showProgress(result);
}
async function refresh() {
  const version = ++refreshVersion;
  const o = await api("overview");
  if (version !== refreshVersion) return;
  state.overview = o;
  $("globalText").textContent = "已抽 " + o.drawn + "/" + o.total + " · 已标 " + o.annotated + "/" + o.total;
  $("globalBar").value = o.coverage_rate;
  $("total").textContent = number(o.total);
  const files = o.sources.map(s => [s.id, s.name]);
  const layers = o.strata.map(s => [s.stratum, s.stratum]);
  choices("sourceFilter", "全部启用文件", o.sources.filter(s => s.enabled).map(s => [s.id, s.name]));
  choices("layerFilter", "全部分层", layers);
  choices("labelLayer", "全部分层", layers);
  choices("tagFilter", "全部标签", Object.keys(o.tags).map(t => [t, t]));
  choices("labelSource", "全部文件", files);
  if (!$("directory").value) $("directory").value = o.active_data_dir;
  $("emptyTitle").textContent = o.total ? "牌库已就绪" : "从第一份 JSONL 开始";
  $("emptyText").textContent = o.total ? "设置筛选条件，按 R 抽取一批样本。" : "扫描本地目录或上传文件，建立索引后即可抽卡质检。";
  $("start").textContent = o.total ? "抽取第一批" : "添加数据源";
  $("start").onclick = () => run(() => o.total ? draw() : switchTab("sources"));
  renderSummary(o);
  if (state.tab === "sources") renderSources(o);
  if (state.tab === "review") await preview();
}
function updateRail() {
  const total = state.cards.length;
  $("rail").hidden = !total;
  $("empty").hidden = Boolean(total);
  $("prev").disabled = state.index <= 0;
  $("next").disabled = state.index >= total - 1;
  $("position").textContent = (state.index + 1) + " / " + total;
  $("dots").replaceChildren();
  state.cards.forEach((card, i) => {
    const dot = button("", () => move(i), (i === state.index ? "current" : "") + (card.annotation ? " marked" : ""));
    dot.title = card.display_id;
    $("dots").append(dot);
  });
}
function showCard() {
  editors.delete($("stage").querySelector(".editor"));
  const current = state.cards[state.index];
  $("stage").replaceChildren(...(current ? [renderCard(current)] : []));
  updateRail();
}
async function move(index) {
  if (index < 0 || index >= state.cards.length || index === state.index || state.busy) return;
  await flush();
  state.index = index;
  showCard();
}
function resetBatch() {
  state.cards = [];
  state.index = 0;
  $("notice").hidden = true;
  showCard();
}
async function draw() {
  if (state.busy || state.tab !== "review") return;
  state.busy = true;
  $("draw").disabled = true;
  try {
    await flush();
    const result = await api("draw", "POST", options());
    state.cards = result.cards;
    state.index = 0;
    $("notice").textContent = result.message;
    $("notice").hidden = !result.message;
    showProgress(result.progress);
    showCard();
    await refresh();
  } finally {
    state.busy = false;
    $("draw").disabled = false;
  }
}
for (const n of [1, 3, 5, 10, 20]) {
  const label = el("label"), radio = el("input");
  radio.type = "radio";
  radio.name = "count";
  radio.value = n;
  radio.defaultChecked = n === 3;
  label.append(radio, el("span", "", n));
  $("counts").append(label);
}
$("controls").onsubmit = e => { e.preventDefault(); run(draw); };
let previewTimer;
$("controls").oninput = $("controls").onreset = () => {
  $("notice").hidden = true;
  clearTimeout(previewTimer);
  previewTimer = setTimeout(() => run(preview), 220);
};
$("next").onclick = () => run(() => move(state.index + 1));
$("prev").onclick = () => run(() => move(state.index - 1));
$("reshuffle").onclick = () => run(async () => {
  if (state.busy) return;
  state.busy = true;
  try {
    await flush();
    const result = await api("deck/reshuffle", "POST");
    resetBatch();
    toast("已开启第 " + result.current_cycle + " 轮，标注已保留");
    await refresh();
  } finally { state.busy = false; }
});

function renderSummary(o) {
  $("summary").replaceChildren();
  for (const [key, name] of Object.entries({annotated: "已标注", ...verdicts})) {
    const group = el("div", "", name + (key === "pass" ? " · " + percent(o.pass_rate) : ""));
    group.append(el("strong", key === "annotated" ? "" : key, number(o[key])));
    $("summary").append(group);
  }
  const tags = el("div", "", "高频问题标签");
  const row = el("div", "badges");
  for (const [tag, n] of Object.entries(o.tags).slice(0, 5)) {
    row.append(button(tag + " · " + n, () => {
      $("tagFilter").value = tag;
      return search();
    }, "tag"));
  }
  if (!row.childNodes.length) row.append("暂无标签");
  tags.append(row);
  $("summary").append(tags);
}
function updateRow(btn, record) {
  const id = el("div"), info = el("div"), source = el("div");
  id.append(el("b", "id ellipsis", record.display_id), el("span", "badge verdict " + record.verdict, verdicts[record.verdict]));
  if (record.tags.length) id.append(el("small", "ellipsis", record.tags.join(" · ")));
  info.append(el("span", "ellipsis", record.preview), el("small", "ellipsis", "备注　" + (record.note || "—")));
  source.append(el("span", "ellipsis", record.source_name + " · L" + record.line_no),
                el("small", "ellipsis", record.annotator + " · " + new Date(record.updated_at).toLocaleString()));
  btn.replaceChildren(id, info, source);
}
function labelEntry(record) {
  const entry = el("div", "entry");
  const btn = button("", async () => {
    if (entry.lastChild !== btn) {
      await flush();
      if (!entry.isConnected) return;
      editors.delete(entry.querySelector(".editor"));
      entry.lastChild.remove();
      if (!$("items").querySelector(".editor")) await loadLabels();
      return;
    }
    btn.disabled = true;
    try {
      const card = await api("records/" + uidPath(record));
      if (entry.isConnected && state.tab === "labels") entry.append(renderCard(card));
    } finally { btn.disabled = false; }
  });
  btn.title = "展开或收起完整详情，重复点击当前结论可撤销标注";
  updateRow(btn, record);
  entry.append(btn);
  return entry;
}
let listVersion = 0;
async function loadLabels(statsOnly = false) {
  const version = statsOnly ? listVersion : ++listVersion;
  const params = new URLSearchParams(new FormData($("search")));
  document.querySelectorAll("[data-fmt]").forEach(a => {
    a.href = "/api/export/annotations?format=" + a.dataset.fmt + "&" + params;
  });
  params.set("page", state.page);
  const data = await api("annotations?" + params);
  if (version !== listVersion || state.tab !== "labels") return;
  $("stats").textContent = "共 " + data.total + " 条 · 合格 " + data.stats.pass + " · 待议 " + data.stats.flag + " · 剔除 " + data.stats.reject;
  if (statsOnly) return;
  const pages = Math.max(1, Math.ceil(data.total / data.page_size));
  if (state.page > pages) {
    state.page = pages;
    return loadLabels();
  }
  $("items").querySelectorAll(".editor").forEach(node => editors.delete(node));
  $("items").replaceChildren(...data.items.map(labelEntry));
  if (!data.total) $("items").append(el("p", "block muted", "暂无匹配的标注"));
  $("page").textContent = state.page + " / " + pages;
  $("back").disabled = state.page === 1;
  $("forward").disabled = state.page === pages;
}
async function search(page = 1) {
  await flush();
  state.page = page;
  await loadLabels();
}
$("search").onsubmit = e => { e.preventDefault(); run(() => search()); };
$("search").onchange = e => { if (e.target.tagName === "SELECT") run(() => search()); };
$("back").onclick = () => run(() => search(state.page - 1));
$("forward").onclick = () => run(() => search(state.page + 1));
$("dataset").onchange = () => { $("download").href = "/api/export/dataset?filter=" + $("dataset").value; };
$("dataset").onchange();

function size(bytes) {
  const i = Math.min(3, Math.floor(Math.log2(bytes || 1) / 10));
  return Number((bytes / 1024 ** i).toFixed(1)) + " " + ["B", "KB", "MB", "GB"][i];
}
function progressBar(value) {
  const bar = el("progress");
  bar.max = 1;
  bar.value = value;
  return bar;
}
function renderSources(o) {
  $("sourceCount").textContent = o.source_count + " 个文件 · " + number(o.total) + " 条样本";
  $("fileRows").replaceChildren();
  for (const file of o.sources) {
    const tr = el("tr"), upload = file.origin === "upload";
    const path = "sources/" + file.id;
    tr.title = file.path;
    for (const value of [file.name, upload ? "上传" : "目录", number(file.line_count), size(file.file_size),
      percent(file.coverage_rate), number(file.annotated), file.annotated ? percent(file.pass_rate) : "—"]) {
      tr.append(el("td", "", value));
    }
    tr.children[4].append(progressBar(file.coverage_rate));
    const toggle = el("input", "switch");
    toggle.type = "checkbox";
    toggle.checked = Boolean(file.enabled);
    toggle.setAttribute("aria-label", "启用 " + file.name);
    toggle.onchange = () => run(async () => {
      toggle.disabled = true;
      try { await api(path, "PATCH", {enabled: toggle.checked}); }
      finally { await refresh(); }
    });
    tr.appendChild(el("td")).append(toggle);
    tr.appendChild(el("td")).append(button("移除", async () => {
      if (!confirm("移除 " + file.name + " 的索引和全部标注？" + (upload ? "将同时删除上传副本。" : "磁盘原文件会保留。"))) return;
      await api(path, "DELETE");
      if (state.cards.some(c => c.source_id === file.id)) resetBatch();
      await refresh();
    }));
    $("fileRows").append(tr);
  }
  $("layers").replaceChildren();
  for (const layer of o.strata) {
    const row = el("div", "row");
    row.append(el("span", "", layer.stratum), progressBar(layer.coverage_rate),
               el("small", "", layer.drawn + " / " + layer.total + " · " + percent(layer.coverage_rate)));
    $("layers").append(row);
  }
}
async function ingest(route, data) {
  if (state.busy) return;
  state.busy = true;
  $("importStatus").textContent = "正在建立字节索引，请稍候…";
  try {
    const result = await api("sources/" + route, "POST", data);
    const files = result.sources;
    const invalid = files.reduce((sum, f) => sum + (f.invalid || 0), 0);
    $("importStatus").textContent = "发现 " + files.length + " 个文件，跳过 " + files.filter(f => f.skipped).length +
      " 个未变文件，忽略 " + invalid + " 条无效记录。";
    if (files.some(f => !f.skipped && state.cards.some(c => c.source_id === f.id))) resetBatch();
    await refresh();
  } catch (err) {
    $("importStatus").textContent = err.message;
  } finally { state.busy = false; }
}
$("scan").onsubmit = e => {
  e.preventDefault();
  run(() => ingest("scan-dir", {dir_path: $("directory").value, recursive: $("recursive").checked}));
};
function upload(files) {
  const data = new FormData();
  for (const file of files) data.append("files", file);
  if (files.length) run(() => ingest("upload", data));
  $("files").value = "";
}
$("files").onchange = e => upload(e.target.files);
$("drop").ondragover = e => { e.preventDefault(); $("drop").classList.add("over"); };
$("drop").ondragleave = () => $("drop").classList.remove("over");
$("drop").ondrop = e => {
  e.preventDefault();
  $("drop").classList.remove("over");
  upload(e.dataTransfer.files);
};

async function switchTab(tab) {
  if (tab === state.tab) return;
  await flush();
  state.tab = tab;
  editors.clear();
  $("items").replaceChildren();
  $("stage").replaceChildren();
  document.querySelectorAll("main>section").forEach(s => { s.hidden = s.id !== tab; });
  document.querySelectorAll("[data-tab]").forEach(btn => btn.classList.toggle("active", btn.dataset.tab === tab));
  window.scrollTo(0, 0);
  if (tab === "review") showCard();
  await refresh();
  if (tab === "labels") await loadLabels();
}
document.querySelectorAll("[data-tab]").forEach(btn => { btn.onclick = () => run(() => switchTab(btn.dataset.tab)); });

function savePreference(key, value) {
  try { localStorage.setItem(key, value); }
  catch { /* Keep the current selection when storage is unavailable. */ }
}
const picker = $("themePicker");
const themes = {mint: "深海薄荷", iris: "暮色鸢尾", sky: "晴空蓝", amber: "暖纸琥珀"};
const root = document.documentElement;
if (!Object.hasOwn(themes, root.dataset.theme)) root.dataset.theme = "mint";
function closePicker() {
  picker.open = false;
  picker.querySelector("summary").focus();
}
for (const [theme, name] of Object.entries(themes)) {
  const option = button(name, () => {
    root.dataset.theme = theme;
    $("themes").querySelector('[aria-pressed="true"]').setAttribute("aria-pressed", "false");
    option.setAttribute("aria-pressed", "true");
    savePreference("deckTheme", theme);
    closePicker();
  });
  const swatch = el("span", "swatch");
  swatch.dataset.theme = theme;
  option.prepend(swatch);
  option.setAttribute("aria-pressed", root.dataset.theme === theme);
  $("themes").append(option);
}
for (const event of ["click", "focusin"]) {
  document.addEventListener(event, e => {
    if (picker.open && !picker.contains(e.target)) picker.open = false;
  });
}
document.addEventListener("keydown", e => {
  if (picker.open) {
    if (e.key === "Escape") closePicker();
    return;
  }
  if (state.tab !== "review" || state.busy || e.ctrlKey || e.metaKey || e.altKey || e.repeat || e.isComposing ||
      $("lightbox").open || e.target.closest("input,select,textarea,[contenteditable]")) return;
  const key = e.key.toLowerCase();
  if (key === "r") run(draw);
  if (key === "j" || key === "k") run(() => move(state.index + (key === "j" ? 1 : -1)));
  if (["1", "2", "3"].includes(key)) {
    const editor = editors.get($("stage").querySelector(".editor"));
    if (editor) run(() => editor.mark(Object.keys(verdicts)[Number(key)-1]));
  }
});
try { $("who").value = localStorage.getItem("annotator") || "default"; }
catch { /* Use the default annotator. */ }
$("who").oninput = () => {
  $("avatar").textContent = ($("who").value.trim()[0] || "D").toUpperCase();
  savePreference("annotator", $("who").value);
};
$("who").oninput();
run(refresh);
