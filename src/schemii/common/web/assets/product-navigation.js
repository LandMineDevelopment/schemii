import { canAccessProduct, currentAccount, landingPath, signOut } from "./accounts-session.js";
import { element } from "./dom.js";
import { loginUrl } from "./login-return.js";
import { createIconElement, installDetailsMenu, withLoadingControl } from "./ui.js";

const PRODUCTS = Object.freeze([
  { id: "schemii", name: "Schemii", description: "Schema design", href: "/" },
  { id: "schemoo", name: "Schemoo", description: "Semantic models", href: "/schemoo" },
  { id: "schemer", name: "Schemer", description: "Analytics dashboards", href: "/schemer" },
]);

function destination(icon, href, name, description, current) {
  const copy = element("span", {}, [element("strong", { text: name })]);
  if (description) copy.append(element("small", { text: description }));
  const link = element("a", {
    className: "ui-product-navigation__item",
    attrs: { href, "aria-current": current ? "page" : null },
  }, [createIconElement(icon), copy]);
  if (current) link.append(createIconElement("check"));
  return link;
}

function accountActions(account, activeProduct, beforeSignOut) {
  const user = account.user.display_name || account.user.username;
  const name = activeProduct ? user : "Account";
  const description = activeProduct ? "Account settings" : user;
  const profile = destination("account", "/account", name, description, location.pathname === "/account");
  profile.setAttribute("aria-label", name);
  profile.setAttribute("aria-description", description);
  const group = element("div", { className: "ui-product-navigation__account" }, [profile]);
  if (account.is_admin) {
    group.append(destination("administration", "/admin", "Administration", null, location.pathname === "/admin"));
  }

  const error = element("p", { attrs: { role: "alert" } });
  const label = element("span", { text: "Sign out" });
  const logout = element("button", { type: "button" }, [createIconElement("sign-out"), label]);
  logout.onclick = async event => {
    // Keep the menu open so a failed sign-out is visible and recoverable.
    event.preventDefault();
    if (beforeSignOut && !await beforeSignOut()) {
      logout.closest("details")?.querySelector("summary")?.focus();
      return;
    }
    error.textContent = "";
    label.textContent = "Signing out…";
    try {
      await withLoadingControl(logout, { loadingLabel: null }, signOut);
    } catch {
      error.textContent = "Couldn’t sign out. Check your connection and try again.";
      label.textContent = "Sign out";
      if (logout === document.activeElement) error.scrollIntoView({ block: "nearest" });
    }
  };
  group.append(logout, error);
  return group;
}

async function populate(surface, activeProduct, providedAccount, beforeSignOut) {
  let account;
  try {
    account = providedAccount ?? await currentAccount();
  } catch (error) {
    if (!surface.isConnected) return;
    if (error.status === 401) return location.replace(loginUrl());
    const reload = element("button", { type: "button" }, [createIconElement("refresh"), "Reload page"]);
    reload.onclick = () => location.reload();
    surface.replaceChildren(element("p", { text: "Couldn’t load your applications.", attrs: { role: "alert" } }), reload);
    return;
  }
  if (!surface.isConnected) return;
  if (activeProduct && !canAccessProduct(account, activeProduct)) return location.replace(landingPath(account));

  const products = PRODUCTS.filter(product => canAccessProduct(account, product.id));
  surface.replaceChildren();
  if (products.length) {
    surface.append(element("span", { className: "ui-eyebrow", text: "Applications" }));
    for (const { id, href, name, description } of products) {
      surface.append(destination(id, href, name, description, id === activeProduct));
    }
  }
  surface.append(accountActions(account, activeProduct, beforeSignOut));
}

export function installProductNavigation(host, { activeProduct = null, account = null, beforeSignOut } = {}) {
  if (!(host instanceof HTMLElement)) throw new TypeError("A product navigation host is required");
  if (activeProduct !== null && !PRODUCTS.some(product => product.id === activeProduct)) {
    throw new TypeError(`Unknown active product: ${activeProduct}`);
  }
  if (activeProduct === null && !account) throw new TypeError("An account is required outside a product");

  const trigger = element("summary", {
    className: "ui-icon-button",
    title: "Switch application",
    attrs: { "aria-label": "Apps — Switch application" },
  }, [createIconElement("applications"), element("span", { text: "Apps" })]);
  const surface = element("nav", {
    className: "ui-menu__surface ui-product-navigation__surface",
    attrs: { "aria-label": "Schemii applications" },
  }, [element("p", { text: "Loading applications…", attrs: { role: "status" } })]);
  const menu = element("details", { className: "ui-menu ui-product-navigation" }, [trigger, surface]);
  const previous = host.querySelector(".ui-product-navigation");
  if (previous) installDetailsMenu(previous).destroy();
  host.replaceChildren(menu);
  installDetailsMenu(menu);
  void populate(surface, activeProduct, account, beforeSignOut);
  return menu;
}
