/* The server-drawn screens' script. Hand-written, served from disk, no build
 * step and no framework; it loads beside the v2 shell's scripts, all from
 * 'self', so `script-src 'self'` with no inline script is a policy the
 * dashboard can keep.
 *
 * What it does, and no more: it submits workflow forms, runs the registered
 * command picker, and keeps one key, `p` for the picker. The shell's key
 * sheet lists it from PAGE_KEYS; j, k, Enter, ?, Escape and `/`, the shell's
 * one bar (sd:5539), are shell.js's (sd:3586). It builds no markup from a string: every node
 * below is created with `createElement` and filled with `textContent`, so no
 * write of raw markup appears in this folder. It also reveals nothing:
 * every control on the page is rendered visible, because a hover-only or
 * focus-only affordance is one a finger never finds.
 */

(function () {
  "use strict";

  document.querySelectorAll("time[data-local-time]").forEach(function (node) {
    var date = new Date(node.getAttribute("datetime"));
    if (!Number.isNaN(date.getTime())) {
      node.textContent = new Intl.DateTimeFormat(undefined, {
        dateStyle: "medium", timeStyle: "short"
      }).format(date);
    }
  });
  document.querySelectorAll("[data-changed-fields] input, [data-changed-fields] select, [data-changed-fields] textarea")
    .forEach(function (node) { node.dataset.initialValue = node.value; });

  document.querySelectorAll("[data-workflow-form]").forEach(function (form) {
    var match = /^\/api\/items\/([1-9][0-9]*)\/notes$/.exec(form.getAttribute("action"));
    var kind = form.elements.namedItem("kind");
    if (!match || !kind) { return; }
    kind.addEventListener("change", function () {
      var previous = form.dataset.cli;
      var command = "sd task note " + match[1] + " TEXT --kind " + kind.value;
      form.dataset.cli = command;
      document.querySelectorAll(".cli-equivalents code.command").forEach(function (node) {
        if (node.textContent === previous) { node.textContent = command; }
      });
    });
  });

  // Every screen draws inside the v2 shell (sd:3586, pages.shell_page), which owns j, k, Enter, ?, Escape and / (its one
  // bar, sd:5539). This script keeps p, which the shell's key sheet lists from PAGE_KEYS. A key that ends a pending g-chord
  // is the shell's.
  window.PAGE_KEYS = [["p", "run a registered command"]];

  document.addEventListener("submit", async function (event) {
    var form = event.target;
    if (!form.matches("[data-workflow-form]") || form.matches("[data-palette-form]")) { return; }
    event.preventDefault();
    var output = form.querySelector(".form-result");
    var button = form.querySelector("button[type=submit]");
    if (button.disabled) { return; }
    var action = form.getAttribute("action");
    var values = {};
    new FormData(form).forEach(function (value, key) {
      var input = form.elements.namedItem(key);
      if (key !== "revision" && form.hasAttribute("data-changed-fields") &&
          input && value === input.dataset.initialValue) { return; }
      values[key] = value;
    });
    ["priority", "due", "repo"].forEach(function (key) {
      if (Object.prototype.hasOwnProperty.call(values, key) && values[key] === "") {
        values[key] = null;
      }
    });
    if (values.priority !== undefined && values.priority !== null) {
      values.priority = Number(values.priority);
    }
    if (values.correct !== undefined) { values.correct = values.correct === "true"; }
    if (values.parked !== undefined) { values.parked = values.parked === "true"; }
    if (action === "/api/contributions/acknowledge") {
      values.event_ids = Array.from(form.querySelectorAll('[name="event_ids"]')).map(function (input) { return input.value; });
    }
    if (action === "/api/run") {
      // The item page's Queue build: one item at its revision (Tasks posts its own runs).
      var item = form.querySelector('[name="items"]');
      values = { items: [Number(item.value)], revisions: { [item.value]: item.dataset.itemRevision }, parallel: false,
        budget_minutes: Number(values.budget_minutes),
        ...(values.budget_usd !== undefined && values.budget_usd !== "" ? { budget_usd: Number(values.budget_usd) } : {}) };
    }
    if (/^\/api\/skill-reviews\/[0-9]+\/apply$/.test(action)) {
      values.notes = Array.from(form.querySelectorAll('[name="notes"]:checked')).map(function (input) { return Number(input.value); });
    }
    var token = document.querySelector('meta[name="sd-csrf"]');
    button.disabled = true;
    output.textContent = "Saving…";
    output.removeAttribute("data-error");
    try {
      var response = await fetch(action, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-SD-CSRF": token ? token.content : "" },
        body: JSON.stringify(values)
      });
      var result = await response.json();
      if (!response.ok) {
        output.textContent = result.error || "The change could not be saved.";
        if (result.reload) {
          var reload = document.createElement("a");
          reload.href = window.location.pathname + window.location.search;
          reload.textContent = " Reload current item";
          output.appendChild(reload);
        }
        output.setAttribute("data-error", "true");
        return;
      }
      output.textContent = "Saved.";
      window.location.assign(action === "/api/contributions/acknowledge" ? window.location.pathname + window.location.search :
        result.item && typeof result.item === "object" ?
        "/item/" + encodeURIComponent(result.item.id) :
        action.startsWith("/api/skills/") ? "/intake" :
        window.location.pathname + window.location.search);
    } catch (problem) {
      output.textContent = "The response was interrupted. Reload to check whether it saved before trying again.";
      output.setAttribute("data-error", "true");
    } finally {
      button.disabled = false;
    }
  });

})();


/* Finite command picker: all server input is a registered ID plus typed values. */
(function () {
  "use strict";
  var dialog = document.getElementById("command-palette");
  if (!dialog) { return; }
  var form = dialog.querySelector("[data-palette-form]");
  var item = form.elements.namedItem("item"), command = form.elements.namedItem("command");
  var output = dialog.querySelector("[data-palette-output]");
  var message = dialog.querySelector("[data-palette-message]");
  var filter = dialog.querySelector("[data-palette-filter]");
  var inventory = null, selected = null, opener = null, busy = false;
  var pageItem = location.pathname.match(/^\/item\/([1-9][0-9]*)\/?$/);
  var chosenItem = pageItem ? pageItem[1] : null;

  function node(name, text) {
    var element = document.createElement(name);
    if (text !== undefined) { element.textContent = text; }
    return element;
  }
  async function request(url, values) {
    var options = {credentials: "same-origin", cache: "no-store"};
    if (values !== undefined) {
      options.method = "POST";
      options.headers = {"Content-Type": "application/json", "X-SD-CSRF": document.querySelector('meta[name="sd-csrf"]').content};
      options.body = JSON.stringify(values);
    }
    var response = await fetch(url, options), result = await response.json();
    if (!response.ok) { throw new Error(result.error || "Command request failed."); }
    return result;
  }
  function options(select, values, current) {
    select.replaceChildren();
    values.forEach(function (value) {
      var option = node("option", value.label); option.value = value.value;
      option.selected = String(value.value) === String(current);
      select.appendChild(option);
    });
  }
  function quote(value) {
    value = String(value);
    return /^[a-zA-Z0-9_./:=+-]+$/.test(value) ? value : "'" + value.replace(/'/g, "'\"'\"'") + "'";
  }
  function updateCommand() {
    var display = dialog.querySelector("[data-palette-cli]");
    if (!selected || !inventory.item) {
      display.textContent = "Choose an item and command to see what it runs.";
      return;
    }
    var values = {}, held = null, complete = true;
    Object.entries(selected.placeholders).forEach(function (pair) {
      var input = form.elements.namedItem("value-" + pair[0]);
      var value = pair[1] === "item" ? inventory.item : input && input.value;
      if (value === null || value === undefined || value === "") { complete = false; return; }
      values[pair[0]] = value;
      if (pair[1] === "build") { held = inventory.builds.find(function (row) { return String(row.id) === String(value); }); }
    });
    if (selected.scope !== "worktree" && !held) { complete = false; }
    display.textContent = complete ? "Registered command: " +
      selected.argv.map(function (part) { return quote(part[0] === "{" ? values[part.slice(1, -1)] : part); }).join(" ") :
      "Complete the typed fields to see the exact command.";
    form.querySelector("button[type=submit]").disabled = busy || !complete;
  }
  function selectCommand() {
    selected = inventory && inventory.entries.find(function (entry) { return entry.name === command.value; });
    var container = dialog.querySelector("[data-palette-values]"); container.replaceChildren();
    form.querySelector("button[type=submit]").disabled = busy || !selected || !inventory.item;
    updateCommand();
    dialog.querySelector("[data-palette-scope]").textContent = !selected ? "" : selected.scope === "worktree" ?
      (selected.mutates ? "Queues an isolated checkout. The runner retains its output; command success does not finish the task." :
        "Runs immediately in the item's held checkout, or its registered repository when no checkout is held.") :
      "Controls the selected existing attempt. An uncertain response will be reconciled before another action.";
    if (!selected) { return; }
    Object.entries(selected.placeholders).forEach(function (pair) {
      var name = pair[0], kind = pair[1];
      if (kind === "item") { return; }
      var label = node("label", kind === "destination" ? "New absolute path" : kind === "build" ? "Attempt" : "Provider");
      var input = node(kind === "destination" ? "input" : "select"); input.name = "value-" + name; input.required = true;
      if (kind === "destination") { input.type = "text"; input.placeholder = "/absolute/new-directory"; }
      if (kind === "provider") { options(input, inventory.providers.map(function (provider) { return {value: provider, label: provider}; })); }
      if (kind === "build") { options(input, inventory.builds.map(function (held) {
        return {value: held.id, label: "#" + held.id + " · " + held.status + (held.run ? " · attempt " + held.run.run : " · queued")};
      })); }
      input.addEventListener("input", updateCommand);
      input.addEventListener("change", updateCommand);
      label.appendChild(input); container.appendChild(label);
    });
    updateCommand();
  }
  function applyFilter() {
    var query = filter.value.toLowerCase();
    dialog.querySelectorAll("[data-palette-local]").forEach(function (button) { button.hidden = !button.textContent.toLowerCase().includes(query); });
    if (!inventory || !inventory.configured) { return; }
    var previous = command.value;
    options(command, inventory.entries.filter(function (entry) {
      return (entry.label + " " + entry.argv.join(" ")).toLowerCase().includes(query);
    }).map(function (entry) { return {value: entry.name, label: entry.label}; }), previous);
    selectCommand();
  }
  async function load() {
    form.hidden = true;
    message.textContent = "Loading registered commands…";
    try {
      inventory = await request("/api/palette?screen=" + encodeURIComponent(dialog.dataset.screen) +
        (chosenItem ? "&item=" + encodeURIComponent(chosenItem) : ""));
      if (!inventory.configured) { message.textContent = inventory.message; return; }
      form.hidden = false;
      message.textContent = inventory.entries.length ? "Choose an item and command." : "No commands are registered on this screen.";
      if (inventory.rejected && inventory.rejected.length) {
        message.textContent += " Rejected from commands.yaml: " + inventory.rejected.map(function (row) { return row.name + " (" + row.reason + ")"; }).join("; ") + ".";
      }
      options(item, [{value: "", label: "Choose an item"}].concat(inventory.items.map(function (row) {
        return {value: row.id, label: "#" + row.id + " · " + row.title};
      })), inventory.item);
      applyFilter();
    } catch (error) { message.textContent = error.message; }
  }
  function localActions() {
    var container = dialog.querySelector("[data-palette-actions]"); container.replaceChildren();
    document.querySelectorAll("main [data-workflow-form][data-cli]:not([data-palette-form])").forEach(function (target) {
      var submit = target.querySelector("button[type=submit]");
      if (!submit) { return; }
      var button = node("button", submit.textContent + " · " + target.dataset.cli);
      button.type = "button"; button.dataset.paletteLocal = "true";
      button.addEventListener("click", function () {
        dialog.close();
        var ancestor = target.parentElement;
        while (ancestor) { if (ancestor.tagName === "DETAILS") { ancestor.open = true; } ancestor = ancestor.parentElement; }
        target.scrollIntoView({block: "center"});
        (target.querySelector("input:not([type=hidden]),select,textarea") || submit).focus();
      });
      container.appendChild(button);
    });
  }
  function open(trigger) {
    if (dialog.open) { return; }
    opener = trigger || document.activeElement;
    localActions(); dialog.showModal(); filter.focus(); load();
  }
  document.querySelectorAll("[data-palette-open]").forEach(function (button) { button.addEventListener("click", function () { open(button); }); });
  dialog.querySelector("[data-palette-close]").addEventListener("click", function () { dialog.close(); });
  dialog.addEventListener("close", function () { if (opener && opener.isConnected) { opener.focus(); } });
  document.addEventListener("keydown", function (event) {
    var typing = event.target.closest("input,select,textarea,[contenteditable=true]");
    // Cmd-K is the shell's palette and p after g is the shell's chord (sd:3586).
    if (event.ctrlKey || event.metaKey || event.altKey || (window.shell && window.shell.chording()) ||
        document.querySelector("dialog[open]")) { return; }
    if (!typing && event.key === "p") { event.preventDefault(); open(); }
  });
  filter.addEventListener("input", applyFilter);
  command.addEventListener("change", selectCommand);
  item.addEventListener("change", function () { chosenItem = item.value || null; load(); });

  async function readOutput(note, target) {
    var offset = 0, text = "", state;
    do {
      state = await request("/api/executions/" + note + "?offset=" + offset);
      text += state.output; offset = state.next_offset;
    } while (state.output.length && offset < 2097152);
    target.textContent = text || (state.output_expired ?
      "Output expired on " + state.output_expired + " (kept ninety days); the entry, arguments and exit code remain." :
      state.ended ? "Command ended with no output." : "Waiting for output…");
    return state;
  }
  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    if (busy || !selected || !inventory.item) { return; }
    busy = true; form.querySelector("button[type=submit]").disabled = true;
    var polling, values = {}, target = null;
    try {
      Object.entries(selected.placeholders).forEach(function (pair) {
        var kind = pair[1], input = form.elements.namedItem("value-" + pair[0]);
        values[pair[0]] = kind === "item" ? inventory.item : kind === "build" ? Number(input.value) : input.value;
        if (kind === "build" && selected.scope !== "worktree") {
          var held = inventory.builds.find(function (row) { return row.id === values[pair[0]]; });
          if (!held) { throw new Error("Choose a current attempt."); }
          target = {build: held.id, revision: held.revision, run: held.run ? held.run.id : null};
        }
      });
      var prepared = await request("/api/palette/prepare", {item: inventory.item, command: selected.name, values: values,
        revision: inventory.revision, catalog: inventory.sha256, screen: dialog.dataset.screen, target: target});
      var note = prepared.execution.note;
      output.textContent = "Execution #" + note + " recorded before dispatch.";
      if (prepared.builds.length) {
        message.textContent = "Queued build #" + prepared.builds[0].id + ". Follow it on the item or in Activity.";
      } else {
        message.textContent = "Running execution #" + note + "…";
        polling = setInterval(function () { readOutput(note, output).catch(function (error) { message.textContent = error.message; }); }, 1000);
        await request("/api/palette/" + note + "/execute", {});
        var ended = await readOutput(note, output);
        message.textContent = "Execution #" + note + " ended with exit " + ended.exit_code + ".";
      }
    } catch (error) {
      message.textContent = error.message + " Inspect the command in Activity before retrying an unfinished one.";
    } finally {
      clearInterval(polling); busy = false; form.querySelector("button[type=submit]").disabled = true;
      // A fresh snapshot is required for another authorization after this note changed the item.
    }
  });
}());
