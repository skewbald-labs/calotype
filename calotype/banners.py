"""Hiding cookie and consent banners before a capture (``hide_cookie_banners``).

Hiding only: nothing is clicked, so no consent is given or refused for anyone, and the page
keeps whatever state it has with the question unanswered. Two parts:

- ``INIT_JS`` runs in every frame before the page's own scripts. It adds a style sheet that hides
  the containers of common consent tools, so one that appears late is never drawn. The sheet is a
  constructed one (``adoptedStyleSheets``), which a page's Content-Security-Policy does not block.
- ``HIDE_JS`` runs in the page just before the screenshot. It hides those containers again, inline
  (a page can replace its adopted sheets), then looks for a banner no list knows: an element laid
  over the page (fixed, sticky, a dialog, or absolute on a high layer), or one the site itself names
  a cookie banner, whose own short text speaks of cookies or consent and which holds a button that
  answers it. The site's header and menus are left alone. Then it hides the dimmed layer
  behind it and gives the page its scrolling back. It returns how many banners it hid.

What it leaves alone: a banner in the normal flow of the page with no telling name, one inside a
closed shadow root, sign-in walls, newsletter pop-ups and age checks.
"""

from __future__ import annotations

import json

# The containers of common consent tools, from the markup those tools put in a page.
SELECTORS: tuple[str, ...] = (
    "#onetrust-consent-sdk", "#onetrust-banner-sdk", ".onetrust-pc-dark-filter",  # OneTrust
    "#CybotCookiebotDialog", "#CybotCookiebotDialogBodyUnderlay",  # Cookiebot
    "#usercentrics-root", "#usercentrics-cmp-ui", "#uc-banner-modal",  # Usercentrics
    "#didomi-host", "#didomi-popup",  # Didomi
    "#truste-consent-track", ".truste_overlay", ".truste_box_overlay", "#consent_blackbar",  # TrustArc
    ".qc-cmp2-container", "#qc-cmp2-container",  # Quantcast, InMobi
    "[id^='sp_message_container']",  # Sourcepoint
    ".fc-consent-root",  # Google's Funding Choices
    ".cky-consent-container", ".cky-overlay", ".cky-modal",  # CookieYes
    "#cookie-law-info-bar", ".cli-modal-backdrop",  # CookieYes for WordPress, older
    "#cmplz-cookiebanner-container", ".cmplz-cookiebanner",  # Complianz
    "#BorlabsCookieBox", "#BorlabsCookieWidget",  # Borlabs
    "#iubenda-cs-banner", ".iubenda-cs-container", "tb-banner-wrapper",  # iubenda (the last in a closed shadow root)
    ".osano-cm-window", ".osano-cm-dialog",  # Osano
    ".cc-window.cc-banner", ".cc-window.cc-floating", ".cc-revoke",  # Cookie Consent (Insites)
    "#cc-main", "#cc--main",  # vanilla-cookieconsent
    "#termly-code-snippet-support", ".t-consentPrompt",  # Termly
    "#axeptio_overlay", "#axeptio_main_button",  # Axeptio
    "#tarteaucitronRoot",  # tarteaucitron
    "#klaro .cookie-notice", "#klaro .cookie-modal",  # Klaro
    "#cookiescript_injected", "#cookiescript_injected_wrapper",  # CookieScript
    "#ccc", "#ccc-overlay",  # Civic Cookie Control
    "#cookiefirst-root", ".cookiefirst-root",  # CookieFirst
    "#cmpbox", "#cmpbox2", "#cmpwrapper",  # consentmanager
    ".cookiehub-wrapper", ".ch2-container",  # CookieHub
    "#moove_gdpr_cookie_info_bar",  # Moove
    "#cookie-notice.cookie-notice-visible", "#cookie-notice[role='dialog']",  # Cookie Notice (WordPress)
    "#shopify-pc__banner", "#shopify-pc__prefs",  # Shopify
    "#hs-eu-cookie-confirmation", "#hs-banner-parent",  # HubSpot
    "#transcend-consent-manager", "#transcend-shadow-root",  # Transcend
    "#ketch-consent-banner", "#lanyard_root .ketch-banner",  # Ketch
    ".evidon-banner", "#_evidon_banner",  # Evidon
    "#gdpr-cookie-message", "#eu-cookie-law",
    ".eupopup-container", "#sliding-popup.sliding-popup-bottom", "#sliding-popup.sliding-popup-top",  # Drupal
    "[aria-label='cookieconsent']",
)

_SHEET = ",".join(SELECTORS) + "{display:none!important}"

INIT_JS = """(() => {
  try {
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(%s);
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
  } catch (e) {}
})();""" % json.dumps(_SHEET)

# How long a page gets, once it has loaded, for a banner to appear: many are put in by a script a
# moment after load. The wait ends with the first one hidden, so only a page without one spends it all.
SETTLE_S = 2.0

HIDE_JS = """async ({selectors, settle}) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const TOPIC = /cookie|\\bgdpr\\b|\\bccpa\\b|\\bconsent\\b|dsgvo|datenschutz|einwillig|privacidad|consentement|privacyverklaring|\\u043a\\u0443\\u043a\\u0438|\\u30af\\u30c3\\u30ad\\u30fc|\\ucfe0\\ud0a4/i;
  const ANSWER = new RegExp("^\\\\W*(" + [
    "accept", "agree", "allow", "i agree", "i accept", "i understand", "understood", "ok", "okay", "got it", "yes",
    "reject", "decline", "deny", "refuse", "necessary", "only necessary", "essential", "continue", "dismiss", "close", "confirm",
    "manage", "customi[sz]e", "cookie settings", "that's fine", "sounds good",
    "akzeptieren", "alle", "zustimmen", "ablehnen", "einverstanden", "verstanden", "nur",
    "accepter", "tout", "refuser", "continuer", "j.accepte", "d.accord",
    "aceptar", "acepto", "rechazar", "permitir", "de acuerdo", "aceitar", "aceito", "concordo", "rejeitar",
    "accett", "rifiuta", "ho capito", "accepteren", "akkoord", "weigeren", "alles", "akceptuj", "zgadzam", "odrzu",
    "godk", "acceptera", "avvis", "hyv\\u00e4ksy",
    "\\u043f\\u0440\\u0438\\u043d\\u044f\\u0442\\u044c", "\\u0441\\u043e\\u0433\\u043b\\u0430\\u0441", "\\u0445\\u043e\\u0440\\u043e\\u0448\\u043e", "\\u043f\\u043e\\u043d\\u044f\\u0442\\u043d\\u043e",
    "\\u540c\\u610f", "\\u63a5\\u53d7", "\\u627f\\u8afe", "\\u540c\\u610f\\u3059\\u308b", "\\u8a31\\u53ef", "\\ub3d9\\uc758", "\\ud655\\uc778"
  ].join("|") + ")", "i");
  const FRAME = /consent|cookie|privacy-?mgmt|trustarc|truste|sp_message|onetrust|\\bcmp\\b/i;
  // A name a site gives its own banner: enough, with the text and the button, for one in the page's flow.
  const NAMED = /(cookie|consent|gdpr)[-_]*(banner|notice|bar|message|popup|pop-up|modal|dialog|consent|overlay|disclaimer|prompt)/i;
  const MAX_TEXT = 4000;
  const MAX_LINKS = 25;
  const hidden = new Set();
  const hide = el => { el.style.setProperty("display", "none", "important"); hidden.add(el); };
  const shown = el => { const r = el.getBoundingClientRect(); return r.width > 1 && r.height > 1; };
  // Every element of the page and of its open shadow roots.
  const all = function* (root) {
    for (const el of root.querySelectorAll("*")) { yield el; if (el.shadowRoot) yield* all(el.shadowRoot); }
  };
  const text = el => {
    let t = el.innerText || "";
    if (el.shadowRoot) t += " " + [...el.shadowRoot.children].map(c => c.innerText || "").join(" ");
    return t.trim();
  };
  const listed = () => {
    let n = 0;
    for (const s of selectors) {
      let found = [];
      try { found = document.querySelectorAll(s); } catch (e) {}
      // Already display:none from the sheet, so its size says nothing: counted if it has content.
      for (const el of found) if (!hidden.has(el)) { if (el.childElementCount || el.shadowRoot) n++; hide(el); }
    }
    return n;
  };
  const over = (el, cs) => {
    if (cs.position === "fixed" || cs.position === "sticky") return true;
    if (el.tagName === "DIALOG" && el.open) return true;
    return cs.position === "absolute" && parseInt(cs.zIndex, 10) >= 100;
  };
  const named = el => NAMED.test(el.id + " " + (el.getAttribute("class") || ""));
  // The site's own header or menu can speak of cookies too (a shop that sells them, a consent tool's own site).
  const furniture = el =>
    /^(HEADER|NAV|MAIN|ARTICLE)$/.test(el.tagName) || el.querySelector("nav, main, article, [role=navigation]") ||
    el.querySelectorAll("a").length > MAX_LINKS;
  const answers = el => {
    const inside = [...all(el), ...(el.shadowRoot ? all(el.shadowRoot) : [])];
    return inside.some(b => {
      if (!/^(BUTTON|A|INPUT)$/.test(b.tagName) && b.getAttribute("role") !== "button") return false;
      const label = (b.innerText || b.value || b.getAttribute("aria-label") || "").trim();
      return label.length <= 60 && ANSWER.test(label);
    });
  };
  const unlisted = () => {
    let n = 0;
    for (const el of [...all(document)]) {
      if (el === document.body || el === document.documentElement) continue;
      if ([...hidden].some(h => h.contains(el))) continue;
      const cs = getComputedStyle(el);
      if (cs.display === "none" || cs.visibility === "hidden" || !shown(el)) continue;
      if (!over(el, cs) && !named(el)) continue;
      if (el.tagName === "IFRAME") {
        if (FRAME.test([el.id, el.name, el.title, el.className, el.src].join(" "))) { hide(el); n++; }
        continue;
      }
      const t = text(el);
      if (!t) {
        const f = el.querySelector("iframe");
        if (f && shown(f) && FRAME.test([f.id, f.name, f.title, f.className, f.src].join(" "))) { hide(el); n++; }
        continue;
      }
      if (t.length > MAX_TEXT || !TOPIC.test(t)) continue;
      if (furniture(el) || !answers(el)) continue;
      hide(el); n++;
    }
    return n;
  };
  const end = performance.now() + settle;
  let count = listed() + unlisted();
  while (!count && performance.now() < end) { await sleep(250); count = listed() + unlisted(); }
  if (count) {
    // The dimmed layer behind the banner: an empty element over the whole screen.
    for (const el of document.querySelectorAll("body *")) {
      const cs = getComputedStyle(el);
      if (cs.position !== "fixed" || cs.display === "none") continue;
      const r = el.getBoundingClientRect();
      if (r.width < innerWidth * 0.95 || r.height < innerHeight * 0.95) continue;
      if ((el.innerText || "").trim() || el.querySelector("img, video, canvas, svg, iframe, picture")) continue;
      if (cs.backgroundImage !== "none" || el.matches("img, video, canvas, svg, iframe, picture")) continue;
      const alpha = /rgba\\(.*,\\s*([\\d.]+)\\)/.exec(cs.backgroundColor);
      const clear = (alpha && +alpha[1] < 1) || +cs.opacity < 1;
      if (clear) hide(el);
    }
    // Consent tools stop the page behind them from scrolling.
    for (const el of [document.documentElement, document.body]) {
      if (!el) continue;
      const cs = getComputedStyle(el);
      if (cs.overflowY === "hidden") el.style.setProperty("overflow", "visible", "important");
      if (cs.position === "fixed") el.style.setProperty("position", "static", "important");
    }
  }
  return count;
}"""


def hide_args(settle_s: float = SETTLE_S) -> dict:
    """The argument ``HIDE_JS`` takes."""
    return {"selectors": list(SELECTORS), "settle": int(max(0.0, settle_s) * 1000)}
