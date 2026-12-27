// The dashboard. It asks the API for data and draws it.
//
// All text is added with h(), which never treats it as HTML. So a file named
// "<script>..." is shown as those characters and cannot run.

const $ = (id) => document.getElementById(id);

function h(tag, props = {}, ...children) {
  const element = Object.assign(document.createElement(tag), props);
  element.append(...children.filter((child) => child !== null));
  return element;
}

// Draws one of the icons listed at the top of index.html.
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

const state = { scan: null, groups: [], tab: "exact", similar: null };

const ACTIONS = {
  quarantine: {
    label: "Move to quarantine",
    note: "You can undo this. It frees no space until you empty the quarantine.",
    done: "moved to quarantine",
  },
  hardlink: {
    label: "Replace with hard links",
    note:
      "Frees space now and keeps every file name. The linked names share one file, " +
      "so editing one in place changes them all. Works only on the same drive.",
    done: "replaced with hard links",
  },
  symlink: {
    label: "Replace with symbolic links",
    note:
      "Frees space now. The links stop working if the kept file is moved or deleted. " +
      "Windows may need Developer Mode turned on.",
    done: "replaced with symbolic links",
  },
  delete: {
    label: "Delete permanently",
    note: "This cannot be undone. The files do not go to the Recycle Bin.",
    done: "permanently deleted",
  },
};

// --- Talking to the API -----------------------------------------------------

async function api(url, body, options = {}) {
  if (body !== undefined) {
    options.method = "POST";
    if (body instanceof FormData) {
      options.body = body;
    } else {
      options.body = JSON.stringify(body);
      options.headers = { "Content-Type": "application/json" };
    }
  }
  // Proves to the server that the request came from this page.
  options.headers = { ...options.headers, "X-DedupeLens": "1" };
  let response;
  try {
    response = await fetch(url, options);
  } catch {
    setReady("offline", "Not connected");
    throw new Error(
      state.online
        ? "Can't reach DedupeLens. Check your internet connection."
        : "Can't reach DedupeLens. Is it still running in the terminal?",
    );
  }
  const data = await response.json();
  if (response.status === 401 && state.person) {
    // The sign-in has expired, so show the first page again.
    location.assign("/");
  }
  if (!response.ok) {
    throw new Error(typeof data.detail === "string" ? data.detail : "That request was not valid.");
  }
  return data;
}

async function finishJob(job) {
  while (job.status === "running") {
    await new Promise((resolve) => setTimeout(resolve, 300));
    job = await api(`/api/jobs/${job.id}`);
  }
  if (job.status === "failed") throw new Error(job.error);
  return job.result;
}

function setStatus(text, kind = "") {
  $("status").hidden = !text;
  $("status").textContent = text;
  $("status").className = kind;
}

function setReady(kind, text) {
  $("ready").className = `ready ${kind}`;
  $("ready").textContent = text;
}

// Shows progress, blocks double clicks, and reports any error.
let busy = false;
async function run(message, work) {
  if (busy) return;
  busy = true;
  setStatus(message, "busy");
  setReady("working", "Working");
  document.body.setAttribute("aria-busy", "true");
  try {
    setStatus((await work()) ?? "");
    setReady("", "Ready");
  } catch (error) {
    setStatus(error.message, "error");
    if (!$("ready").classList.contains("offline")) setReady("", "Ready");
  } finally {
    busy = false;
    document.body.removeAttribute("aria-busy");
  }
}

// --- Formatting -------------------------------------------------------------

function formatSize(bytes) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit += 1;
  }
  return `${unit ? bytes.toFixed(1) : bytes} ${units[unit]}`;
}

const count = (number, noun) => `${number.toLocaleString()} ${noun}${number === 1 ? "" : "s"}`;
// The server sends UTC. This shows it in the computer's own time zone.
// The last two folders are usually enough to recognise a path.
function shortPath(path) {
  const parts = path.split(/[\\/]/).filter(Boolean);
  const mark = path.includes("\\") ? "\\" : "/";
  return parts.length > 3 ? `...${mark}${parts.slice(-2).join(mark)}` : path;
}

const formatDate = (value) =>
  new Date(value).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });

// --- History and results ----------------------------------------------------

async function loadHistory() {
  const { scans, freed_bytes } = await api("/api/scans");
  state.history = scans;
  $("freed").textContent = freed_bytes ? `${formatSize(freed_bytes)} freed so far` : "";
  $("history").replaceChildren(
    ...scans.map((scan) =>
      h("li", {}, historyButton(scan)),
    ),
  );
  $("forget").hidden = !state.online || !scans.length;
  if (!scans.length) $("history").append(h("li", { className: "muted", textContent: "No scans yet" }));
  return scans;
}

function historyButton(scan) {
  const duplicates = scan.duplicate_count;
  const badge = h("span", {
    className: `badge ${duplicates === 0 ? "none" : duplicates < 10 ? "some" : "many"}`,
    textContent: duplicates.toLocaleString(),
    title: `${count(duplicates, "duplicate")} found`,
  });
  const button = h(
    "button",
    { onclick: () => run("Opening scan", () => openScan(scan.id)) },
    h("span", {},
      h("span", { className: "path mono", textContent: shortPath(scan.folder), title: scan.folder }),
      h("span", { className: "muted small", textContent: formatDate(scan.started_at) }),
    ),
    badge,
  );
  button.setAttribute("aria-current", String(scan.id === state.scan?.id));
  return button;
}

async function openScan(id) {
  const [scan, duplicates] = await Promise.all([
    api(`/api/scans/${id}`),
    api(`/api/scans/${id}/duplicates`),
  ]);
  const isNewScan = state.scan?.id !== id;
  state.scan = scan;
  state.totalGroups = duplicates.total;
  // By default every group is selected, and its first file is kept.
  state.groups = duplicates.groups.map((group) => ({
    ...group,
    selected: true,
    keep: group.files[0].id,
  }));
  if (isNewScan) {
    const saved = await api(`/api/scans/${id}/similar`);
    state.meaningReady = saved.meaning_ready;
    state.scansReady = saved.scans_ready;
    state.useScans = false;
    state.passwords = []; // Kept in this page only, until another scan is opened.
    state.useMeaning = saved.related_total > 0;
    state.similar = saved.total || saved.photos_total || saved.related_total ? saved : null;
  }
  await loadHistory();
  drawScan();
  setCount("exact", scan.duplicate_count);
  setCount("undo", (await api("/api/actions")).items.length);
  await showTab(state.tab);
}

function drawScan() {
  const { scan } = state;
  $("empty").hidden = true;
  $("results").hidden = $("tabs").hidden = false;
  $("scan-title").textContent = scan.folder;
  $("scan-details").textContent = `Scanned ${formatDate(scan.started_at)}`;
  $("rescan").hidden = scan.is_upload;
  if (!scan.is_upload) $("folder").value = scan.folder;

  const tile = (label, value, note, tone = "") =>
    h("div", { className: tone },
      h("dt", { textContent: label }),
      h("dd", { className: "mono", textContent: value }),
      h("dd", { className: "muted small", textContent: note }),
    );
  const free = formatSize(scan.reclaimable_bytes);
  $("tiles").replaceChildren(
    tile("Files scanned", scan.files_scanned.toLocaleString(), `${formatSize(scan.total_bytes)} in total`, "good"),
    tile("Duplicate files", scan.duplicate_count.toLocaleString(), scan.duplicate_count ? `In ${count(state.totalGroups, "group")}` : "No exact duplicates found"),
    tile("Space reclaimable", free, `${free} can be freed`, "bad"),
    tile("Deduplication ratio", `${scan.ratio.toFixed(2)}×`, "Total size ÷ unique size"),
  );
  drawSpace(scan);

  $("errors").hidden = !scan.errors.length;
  $("errors").querySelector("summary").textContent =
    `${count(scan.errors.length, "item")} could not be read`;
  $("errors").querySelector("ul").replaceChildren(
    ...scan.errors.map((error) => h("li", { textContent: `${error.path}: ${error.message}` })),
  );
}

function drawSpace(scan) {
  const parts = [
    ["unique", "Unique content", scan.unique_bytes],
    ["duplicate", "Reclaimable", scan.reclaimable_bytes],
  ];
  const bar = h("div", { className: "bar" });
  const legend = h("p", { className: "legend" });
  for (const [name, label, bytes] of parts) {
    const share = scan.total_bytes ? bytes / scan.total_bytes : 0;
    const text = `${label}: ${formatSize(bytes)} · ${Math.round(share * 100)}%`;
    if (bytes) {
      const segment = h("span", { className: name, title: text });
      segment.style.flexGrow = share;
      bar.append(segment);
    }
    legend.append(h("span", {}, h("i", { className: name }), text));
  }
  $("space").replaceChildren(h("h3", { textContent: "Storage breakdown" }), bar, legend);
}

// --- Tabs -------------------------------------------------------------------

const TABS = { exact: drawExact, similar: drawSimilar, undo: drawUndo };

// "null" hides the number, for a comparison that has not been run yet.
function setCount(tab, number) {
  $(`count-${tab}`).hidden = number === null;
  $(`count-${tab}`).textContent = number?.toLocaleString() ?? "";
}

async function showTab(name) {
  state.tab = name;
  for (const tab of Object.keys(TABS)) {
    $(`tab-${tab}`).setAttribute("aria-selected", String(tab === name));
    $(`tab-${tab}`).tabIndex = tab === name ? 0 : -1;
    $(`panel-${tab}`).hidden = tab !== name;
  }
  await TABS[name]($(`panel-${name}`));
}

// --- Exact duplicates -------------------------------------------------------

function drawExact(panel) {
  if (!state.groups.length) {
    panel.replaceChildren(drawAllClear());
    return;
  }
  if (state.scan.is_upload) {
    const note = state.online
      ? "DedupeLens can't change files on your device. To free space, delete the extra copies there yourself."
      : "These are temporary copies, so there is nothing to clean up. To free space, scan the real folder.";
    panel.replaceChildren(
      h("p", { className: "toolbar muted", textContent: note }),
      ...state.groups.map((group) => drawGroup(group, null)),
    );
    return;
  }

  const all = h("input", { type: "checkbox" });
  const action = h(
    "select",
    {},
    ...Object.entries(ACTIONS).map(([value, { label }]) => h("option", { value, textContent: label })),
  );
  action.setAttribute("aria-label", "What to do with the duplicates");
  const button = h("button", { className: "primary", onclick: () => previewCleanup(action.value) });

  const refresh = () => {
    const selected = state.groups.filter((group) => group.selected);
    const files = selected.reduce((total, group) => total + group.files.length - 1, 0);
    all.checked = selected.length === state.groups.length;
    all.indeterminate = selected.length > 0 && !all.checked;
    button.disabled = !files;
    button.textContent = files ? `Preview ${count(files, "file")}` : "Nothing selected";
  };
  const groups = h("div", {}, ...state.groups.map((group) => drawGroup(group, refresh)));
  all.onchange = () => {
    for (const group of state.groups) group.selected = all.checked;
    groups.replaceChildren(...state.groups.map((group) => drawGroup(group, refresh)));
    refresh();
  };

  const shown = state.groups.length;
  panel.replaceChildren(
    h("div", { className: "toolbar" },
      h("label", {}, all, "Select all"),
      h("span", { className: "push" }),
      action,
      button,
    ),
    shown < state.totalGroups
      ? h("p", { className: "toolbar muted", textContent: `Showing the ${shown} largest of ${state.totalGroups} groups. Only these will be cleaned up.` })
      : "",
    groups,
  );
  refresh();
}

function drawAllClear() {
  const { id, folder, files_scanned: files } = state.scan;
  const before = state.history.find((scan) => scan.id === id)?.duplicate_count;
  const title = !files
    ? "No files in this folder"
    : before
      ? "No exact duplicates left"
      : files === 1 ? "The only file is unique" : `All ${files.toLocaleString()} files are unique`;
  return h("div", { className: "clear" },
    h("span", { className: "shield" }, icon("shield")),
    h("h2", { textContent: title }),
    h("p", { className: "muted path", textContent: `No two files in ${folder} have the same content.` }),
    h("div", { className: "actions" },
      state.online
        ? h("button", { onclick: () => $("upload").click() }, icon("file-up"), "Check more files")
        : h("button", { onclick: focusFolder }, icon("folder-plus"), "Scan another folder"),
      h("button", { className: "link", onclick: loadSamples }, "Load sample duplicates"),
    ),
  );
}

function drawGroup(group, onChange) {
  const title = `${group.files.length} copies, ${formatSize(group.size_bytes)} each`;
  const files = h("div");
  const drawFiles = () =>
    files.replaceChildren(...group.files.map((file) => {
      const kept = file.id === group.keep;
      const fate = onChange && group.selected ? (kept ? "Keep" : "Remove") : "";
      const radio = h("input", {
        type: "radio",
        name: `keep-${group.sha256}`,
        checked: kept,
        disabled: !onChange || !group.selected,
        onchange: () => {
          group.keep = file.id;
          drawFiles();
          files.querySelector("input:checked").focus();
        },
      });
      radio.setAttribute("aria-label", `Keep ${file.name}`);
      return h("label", { className: "file" },
        radio,
        h("span", { className: "path", textContent: file.name }),
        h("span", { className: "date muted small", textContent: formatDate(file.modified_ms) }),
        h("span", { className: `fate ${kept ? "keep" : ""}`, textContent: fate }),
      );
    }));
  drawFiles();

  if (!onChange) return h("div", { className: "group" }, h("h3", { textContent: title }), files);
  const include = h("input", {
    type: "checkbox",
    checked: group.selected,
    onchange: () => {
      group.selected = include.checked;
      drawFiles();
      onChange();
    },
  });
  return h("div", { className: "group" }, h("header", {}, h("label", {}, include, title)), files);
}

async function previewCleanup(action) {
  const remove = state.groups
    .filter((group) => group.selected)
    .flatMap((group) => group.files.filter((file) => file.id !== group.keep).map((file) => file.id));

  await run("Preparing preview", async () => {
    const plan = await api("/api/cleanup/preview", { scan_id: state.scan.id, action, remove });
    const { label, note, done } = ACTIONS[action];
    openDialog({
      title: `${label}: ${count(plan.items.length, "file")}, ${formatSize(plan.total_bytes)}`,
      note,
      dangerous: action === "delete",
      confirmLabel: label,
      list: plan.items.map((item) =>
        h("li", {},
          item.file,
          h("div", { className: "muted small", textContent: `Keeping ${item.kept}` }),
        ),
      ),
      onConfirm: (confirmation) =>
        run("Checking each file again, then cleaning up", async () => {
          const job = await api(`/api/cleanup/${plan.plan_id}/confirm`, { confirmation });
          const result = await finishJob(job);
          await openScan(state.scan.id);
          return describeResult(result, done);
        }),
    });
  });
}

function describeResult({ succeeded, problems }, done) {
  let text = `${count(succeeded, "file")} ${done}.`;
  if (problems.length) {
    const reasons = problems.slice(0, 3).map(({ path, message }) => `${path}: ${message}`);
    text += ` ${count(problems.length, "file")} left alone. ${reasons.join("; ")}`;
    if (problems.length > 3) text += "; and more";
  }
  return text;
}

// --- Near-duplicates --------------------------------------------------------

function describeMatch({ score, kind }) {
  const things = kind === "row" ? "rows" : "documents";
  const percent = Math.round(score * 100);
  // "100% similar" would suggest an exact copy, which these are not.
  return percent === 100 ? `Almost identical ${things}` : `${percent}% similar ${things}`;
}

function drawPhotos(similar) {
  if (!similar?.photos_total) return [];
  const { photos, photos_total: total } = similar;
  const shown = total > photos.length ? `, showing the first ${photos.length}` : "";
  const version = Date.now(); // So "Compare again" never shows an old picture.
  const side = (number, name, { file, text }) => {
    const preview = h("img", { alt: `Preview of ${file}`, loading: "lazy" });
    preview.onerror = () =>
      preview.replaceWith(h("p", { className: "no-preview muted small", textContent: "No preview for this photo." }));
    preview.src = `/api/scans/${state.scan.id}/photos/${number}/${name}?v=${version}`;
    return h("div", {},
      preview,
      h("p", { className: "path", textContent: file }),
      h("p", { className: "muted small", textContent: text }),
    );
  };
  return [
    h("div", { className: "section" },
      h("h3", { textContent: "Similar photos" }),
      h("p", { className: "muted", textContent: `${count(total, "pair")}${shown}. These look alike, but may be two different shots.` }),
    ),
    ...photos.map((pair, number) =>
      h("div", { className: "pair photos" },
        h("div", { className: "sides" }, side(number, "left", pair.left), side(number, "right", pair.right)),
      ),
    ),
  ];
}

function drawRelated(similar, side) {
  if (!similar?.related_total && !similar?.usedMeaning) return [];
  const { related, related_total: total } = similar;
  const shown = total > related.length ? `, showing the first ${related.length}` : "";
  // No percentages: the model scores texts that disagree as highly as real rewrites.
  return [
    h("div", { className: "section" },
      h("h3", { textContent: "Possibly related documents" }),
      h("p", { className: "muted", textContent: `${count(total, "pair")}${shown}. These cover a similar topic, but the facts may disagree. Read both before you decide anything.` }),
    ),
    ...related.map((pair) =>
      h("div", { className: "pair" }, h("div", { className: "sides" }, side(pair.left), side(pair.right))),
    ),
  ];
}

function drawSimilar(panel) {
  const { similar } = state;
  setCount("similar", similar && similar.total + similar.photos_total + similar.related_total);
  const start = h("button", {
    className: similar ? "" : "primary",
    textContent: similar ? "Compare again" : "Find near-duplicates",
    onclick: () =>
      run("Comparing documents, table rows and photos", async () => {
        const options = {
          meaning: state.useMeaning,
          read_scans: state.useScans,
          passwords: state.passwords,
        };
        const result = await finishJob(await api(`/api/scans/${state.scan.id}/similar`, options));
        state.similar = { ...result, usedMeaning: options.meaning };
        drawSimilar(panel);
        const skipped = state.similar.skipped;
        return skipped.length
          ? `${count(skipped.length, "file")} skipped. ${skipped.slice(0, 3).map((s) => `${s.path}: ${s.message}`).join("; ")}`
          : "";
      }),
  });
  const intro = similar
    ? `${count(similar.total + similar.photos_total, "pair")} to review${similar.total > similar.pairs.length ? `, showing the first ${similar.pairs.length} text matches` : ""}. These are never cleaned up automatically.`
    : "Compares documents, table rows and photos to find ones that are almost the same.";
  const missingText = similar?.pairs.some((pair) => pair.kind === "row" && !pair.left.text);

  const side = ({ file, row, text }) =>
    h("div", {},
      h("p", { className: "path", textContent: text || file }),
      h("p", { className: "muted small path", textContent: row ? `${text ? `${file}, ` : ""}row ${row}` : "" }),
    );
  const useMeaning = h("input", {
    type: "checkbox",
    checked: state.useMeaning,
    disabled: !state.meaningReady,
    onchange: () => (state.useMeaning = useMeaning.checked),
  });
  const useScans = h("input", {
    type: "checkbox",
    checked: state.useScans,
    disabled: !state.scansReady,
    onchange: () => (state.useScans = useScans.checked),
  });
  const password = h("input", {
    type: "password",
    autocomplete: "off",
    ariaLabel: "Password for the locked files",
    placeholder: "Password",
  });
  const unlock = h("form", {
    className: "toolbar",
    onsubmit: (event) => {
      event.preventDefault();
      if (!password.value) return;
      // Files can have different passwords, so keep the last few.
      state.passwords = [...state.passwords, password.value].slice(-20);
      start.click();
    },
  },
    h("p", { textContent: `${count(similar?.locked ?? 0, "file")} locked with a password.` }),
    password,
    h("button", { textContent: "Unlock and compare" }),
    h("span", { className: "muted small", textContent: "The password is not saved." }),
  );
  panel.replaceChildren(
    h("div", { className: "toolbar" }, h("p", { className: "muted", textContent: intro }), h("span", { className: "push" }), start),
    h("div", { className: "toolbar laptop-only" },
      h("label", {}, useMeaning, "Also look for related documents with the AI model"),
      state.meaningReady
        ? ""
        : h("span", { className: "muted small", textContent: "Optional, and not set up here. The README explains how." }),
    ),
    h("div", { className: "toolbar laptop-only" },
      h("label", {}, useScans, "Read scanned PDFs too"),
      h("span", { className: "muted small", textContent: state.scansReady ? "Slower: expect a few pages a second." : "Needs Windows, or Tesseract and Poppler." }),
    ),
    similar?.locked ? unlock : "",
    missingText
      ? h("p", { className: "toolbar muted small", textContent: "Row contents are not saved, for privacy. Compare again to see them." })
      : "",
    ...(similar?.pairs ?? []).map((pair) =>
      h("div", { className: "pair" },
        h("h3", { textContent: describeMatch(pair) }),
        h("div", { className: "sides" }, side(pair.left), side(pair.right)),
      ),
    ),
    ...drawPhotos(similar),
    ...drawRelated(similar, side),
  );
}

// --- Undo -------------------------------------------------------------------

async function drawUndo(panel) {
  const { items } = await api("/api/actions");
  setCount("undo", items.length);
  if (!items.length) {
    panel.replaceChildren(h("p", { className: "muted", textContent: "Nothing to undo. Quarantined and linked files appear here." }));
    return;
  }
  const quarantined = items.filter((item) => item.status === "quarantined");
  const size = quarantined.reduce((total, item) => total + item.size_bytes, 0);
  const empty = h("button", {
    textContent: "Empty quarantine",
    onclick: () => confirmEmpty(quarantined, size),
  });

  panel.replaceChildren(
    h("div", { className: "toolbar" },
      h("p", { className: "muted", textContent: `${count(quarantined.length, "file")} in quarantine, using ${formatSize(size)}` }),
      h("span", { className: "push" }),
      quarantined.length ? empty : "",
    ),
    ...items.map((item) => {
      const undo = h("button", {
        textContent: item.status === "linked" ? "Make separate" : "Restore",
        onclick: () =>
          run(item.status === "linked" ? "Making a separate copy" : "Restoring", async () => {
            const { path } = await api(`/api/actions/${item.id}/restore`, {});
            await openScan(state.scan.id);
            return item.status === "linked" ? `${path} is a separate file again` : `Restored ${path}`;
          }),
      });
      undo.setAttribute("aria-label", `${undo.textContent}: ${item.path}`);
      const detail = item.status === "linked" ? `Linked to ${item.kept_path}` : "In quarantine";
      return h("div", { className: "row" },
        h("div", {},
          h("p", { className: "path", textContent: item.path }),
          h("p", { className: "muted small path", textContent: `${detail}, ${formatSize(item.size_bytes)}` }),
        ),
        undo,
      );
    }),
  );
}

function confirmEmpty(items, size) {
  openDialog({
    title: `Permanently delete ${count(items.length, "file")}, ${formatSize(size)}`,
    note: "This cannot be undone. Any file that might be the last copy is left in quarantine.",
    dangerous: true,
    confirmLabel: "Delete permanently",
    list: items.map((item) => h("li", { textContent: item.path })),
    onConfirm: (confirmation) =>
      run("Checking for other copies, then deleting", async () => {
        const result = await finishJob(
          await api("/api/quarantine/empty", { confirmation, action_ids: items.map((item) => item.id) }),
        );
        await openScan(state.scan.id);
        return describeResult(result, "permanently deleted");
      }),
  });
}

// --- Dialogs ----------------------------------------------------------------

function openDialog({ title, note, list, dangerous, confirmLabel, onConfirm }) {
  const dialog = $("dialog");
  const word = h("input", { autocomplete: "off", spellcheck: false });
  const confirm = h("button", {
    className: dangerous ? "danger" : "primary",
    textContent: confirmLabel,
    disabled: dangerous,
    onclick: () => {
      dialog.close();
      onConfirm(word.value);
    },
  });
  word.oninput = () => (confirm.disabled = word.value !== "DELETE");
  dialog.replaceChildren(
    h("h2", { id: "dialog-title", textContent: title }),
    h("p", { className: dangerous ? "warning" : "muted", textContent: note }),
    h("ul", { className: "scroll" }, ...list),
    dangerous ? h("label", { className: "confirm" }, "Type DELETE to confirm", word) : "",
    h("div", { className: "buttons" },
      h("button", { textContent: "Cancel", onclick: () => dialog.close() }),
      confirm,
    ),
  );
  dialog.showModal();
}

async function browse(path) {
  const dialog = $("dialog");
  const query = path ? `?path=${encodeURIComponent(path)}` : "";
  const listing = await api(`/api/folders${query}`);
  const link = (label, target) =>
    h("li", {}, h("button", { textContent: label, onclick: () => openFolder(target) }));
  const openFolder = (target) => browse(target).catch((error) => {
    dialog.close();
    setStatus(error.message, "error");
  });

  dialog.replaceChildren(
    h("h2", { id: "dialog-title", textContent: "Choose a folder" }),
    h("p", { className: "muted path", textContent: listing.path ?? "Folders DedupeLens may open" }),
    h("ul", { className: "scroll" },
      listing.path ? link("Back", listing.parent) : "",
      ...listing.folders.map((folder) => link(folder.name, folder.path)),
      listing.folders.length ? "" : h("li", { className: "muted", textContent: "No folders inside this one" }),
    ),
    h("div", { className: "buttons" },
      h("button", { textContent: "Cancel", onclick: () => dialog.close() }),
      h("button", {
        className: "primary",
        textContent: "Use this folder",
        disabled: !listing.path,
        onclick: () => {
          $("folder").value = listing.path;
          dialog.close();
        },
      }),
    ),
  );
  if (!dialog.open) dialog.showModal();
}

// --- Start ------------------------------------------------------------------

async function openNewScan(job) {
  const { scan_id } = await finishJob(job);
  state.tab = "exact";
  await openScan(scan_id);
}

const scanFolder = (folder) =>
  run("Scanning. Large folders can take a few minutes.", async () =>
    openNewScan(await api("/api/scans", { folder })),
  );

const loadSamples = () =>
  run("Making and scanning the sample files", async () => openNewScan(await api("/api/samples", {})));

function focusFolder() {
  $("folder").focus();
  $("folder").select();
}

$("scan-form").onsubmit = (event) => {
  event.preventDefault();
  scanFolder($("folder").value.trim());
};
$("forget").onclick = () =>
  openDialog({
    title: "Delete my files now",
    note: "This deletes every file you uploaded and your history here. The files on your device are not touched.",
    list: state.history.map((scan) =>
      h("li", { textContent: `${scan.folder}, ${count(scan.files_scanned, "file")}, ${formatDate(scan.started_at)}` }),
    ),
    confirmLabel: "Delete",
    onConfirm: () =>
      run("Deleting your files", async () => {
        const { deleted } = await api("/api/my-files", undefined, { method: "DELETE" });
        Object.assign(state, { scan: null, groups: [], tab: "exact", similar: null, passwords: [] });
        $("results").hidden = $("tabs").hidden = true;
        for (const name of tabNames) $(`panel-${name}`).hidden = true;
        await loadHistory();
        $("empty").hidden = false;
        return deleted
          ? "Your files have been deleted."
          : "Your files will be deleted as soon as the current check stops.";
      }),
  });
$("rescan").onclick = () => scanFolder(state.scan.folder);
$("samples").onclick = loadSamples;

function uploadFiles(files) {
  const total = [...files].reduce((sum, file) => sum + file.size, 0);
  if (state.uploadMb && total > (state.uploadMb - 0.1) * 1024 * 1024) {
    setStatus(
      `Those files are ${formatSize(total)} together. You can check up to ${state.uploadMb} MB at a time.`,
      "error",
    );
    return;
  }
  const form = new FormData();
  for (const file of files) form.append("files", file);
  if (form.has("files")) {
    run("Copying and scanning the files", async () => openNewScan(await api("/api/uploads", form)));
  }
}

$("upload").onchange = () => {
  uploadFiles($("upload").files);
  $("upload").value = "";
};

// Without this, a file dropped beside the box would replace the whole page.
window.addEventListener("dragover", (event) => event.preventDefault());
window.addEventListener("drop", (event) => event.preventDefault());
for (const kind of ["dragenter", "dragover", "dragleave", "drop"]) {
  $("drop").addEventListener(kind, (event) => {
    $("drop").classList.toggle("over", kind === "dragenter" || kind === "dragover");
    if (kind !== "drop") return;
    const items = [...event.dataTransfer.items];
    if (items.some((item) => item.webkitGetAsEntry?.()?.isDirectory)) {
      setStatus(
        state.online
          ? "Folders can't be dropped here. Open the folder and select the files inside."
          : "Folders can't be dropped here. Use Browse to pick one.",
        "error",
      );
    } else {
      uploadFiles(event.dataTransfer.files);
    }
  });
}

$("browse").onclick = () => browse().catch((error) => setStatus(error.message, "error"));

const tabNames = Object.keys(TABS);
tabNames.forEach((name, index) => {
  const tab = $(`tab-${name}`);
  tab.onclick = () => showTab(name).catch((error) => setStatus(error.message, "error"));
  // Arrow keys move between tabs, as screen reader users expect.
  tab.onkeydown = (event) => {
    const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
    if (!step) return;
    const next = $(`tab-${tabNames.at((index + step) % tabNames.length)}`);
    next.focus();
    next.click();
  };
});

// --- Keyboard shortcuts -------------------------------------------------------

const SHORTCUTS = {
  n: ["N", "Type a folder to scan", focusFolder],
  r: ["R", "Scan this folder again", () => state.scan && !state.scan.is_upload && $("rescan").click()],
  1: ["1", "Exact duplicates", () => state.scan && $("tab-exact").click()],
  2: ["2", "Near-duplicates", () => state.scan && $("tab-similar").click()],
  3: ["3", "Undo", () => state.scan && $("tab-undo").click()],
  "?": ["?", "Show this list", showShortcuts],
};

// The online version has no folders and nothing to undo.
const allowedHere = ([key]) => !state.online || !["N", "R", "3"].includes(key);

function showShortcuts() {
  const dialog = $("dialog");
  const rows = Object.values(SHORTCUTS).filter(allowedHere).map(([key, label]) =>
    h("li", {}, h("span", { textContent: label }), h("kbd", { textContent: key })),
  );
  dialog.replaceChildren(
    h("h2", { id: "dialog-title", textContent: "Keyboard shortcuts" }),
    h("ul", { className: "shortcuts" }, ...rows),
    h("div", { className: "buttons" }, h("button", { textContent: "Close", onclick: () => dialog.close() })),
  );
  dialog.showModal();
}

$("shortcuts").onclick = showShortcuts;
document.addEventListener("keydown", (event) => {
  const typing = event.target.closest("input:not([type=checkbox], [type=radio]), select, textarea");
  if (!$("welcome").hidden || typing || $("dialog").open || event.ctrlKey || event.metaKey || event.altKey) return;
  const shortcut = SHORTCUTS[event.key.toLowerCase()];
  if (!shortcut || !allowedHere(shortcut)) return;
  event.preventDefault(); // Or the "n" would also be typed into the box.
  shortcut[2]();
});

// --- Installing as an app -----------------------------------------------------

navigator.serviceWorker?.register("/sw.js").catch(() => {}); // The page works without it.

let installPrompt = null;
window.addEventListener("beforeinstallprompt", (event) => {
  event.preventDefault(); // Show our own button in place of the browser's.
  installPrompt = event;
  $("install").hidden = false;
});
window.addEventListener("appinstalled", () => ($("install").hidden = true));
$("install").onclick = async () => {
  $("install").hidden = true; // Each prompt can be used only once.
  await installPrompt.prompt();
};

function setUpOnline() {
  document.body.classList.add("online");
  $("upload-title").textContent = "Check your files";
  $("promise").textContent = "Private, and deleted after an hour";
  $("intro").textContent =
    `Choose up to 200 files (${state.uploadMb} MB) from your phone or computer. You'll see which ones are copies. ` +
    "Other visitors can't see them, and they are deleted an hour after you leave.";
}

function showAccount() {
  const dialog = $("dialog");
  const { name, email } = state.person;
  dialog.replaceChildren(
    h("h2", { id: "dialog-title", textContent: name || email || "Your account" }),
    name && email ? h("p", { className: "muted path", textContent: email }) : "",
    h("p", { className: "muted small", textContent: "Signing out keeps your files here for up to an hour. To remove them first, use Delete my files now." }),
    h("div", { className: "buttons" },
      h("button", { textContent: "Close", onclick: () => dialog.close() }),
      h("button", {
        className: "primary",
        textContent: "Sign out",
        onclick: () => {
          dialog.close();
          run("Signing out", async () => location.assign((await api("/api/sign-out", {})).address));
        },
      }),
    ),
  );
  dialog.showModal();
}

function setUpAccount(person) {
  const words = (person.name || person.email || "?").split(/\s+/);
  const letters = words.length > 1 ? words[0][0] + words.at(-1)[0] : words[0][0];
  $("account").textContent = letters.toUpperCase();
  $("account").setAttribute("aria-label", `Account: ${person.name || person.email}`);
  $("account").hidden = false;
  $("account").onclick = showAccount;
}

const SIGN_IN_PROBLEMS = {
  failed: "Sign-in didn't work. Please try again.",
  cancelled: "Sign-in was cancelled.",
};

run("Loading", async () => {
  const about = await api("/api/about");
  state.online = about.online;
  state.uploadMb = about.upload_mb;
  state.person = about.person;
  const problem = SIGN_IN_PROBLEMS[new URLSearchParams(location.search).get("sign-in")];
  if (location.search) history.replaceState(null, "", "/"); // So a reload is clean.
  if (state.online) setUpOnline();
  if (about.sign_in && !about.person) {
    document.body.classList.add("signed-out");
    $("welcome").hidden = false;
    return problem;
  }
  if (about.person) setUpAccount(about.person);
  const { folders } = await api("/api/folders");
  if (folders.length === 1) $("folder").value = folders[0].path;
  const [latest] = await loadHistory();
  if (latest) await openScan(latest.id);
  else $("empty").hidden = false;
});
