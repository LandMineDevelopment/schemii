// Keep the local reference links usable even when the standard FastAPI
// documentation assets are blocked, slow or unavailable.
const swagger = location.pathname === "/docs";
const name = swagger ? "Swagger UI" : "ReDoc";
const heading = document.getElementById("viewer-status");
const viewer = document.getElementById("viewer");
document.title = `Schemii · ${name}`;
heading.textContent = `Opening ${name}…`;

function resource(path, stylesheet = false) {
  return new Promise((resolve, reject) => {
    const asset = document.createElement(stylesheet ? "link" : "script");
    const url = `https://cdn.jsdelivr.net/npm/${path}`;
    asset.referrerPolicy = "no-referrer";
    if (stylesheet) {
      asset.rel = "stylesheet";
      asset.href = url;
    } else asset.src = url;
    asset.onload = resolve;
    asset.onerror = reject;
    document.head.append(asset);
  });
}

function ready(error) {
  if (error) {
    viewer.replaceChildren();
    heading.textContent = `${name} couldn’t load`;
    return;
  }
  document.getElementById("reference")?.remove();
  document.getElementById("reference-theme")?.remove();
}

try {
  if (swagger) {
    await Promise.all([
      resource("swagger-ui-dist@5/swagger-ui.css", true),
      resource("swagger-ui-dist@5/swagger-ui-bundle.js"),
    ]);
    const bundle = window.SwaggerUIBundle;
    bundle({
      url: "/openapi.json",
      dom_id: "#viewer",
      oauth2RedirectUrl: new URL("/docs/oauth2-redirect", location.origin).href,
      deepLinking: true,
      showExtensions: true,
      showCommonExtensions: true,
      validatorUrl: null,
      presets: [bundle.presets.apis, bundle.SwaggerUIStandalonePreset],
      onComplete: () => ready(),
    });
  } else {
    await resource("redoc@2/bundles/redoc.standalone.js");
    window.Redoc.init("/openapi.json", {}, viewer, ready);
  }
} catch (error) {
  ready(error);
}
