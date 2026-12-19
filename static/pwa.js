/* Installs the offline shell and handles the "Install app" button.
 * Kept separate from app.js so the map and search code is untouched. */
(function () {
  "use strict";

  if (!("serviceWorker" in navigator)) return;

  let reloading = false;
  // On a first visit no worker controls the page yet; when one takes control
  // that is not an update, so the page must not reload.
  const hadController = !!navigator.serviceWorker.controller;

  // Reload once when a new service worker takes over, so the viewer gets the
  // new version without a manual refresh. The flag stops a reload loop.
  navigator.serviceWorker.addEventListener("controllerchange", function () {
    if (!hadController || reloading) return;
    reloading = true;
    window.location.reload();
  });

  window.addEventListener("load", function () {
    navigator.serviceWorker.register("/service-worker.js").then(function (registration) {
      registration.addEventListener("updatefound", function () {
        const worker = registration.installing;
        if (!worker) return;
        worker.addEventListener("statechange", function () {
          // A worker is waiting only when an older version was already in control.
          if (worker.state === "installed" && navigator.serviceWorker.controller) {
            showUpdateBanner(worker);
          }
        });
      });
    }).catch(function () { /* offline support is an enhancement, never a requirement */ });
  });

  // Install button: only offered when the browser says the app can be installed.
  let deferredPrompt = null;
  const installButton = document.getElementById("install-app");

  window.addEventListener("beforeinstallprompt", function (event) {
    event.preventDefault();
    deferredPrompt = event;
    if (installButton) installButton.hidden = false;
  });

  if (installButton) {
    installButton.addEventListener("click", function () {
      if (!deferredPrompt) return;
      deferredPrompt.prompt();
      deferredPrompt.userChoice.finally(function () {
        deferredPrompt = null;
        installButton.hidden = true;
      });
    });
  }

  window.addEventListener("appinstalled", function () {
    if (installButton) installButton.hidden = true;
  });

  function showUpdateBanner(worker) {
    if (document.querySelector(".update-banner")) return;

    const banner = document.createElement("div");
    banner.className = "update-banner";
    banner.setAttribute("role", "status");

    const text = document.createElement("span");
    text.textContent = "A newer version is ready.";

    const refresh = document.createElement("button");
    refresh.type = "button";
    refresh.className = "btn-update";
    refresh.textContent = "Update";
    refresh.addEventListener("click", function () {
      worker.postMessage("SKIP_WAITING");
    });

    const dismiss = document.createElement("button");
    dismiss.type = "button";
    dismiss.className = "btn-dismiss";
    dismiss.setAttribute("aria-label", "Dismiss update message");
    dismiss.textContent = "×";
    dismiss.addEventListener("click", function () { banner.remove(); });

    banner.append(text, refresh, dismiss);
    document.body.appendChild(banner);
  }
})();
