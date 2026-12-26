// Keep HA's form, validation and submit handlers. Customize only a Casambi dialog.
const domain = "casambi_bt_select";
const base = "/" + domain;
const sections = new Set(["user", "units", "groups", "scenes", "apply"]);
const dictionaries = new Map();
const moduleVersion = new URL(import.meta.url).searchParams.get("v");

function currentLanguage(hass) {
  return hass.language || hass.locale?.language || "en";
}

function dictionary(locale) {
  const language = locale.split("-")[0];
  const supported = ["ru", "en", "de", "nl"].includes(language) ? language : "en";
  if (!dictionaries.has(supported)) {
    const request = fetch(`${base}/translations/${supported}.json?v=${moduleVersion}`).then(response => {
      if (!response.ok) throw new Error(String(response.status));
      return response.json();
    }).catch(() => {
      dictionaries.delete(supported);
      return {};
    });
    dictionaries.set(supported, request);
  }
  return dictionaries.get(supported);
}

function helpUrl(language, stepId) {
  const section = stepId === "confirm" ? "apply" : stepId;
  const anchor = sections.has(section) ? "#" + section : "";
  return `${base}/help?lang=${encodeURIComponent(language)}${anchor}`;
}

window.addEventListener("show-dialog", event => {
  const params = event.detail?.dialogParams;
  if (event.detail?.dialogTag !== "dialog-data-entry-flow" || !params) return;
  if (![params.domain, params.manifest?.domain, params.startFlowHandler].includes(domain)) return;
  const original = params.flowConfig;
  if (!original) return;
  const flow = { ...original };
  params.flowConfig = flow;
  let strings = {};

  // A returning browser can still have a previous release's translation keys.
  // Supply the installed labels to HA's normal renderers for this dialog only.
  for (const key of Object.keys(original).filter(key => key.startsWith("render"))) {
    flow[key] = (hass, ...args) => {
      const [step, field] = args;
      if (key === "renderShowFormStepFieldLabel" &&
          step?.step_id === "units" && field?.name === "units") return "";
      const context = Object.create(hass);
      context.localize = (key, ...args) => {
        const [placeholders] = args;
        const prefix = `component.${domain}.`;
        if (key.startsWith(prefix)) {
          const text = key.slice(prefix.length).split(".").reduce(
            (value, part) => value?.[part], strings);
          if (typeof text === "string") {
            return text.replace(/\{(\w+)\}/g, (token, name) => placeholders?.[name] ?? token);
          }
        }
        return hass.localize(key, ...args);
      };
      return original[key](context, ...args);
    };
  }

  for (const key of ["createFlow", "fetchFlow", "handleFlowStep"]) {
    if (!original[key]) continue;
    flow[key] = async (hass, ...args) => {
      const language = currentLanguage(hass);
      const [step, labels] = await Promise.all([
        original[key](hass, ...args), dictionary(language),
      ]);
      strings = labels;
      params.manifest = {
        ...params.manifest,
        domain,
        documentation: helpUrl(language, step?.step_id),
      };
      if (step?.type === "menu" && !Array.isArray(step.menu_options) && strings.config?.step[step.step_id]?.menu_options) {
        return { ...step, menu_options: Object.keys(step.menu_options) };
      }
      return step;
    };
  }
}, { capture: true });

// The first-ever setup dialog can already be open when HA loads this module.
window.addEventListener("click", event => {
  const path = event.composedPath();
  const link = path.find(el => el.localName === "a" && el.pathname === base + "/help");
  if (!link) return;
  const dialog = path.find(el => el.localName === "dialog-data-entry-flow");
  const form = dialog?.shadowRoot?.querySelector("step-flow-form");
  if (form?.domain === domain) {
    link.href = helpUrl(currentLanguage(form.hass), form.step.step_id);
  }
}, { capture: true });

// HA positions the menu itself. Match the actual trigger width on each opening,
// including after the dialog is resized or opened using the keyboard.
function sizeSceneMenu(event) {
  const path = event.composedPath();
  const form = path.find(el => el.localName === "step-flow-form");
  if (form?.domain !== domain || form.step?.step_id !== "scenes") return;
  const dropdown = path.find(el => el.localName === "ha-dropdown");
  const field = dropdown?.querySelector('[slot="trigger"]');
  const menu = dropdown?.shadowRoot?.querySelector('[part~="menu"]');
  if (field && menu) {
    menu.style.boxSizing = "border-box";
    menu.style.width = field.getBoundingClientRect().width + "px";
  }
}

for (const event of ["wa-show", "pointerdown", "keydown"]) {
  window.addEventListener(event, sizeSceneMenu, { capture: true });
}
