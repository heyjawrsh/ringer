/* Ringside sign-in, shared by the HUD page, a run's Dashboard and the native app.
   Each server start makes a token that every data request carries in a header.
   A browser tab gets it once, by trading the one-time #launch code the CLI
   opens; the native app reads it from ~/.ringer/hud-token-<port> through hud_token. */
(() => {
  "use strict";
  const HEADER = "X-Ringside-Token";
  const STORAGE_KEY = "ringside-session";
  const native = window.ringsideNative;
  const signedOutMessage = native
    ? "Ringside could not sign in to the running HUD. Restart the app; if that does not help, update it."
    : "Signed out of Ringside. Run ./ringer.py hud to open a signed-in tab.";
  let session = null;
  let nativeToken = null;

  function storedSession() {
    try {
      return JSON.parse(sessionStorage.getItem(STORAGE_KEY)) || null;
    } catch (_) {
      return null;
    }
  }
  async function trade(code) {
    const response = await fetch("/api/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
      cache: "no-store",
    });
    if (!response.ok) return null;
    const value = await response.json();
    try {
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify(value));
    } catch (_) {}
    return value;
  }
  async function signIn() {
    session = storedSession();
    const match = /^#launch=([A-Za-z0-9_-]+)$/.exec(location.hash || "");
    if (!match) return;
    // Drop the code from the address bar and history before using it; it works once.
    history.replaceState(null, "", location.pathname + location.search);
    try {
      session = (await trade(match[1])) || session;
    } catch (_) {}
  }
  async function readNativeToken() {
    // A failure (an older HUD, no token file) means no header, which an older HUD accepts.
    try {
      nativeToken = String((await native.hudToken()) || "");
    } catch (_) {
      nativeToken = "";
    }
  }
  const ready = native ? Promise.resolve() : signIn();
  async function tokenHeader() {
    if (native && nativeToken === null) await readNativeToken();
    const token = native ? nativeToken : session?.token;
    return token ? { [HEADER]: token } : {};
  }
  async function sessionFetch(url, options = {}) {
    await ready;
    const send = async () =>
      fetch(url, {
        ...options,
        headers: { ...(options.headers || {}), ...(await tokenHeader()) },
      });
    let response = await send();
    // The HUD makes a new token each start; the app re-reads it once.
    if (response.status === 401 && native) {
      await readNativeToken();
      response = await send();
    }
    return response;
  }
  function artifactPath(href) {
    // Iframes and links cannot send a header, so previews use a key derived from the token.
    if (!session?.artifact_key || !String(href).startsWith("/artifacts/"))
      return href;
    return `/k/${encodeURIComponent(session.artifact_key)}${href}`;
  }
  window.ringsideSession = {
    fetch: sessionFetch,
    ready,
    signedOutMessage,
    artifactPath,
  };
})();
