import { computeAccessibleName } from "dom-accessibility-api";

const TRACKING_PREFIXES = ["utm_", "mc_", "ga_"];
const TRACKING_NAMES = new Set([
  "gclid", "fbclid", "ref", "_ga", "_gl", "igshid", "yclid", "msclkid",
  "dclid", "ttclid", "li_fat_id", "vero_id", "wickedid", "mkt_tok",
]);
const SCOPE_ROLES = new Set([
  "dialog", "form", "search", "navigation", "main", "complementary",
  "tabpanel", "list", "region",
]);

function normalizeText(value, { numbers = true } = {}) {
  let out = String(value || "").normalize("NFKC").replace(/\s+/g, " ").trim().toLowerCase();
  if (!numbers) out = out.replace(/\d+(?:[.,]\d+)*/g, "<num>");
  return out;
}

function normalizeUrl(href) {
  try {
    const u = new URL(href, location.href);
    const remove = [];
    for (const key of u.searchParams.keys()) {
      const lower = key.toLowerCase();
      if (TRACKING_NAMES.has(lower) || TRACKING_PREFIXES.some((p) => lower.startsWith(p))) {
        remove.push(key);
      }
    }
    for (const key of remove) u.searchParams.delete(key);
    const sorted = [...u.searchParams.entries()].sort(([a], [b]) => a.localeCompare(b));
    u.search = "";
    for (const [key, value] of sorted) u.searchParams.append(key, value);
    if (u.pathname.length > 1) u.pathname = u.pathname.replace(/\/+$/, "");
    if (u.hash === "#") u.hash = "";
    return u.toString();
  } catch (_) {
    return href;
  }
}

function structuralHref(href) {
  if (!href) return null;
  try {
    const u = new URL(href, location.href);
    return `${u.origin}${u.pathname.replace(/\/+$/, "") || "/"}`;
  } catch (_) {
    return String(href).split("#")[0].split("?")[0];
  }
}

function implicitRole(el) {
  const explicit = el.getAttribute?.("role");
  if (explicit) return explicit.trim().split(/\s+/)[0].toLowerCase();
  const tag = el.tagName?.toLowerCase();
  if (tag === "a" && el.hasAttribute("href")) return "link";
  if (tag === "button") return "button";
  if (tag === "select") return "combobox";
  if (tag === "textarea") return "textbox";
  if (tag === "form") return "form";
  if (tag === "dialog") return "dialog";
  if (tag === "nav") return "navigation";
  if (tag === "main") return "main";
  if (tag === "aside") return "complementary";
  if (tag === "input") {
    const type = (el.type || "text").toLowerCase();
    if (type === "checkbox") return "checkbox";
    if (type === "radio") return "radio";
    if (["button", "submit", "reset"].includes(type)) return "button";
    return "textbox";
  }
  return null;
}

function accessibleName(el) {
  try {
    return normalizeText(computeAccessibleName(el));
  } catch (_) {
    return normalizeText(
      el.getAttribute?.("aria-label") ||
      el.getAttribute?.("alt") ||
      el.getAttribute?.("title") ||
      el.innerText ||
      ""
    );
  }
}

function scopeFor(el) {
  const scopes = [];
  let node = el?.parentElement;
  while (node && scopes.length < 2) {
    const role = implicitRole(node);
    if (SCOPE_ROLES.has(role)) {
      scopes.push({ role, accessible_name: accessibleName(node) });
    }
    node = node.parentElement;
  }
  return scopes;
}

function semanticLocator(el) {
  if (!el) return null;
  const role = implicitRole(el);
  const locator = {
    role,
    accessible_name: accessibleName(el),
    scope: scopeFor(el),
    href: role === "link" ? structuralHref(el.getAttribute("href")) : null,
    title: normalizeText(el.getAttribute("title")),
    alt: normalizeText(el.getAttribute("alt")),
    placeholder: normalizeText(el.getAttribute("placeholder")),
  };
  return locator;
}

function sameScope(el, scopes) {
  if (!scopes?.length) return true;
  const actual = scopeFor(el);
  return scopes.every((scope, i) =>
    actual[i]?.role === scope.role &&
    (!scope.accessible_name || actual[i]?.accessible_name === scope.accessible_name)
  );
}

function findBySemanticLocator(locator, root = document) {
  if (!locator) return [];
  const candidates = [...root.querySelectorAll("a,button,input,select,textarea,[role],[aria-label]")];
  return candidates.filter((el) => {
    if (locator.role && implicitRole(el) !== locator.role) return false;
    if (locator.accessible_name && accessibleName(el) !== locator.accessible_name) return false;
    if (locator.href && structuralHref(el.getAttribute("href")) !== locator.href) return false;
    return sameScope(el, locator.scope);
  });
}

function triggerKey(actionType, locator) {
  const payload = {
    action_type: actionType,
    role: locator?.role || null,
    accessible_name: locator?.accessible_name || "",
    scope: locator?.scope || [],
    href: locator?.role === "link" ? locator.href : null,
  };
  return JSON.stringify(payload);
}

export {
  accessibleName,
  findBySemanticLocator,
  implicitRole,
  normalizeText,
  normalizeUrl,
  semanticLocator,
  structuralHref,
  triggerKey,
};
