// UI only. Preference is separate from StarWish's settings and memory.
(() => {
  "use strict";
  const preference = "starwish.interface-language";
  const root = document.documentElement;
  const supported = new Set(["zh-CN", "en"]);
  function readLanguage() {
    try {
      const selected = localStorage.getItem(preference);
      if (supported.has(selected)) return selected;
    } catch { /* storage may be disabled */ }
    try {
      const cookie = document.cookie.split("; ").find((item) => item.startsWith(preference + "="));
      const selected = cookie?.slice(preference.length + 1);
      if (supported.has(selected)) return selected;
    } catch { /* first run without storage */ }
    return null;
  }
  function saveLanguage(selected) {
    try { localStorage.setItem(preference, selected); } catch { /* use cookie fallback */ }
    try { document.cookie = preference + "=" + selected + "; Path=/; Max-Age=315360000; SameSite=Strict"; } catch { /* preference is optional */ }
  }
  const saved = readLanguage();
  root.lang = saved || "zh-CN";
  const catalog = window.StarWishEnglish || Object.freeze({});
  const translate = (value) => {
    const text = value.trim();
    return Object.hasOwn(catalog, text) ? value.replace(text, () => catalog[text]) : value;
  };
  // Only first-party UI chrome is translated. Never translate editable
  // selections, memory text, quotes, model output, source files or logs.
  const protectedContent = "textarea,input,select,option,[contenteditable],pre,code,kbd,samp,#chatLog,#searchResults,#tooltip,.mono,.path,.tag,.gf-queue-items";
  const controls = [
    "button:not([data-source-id],.sk,[data-file],[data-workspace],.diary-toggle,.preset-grid button,.gf-queue-items button)",
    "label", "legend", ".sv-card-h", ".sv-row-l", ".sv-help", ".sv-group", ".sv-subgroup",
    ".sv-item", ".sv-back", ".back", ".sv-link", ".sv-mcp-intro p",
    ".fd-btn", ".fd-dock", "#chatHead > b", "#chatHead .fd-model > span",
    "#mcpStatusButton > span", "#mcpStatusSummary", "#mcpWatchSummary",
    "#tlText", "#stats .chip", "#cmeta .chip", "#emeta .chip",
    "#swNav .sv-navhead > b",
    "#swMain :is(.sw-empty,.th-name,.sv-about,.sv-title,.def-row > div:first-child)",
    "#drawerBody > :is(h2,h3,.sub)", "#drawerBody > .card > .sub",
    "#gf-status", "#gf-reason", "details.sv-card > summary",
    "#intro", "#tab-proposals > :is(.intro,.empty)", "#tab-history > :is(.intro,.empty)",
    "#tab-lib .empty", "#tab-pending > :is(.intro,.empty)",
  ].join(",");
  const attributes = ["aria-label", "placeholder", "title", "alt"];
  function localize(container, isStatic = false) {
    if (!(container instanceof Element) || container.closest(protectedContent)) return;
    const firstParty = (element) => isStatic || element.matches(controls) || element.closest(controls);
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const element = node.parentElement;
        return !element || element.closest(protectedContent + ",script,style,svg") || !firstParty(element)
          ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
      },
    });
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const translated = translate(node.data);
      if (translated !== node.data) node.data = translated;
    }
    const selectors = attributes.map((attr) => "[" + attr + "]").join(",");
    for (const node of [container, ...container.querySelectorAll(selectors)]) {
      if (!isStatic && !node.matches(controls + ",input:not([type=password]),textarea")) continue;
      if (node.closest("#chatLog,#searchResults,#tooltip,[contenteditable]")) continue;
      for (const attr of attributes) {
        const value = node.getAttribute(attr);
        if (value === null) continue;
        const translated = translate(value);
        if (translated !== value) node.setAttribute(attr, translated);
      }
    }
    if (container.matches("input:not([type=password]),textarea")) {
      const value = container.getAttribute("placeholder");
      if (value !== null) {
        const translated = translate(value);
        if (translated !== value) container.setAttribute("placeholder", translated);
      }
    }
  }
  function localizeOptionLabels(container) {
    // Update the display label only; value and textContent are read by the app.
    for (const option of container.matches("option") ? [container] : container.querySelectorAll("option")) {
      const translated = translate(option.label);
      if (translated !== option.label) option.label = translated;
    }
  }
  function enableEnglish() {
    root.lang = "en";
    document.title = translate(document.title);
    localize(document.body, true);
    localizeOptionLabels(document.body);
    const observer = new MutationObserver((entries) => {
      const changed = new Set();
      for (const entry of entries) {
        const target = entry.target.nodeType === Node.TEXT_NODE ? entry.target.parentElement : entry.target;
        if (target?.matches(controls + ",input,textarea,option")) changed.add(target);
        for (const node of entry.addedNodes) {
          if (node instanceof Element) changed.add(node);
          else if (node.parentElement?.closest(controls)) changed.add(node.parentElement);
        }
      }
      for (const target of changed) if (target.isConnected) {
        localize(target);
        localizeOptionLabels(target);
      }
    });
    observer.observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: attributes });
  }
  function showChooser() {
    if (document.querySelector("#swLanguageDialog")) return;
    const dialog = document.createElement("dialog");
    dialog.id = "swLanguageDialog";
    dialog.setAttribute("aria-labelledby", "swLanguageHeading");
    const replacing = readLanguage();
    dialog.innerHTML = '<h2 id="swLanguageHeading"><span lang="zh-CN">选择界面语言</span><span lang="en">Choose a language</span></h2>'
      + '<p><span lang="zh-CN">可以随时切换。</span> <span lang="en">You can change this anytime.</span></p>'
      + (replacing ? '<p lang="' + root.lang + '">'
        + (root.lang === "en" ? "Changing language reloads this page. Save your edits first." : "切换语言会重新加载页面，请先保存编辑。") + '</p>' : '')
      + '<div class="sw-language-actions"><button type="button" lang="zh-CN" data-language="zh-CN">简体中文</button>'
      + '<button type="button" lang="en" data-language="en">English</button></div>';
    dialog.addEventListener("cancel", (event) => {
      if (!readLanguage()) event.preventDefault();
    });
    dialog.addEventListener("close", () => dialog.remove(), { once: true });
    dialog.addEventListener("click", (event) => {
      const selected = event.target.closest("button[data-language]")?.dataset.language;
      if (!supported.has(selected)) return;
      const previous = readLanguage();
      saveLanguage(selected);
      if ((previous || root.lang) !== selected) {
        // Reload only on explicit language changes so the unmodified original
        // source paints the other language. The app's data is unaffected.
        if (readLanguage() === selected) location.reload();
        else if (selected === "en") {
          root.lang = "en";
          document.title = translate(document.title);
          localize(document.body);
          dialog.close();
        } else dialog.close();
        return;
      }
      dialog.close();
    });
    document.body.append(dialog);
    dialog.showModal();
  }
  function init() {
    if (saved === "en") enableEnglish();
    const control = document.createElement("button");
    control.type = "button";
    control.className = "sw-language-control";
    control.textContent = "中文 / EN";
    control.setAttribute("aria-label", "选择界面语言 / Choose interface language");
    control.addEventListener("click", showChooser);
    // Use an existing chrome container, but never register as a panel tab.
    document.querySelector("#topbar .brand, .ctop .brand, .gf-top .brand, .gf-topbar .brand, header .brand")?.append(control);
    if (!control.isConnected) document.body.append(control);
    if (!saved) showChooser();
  }
  // Loaded before the original page module, after the page markup.
  init();
})();
