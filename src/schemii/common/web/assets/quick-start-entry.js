/** Load the walkthrough and its two stylesheets only when help is requested. */
function stylesheet(name) {
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = new URL(`./${name}.css`, import.meta.url);
  const ready = new Promise((resolve, reject) => {
    link.onload = resolve;
    link.onerror = reject;
  });
  document.head.append(link);
  return { link, ready };
}

function createLauncher(product, trigger) {
  if (!["schemii", "schemoo", "schemer"].includes(product)) throw new TypeError("Unknown quick start product");
  const menu = trigger.closest("details");
  const focusReturn = menu?.querySelector("summary") || trigger;
  const dialog = document.createElement("dialog");
  dialog.setAttribute("aria-labelledby", "quick-start-title");
  document.body.append(dialog);
  let playback;
  let loading = false;
  let attempt = 0;

  async function load() {
    loading = true;
    dialog.className = "ui-dialog ui-named-action";
    dialog.innerHTML = `<h2 id="quick-start-title">Quick start guide</h2>
      <p role="status">Loading the walkthrough…</p>
      <div class="ui-dialog__actions">
        <button type="button" class="ui-button">Close</button>
        <button type="button" class="ui-button primary" hidden>Try again</button>
      </div>`;
    const [close, retry] = dialog.querySelectorAll("button");
    close.onclick = () => dialog.close();
    retry.onclick = load;
    if (dialog.open) close.focus();

    // Keep cascade order independent of network completion order.
    const styles = [stylesheet("quick-start"), stylesheet(`quick-start-${product}`)];
    // Browsers remember failed module fetches for the life of the document.
    const suffix = attempt ? `?retry=${attempt}` : "";
    let assets;
    try {
      assets = await Promise.all([
        import(`./quick-start.js${suffix}`),
        import(`./quick-start-${product}.js${suffix}`),
        ...styles.map(style => style.ready),
      ]);
    } catch {
      for (const { link } of styles) link.remove();
      attempt += 1;
      dialog.querySelector('[role="status"]').textContent = "Couldn’t load the walkthrough. Check your connection and try again.";
      retry.hidden = false;
      if (dialog.open) retry.focus();
      return;
    } finally {
      loading = false;
    }
    const [{ createQuickStart }, { guide }] = assets;
    playback = createQuickStart(dialog, product, guide);
    if (dialog.open) playback.start();
  }

  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    playback?.stop();
    focusReturn.focus();
  });
  return () => {
    if (dialog.open) return;
    menu?.removeAttribute("open");
    if (!playback && !loading) load();
    dialog.showModal();
    playback?.start();
  };
}

const trigger = document.querySelector("[data-quick-start-product]");
let openGuide;
trigger?.addEventListener("click", () => {
  openGuide ??= createLauncher(trigger.dataset.quickStartProduct, trigger);
  openGuide();
});
