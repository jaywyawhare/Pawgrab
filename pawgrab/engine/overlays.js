({ mode, strict, keep, budget }) => {
    const until = performance.now() + budget;
    const MARK = "data-overlay-removed";
    const MAX_ELEMENTS = 30000;
    const VENDORS = [
        ["#onetrust-consent-sdk, #onetrust-banner-sdk", "#onetrust-reject-all-handler, .ot-pc-refuse-all-handler, .onetrust-close-btn-handler.banner-close-button"],
        ["#CybotCookiebotDialog", "#CybotCookiebotDialogBodyButtonDecline, #CybotCookiebotDialogBodyLevelButtonLevelOptinDeclineAll"],
        ["#CybotCookiebotDialogBodyUnderlay", null],
        ["#didomi-host, #didomi-popup, #didomi-notice", "#didomi-notice-disagree-button, .didomi-continue-without-agreeing"],
        ["#usercentrics-root, #usercentrics-cmp-ui, #uc-banner-modal", "[data-testid=uc-deny-all-button], #uc-btn-deny-banner, #deny"],
        [".qc-cmp2-container, #qc-cmp2-container", null],
        [".cky-consent-container, .cky-overlay", ".cky-btn-reject"],
        ["#cookie-law-info-bar, .cli-modal", "#cookie_action_close_header_reject, [data-cli_action=reject]"],
        [".cmplz-cookiebanner", ".cmplz-deny"],
        ["#BorlabsCookieBox, #BorlabsCookieWidget", "._brlbs-refuse-btn a, ._brlbs-refuse, .brlbs-btn-accept-only-essential"],
        [".osano-cm-window, .osano-cm-dialog", ".osano-cm-denyAll, .osano-cm-deny"],
        [".cc-window:has(.cc-btn), .cc-banner:has(.cc-btn)", ".cc-deny"],
        ["#iubenda-cs-banner", ".iubenda-cs-reject-btn"],
        ["#tarteaucitronRoot, #tarteaucitronAlertBig", "#tarteaucitronAllDenied2, .tarteaucitronDeny"],
        ["#termly-code-snippet-support", "[data-tid=banner-decline]"],
        ["#cookiescript_injected, #cookiescript_injected_wrapper", "#cookiescript_reject"],
        ["#moove_gdpr_cookie_info_bar", ".moove-gdpr-infobar-reject-btn"],
        ["#shopify-pc__banner, #shopify-pc__prefs", "#shopify-pc__banner__btn-decline"],
        [".fc-consent-root, .fc-dialog-container", ".fc-cta-do-not-consent"],
        ["#hs-eu-cookie-confirmation, #hs-banner-parent", "#hs-eu-decline-button"],
        ["#sp-cc", "#sp-cc-rejectall-link"],
        ["#axeptio_overlay", "#axeptio_btn_dismiss"],
        ["#coiOverlay, #coi-banner-wrapper", ".coi-banner__decline, .coi-banner__lastpage"],
        ["#truste-consent-track, .truste_overlay, .truste_box_overlay", "#truste-consent-required"],
        [".klaro .cookie-notice, .klaro .cookie-modal", ".cn-decline"],
        ["#ccc:has(#ccc-notify, #ccc-content, #ccc-module)", "#ccc-reject-settings, #ccc-notify-reject"],
        ["#cc-main:has(.cm, .pm)", "[data-role=necessary]"],
    ];
    const CONSENT = /cookie|consent|privacy (choice|preference|setting)|your privacy|tracking technolog|do not sell|gdpr|rgpd|datenschutz|einwilligung|consentement|traceurs|vie privée|privacidad|クッキー|隐私|隱私|файлы? cookie/i;
    const AGREE = /accept|agree|allow|consent|got it|\bok(ay)?\b|understand|prefer|setting|manage|reject|decline|akzept|zustimm|einverstanden|accepter|autoriser|refuser|acept|rechaz|accett|rifiut|aceitar|akkoord|accepteer|toestaan|godkänn|accepter|tillad|godta|zgadzam|akceptuj|souhlas|同意|принять/i;
    const SETTINGS = /prefer|setting|manage/i;
    const PAY = /\b(subscribe|subscription|pay|purchase|ad-free|without ads|s'abonner|abonnez|abonnieren|werbefrei|suscr[ií]b\w*|abbona\w*|assine|pur-abo)\b|\bpur\b.*\babo\b/i;
    const WALL = /\b(log|sign) ?in (or|to|for)\b|\b(log|sign) ?in\b.{0,40}\b(continue|read|view|access|see|unlock)\b|\bcreate (a |an |your )?(free )?account\b|\bregister to\b|\bsubscribe (now )?to (read|continue|keep|unlock|access|view)|\balready a (subscriber|member)\b|\b(subscribers?|members?)[- ]only\b|\bfree articles?\b|\bverify (your age|you are)\b|\bare you (over|at least|of legal)\b|\bconfirm your age\b|\blegal (drinking|smoking) age\b|\b(18|21)\+|\banmelden,? um\b|\bconnectez-vous\b|\binicia sesión\b/i;
    const WALL_NAME = /paywall|regwall|loginwall|login-?(modal|wall|form|dialog)|signin|age-?(gate|verif)|captcha|challenge|turnstile/i;
    const PROMO = /newsletter|mailing list|email list|subscribe (to|for)|sign up (for|to|and)|join (our|the) (list|community|club)|enter your e-?mail|exclusive (offers?|deals?|content|updates)|\b(get|take|save|unlock|enjoy|claim|extra)\b.{0,30}\d+ ?% (off|discount)|special offer|download (our|the) app|(open|better|continue) in (the |our )?app|(enable|allow|turn on) (push )?notifications|send you notifications|take (our|a) (quick |short )?survey|e-?mail-?adresse|infolettre|bolet[ií]n|disable your ad ?blocker/i;
    const SHOP = /add to (cart|bag|basket)|buy now|checkout|in den warenkorb/i;
    const POPUP_NAME = /modal|pop-?up|lightbox|interstitial|overlay|dialog|newsletter|promo/i;
    const CONSENT_NAME = /cookie|consent|gdpr|ccpa|privacy/i;
    const CONSENT_FRAME = /consent|cookie|privacy|cmp|sp_message|trustarc|truste|didomi|gdpr/i;
    const BACKDROP_NAME = /backdrop|overlay|mask|modal|scrim|fade|dimmer|curtain|pop-?up/i;
    const CONTENT = "main, [role=main], article";
    const DECLINE = new RegExp("^(" + [
        "(i )?(reject|decline|deny|refuse|disagree)( to)?( all| everything)?( (additional|optional|unnecessary|non-?essential|non-?necessary|analytics|tracking|other))?( cookies?)?( (and|&) (close|continue))?",
        "(i )?(do not|don.t) (accept|agree|consent|allow)( cookies)?", "no,? thank(s| you)", "opt[- ]?out",
        "(only )?(accept|allow|use|keep|continue with)?( the)?( only)?( strictly)? ?(necessary|essential|required|functional)( cookies?)?( only)?",
        "continue without (accepting|agreeing|consent(ing)?)( cookies)?",
        "(alle|alles)?( cookies)? ?(ablehnen|verweigern)", "nur (technisch )?(notwendige|erforderliche|essenzielle|nötige)( cookies)?( akzeptieren| verwenden| zulassen| erlauben)?", "(weiter )?ohne einwilligung( fortfahren)?",
        "(tout|tous) refuser", "(je )?refuser?( tout| tous)?( les cookies)?", "continuer sans accepter", "non,? merci",
        "rechazar( todo| todas| todas las cookies| cookies| opcionales)?", "(aceptar )?s[oó]lo (las )?(cookies )?(necesarias|esenciales)", "continuar sin aceptar",
        "rifiuta( tutto| tutti| tutti i cookie)?", "continua senza accettare", "(accetta )?solo (i )?(cookie )?necessari",
        "(rejeitar|recusar)( tudo| todos| todos os cookies| cookies)?",
        "(alles |alle cookies )?(weigeren|afwijzen)", "weiger( alles| alle cookies)?", "alleen (noodzakelijke|functionele)( cookies)?( accepteren)?",
        "odrzu[ćc]( wszystkie| wszystko)?", "(neka|avvisa|avvis|afvis|hylkää|hylkaa)( alla| alle| kaikki)?", "(endast|kun|bare) (nödvändiga|nødvendige)( cookies)?", "odmítnout( vše)?",
        "(すべて)?拒否(する)?", "(全部)?拒[绝絕]", "отклонить( все)?", "(tümünü )?reddet", "(모두 )?거부",
    ].join("|") + ")$", "i");
    const CLOSE_TEXT = /^([×✕✖✗⨯xX]|close|dismiss|no,? thank(s| you)|not now|maybe later|not interested|skip|close (this )?(window|dialog|modal|popup|ad)|continue to (the )?(site|website)|schlie(ß|ss)en|fermer|cerrar|chiudi|fechar|sluiten|non,? merci)$/i;
    const CLOSE_LABEL = /^(close|dismiss|schlie(ß|ss)en|fermer|cerrar|chiudi|fechar|sluiten)\b/i;
    const CLOSE_NAME = /(^|[-_ ])(close|dismiss)([-_ ]|$)|closebtn|btnclose|closebutton/i;

    const state = (globalThis.__overlayState ||= { clicked: new WeakSet(), roots: new Set(), acted: false });
    const tidy = (text) => (text || "").replace(/\s+/g, " ").trim();
    const nameOf = (el) => `${el.id || ""} ${el.getAttribute("class") || ""}`;
    const area = { width: innerWidth, height: innerHeight };
    const visible = (el) => {
        const box = el.getBoundingClientRect();
        return box.width > 0 && box.height > 0 && el.checkVisibility({ opacityProperty: true, visibilityProperty: true });
    };
    const holds = (el, selector) => el.matches(selector) || el.querySelector(selector) !== null;

    const elements = [];
    const roots = [document];
    for (let i = 0; i < roots.length && elements.length < MAX_ELEMENTS; i++) {
        for (const el of roots[i].querySelectorAll("*")) {
            if (elements.length >= MAX_ELEMENTS) break;
            elements.push(el);
            if (el.shadowRoot) roots.push(el.shadowRoot);
        }
    }
    const findAll = (selector) => roots.flatMap((root) => [...root.querySelectorAll(selector)]);
    const inside = (el) => {
        const found = [...el.querySelectorAll("*")];
        for (const node of [el, ...found]) if (node.shadowRoot) found.push(...inside(node.shadowRoot));
        return found;
    };
    const textOf = (el, own = el.innerText) => tidy([own, ...[el, ...el.querySelectorAll("*")].filter((n) => n.shadowRoot).map((n) => [...n.shadowRoot.children].map((c) => (c.matches("style, script") ? "" : c.innerText)).join(" "))].join(" "));

    const staysOnPage = (el) => {
        if (el.disabled) return false;
        if (el.form && (el.type === "submit" || el.type === "image")) return false;
        const link = el.closest("a[href]");
        const href = link ? link.getAttribute("href").trim() : "";
        return !link || href === "" || href.startsWith("#") || /^javascript:/i.test(href);
    };
    const buttons = (el) => inside(el).filter((n) => n.matches("button, a, [role=button], input[type=button], input[type=submit], [onclick], [tabindex], span, div, i, svg") && visible(n));
    const labelOf = (el) => tidy(el.innerText || el.value || "").replace(/[\s›»→.!]+$/, "");
    const controls = (el) => buttons(el).filter((n) => n.matches("button, a, [role=button], input, [onclick], [tabindex]"));
    const findDecline = (el) => controls(el).find((n) => {
        const label = labelOf(n) || tidy(n.getAttribute("aria-label") || n.getAttribute("title"));
        return label.length < 60 && DECLINE.test(label) && staysOnPage(n);
    });
    const findClose = (el) => {
        const options = buttons(el).filter((n) => n.click && staysOnPage(n));
        return options.find((n) => CLOSE_LABEL.test(tidy(n.getAttribute("aria-label") || n.getAttribute("title"))))
            || options.find((n) => CLOSE_TEXT.test(labelOf(n)))
            || options.find((n) => CLOSE_NAME.test(nameOf(n)) && labelOf(n).length < 20);
    };

    if (mode === "frame") {
        const text = document.body ? textOf(document.body) : "";
        if (!CONSENT.test(text) || text.length > 8000) return "none";
        const decline = findDecline(document.body);
        if (decline && !state.clicked.has(decline)) {
            state.clicked.add(decline);
            decline.click();
            return "declined";
        }
        return !decline && PAY.test(text) ? "wall" : "none";
    }
    if (mode === "remove") {
        for (const el of findAll(`[${MARK}]`)) el.remove();
        for (const el of state.roots) if (el.isConnected && !visible(el)) el.remove();
        return null;
    }

    let acted = 0;
    const walls = [];
    const wanted = keep.flatMap((selector) => {
        try { return findAll(selector); } catch (e) { return []; }
    });
    const isWanted = (el) => wanted.some((w) => el.contains(w) || w.contains(el));
    const hiding = [];
    const hide = (el) => {
        el.setAttribute(MARK, "");
        hiding.push(el);
        acted++;
    };
    const applyHiding = () => {
        for (const el of hiding.splice(0)) {
            if (el.matches("dialog[open]")) try { el.close(); } catch (e) {}
            el.style.setProperty("display", "none", "important");
        }
    };
    const clear = (el, button) => {
        state.roots.add(el);
        if (button && !state.clicked.has(button) && !state.clicked.has(el)) {
            state.clicked.add(button);
            state.clicked.add(el);
            acted++;
            try { button.click(); return; } catch (e) {}
        }
        hide(el);
    };
    const isWall = (el, text) => el.querySelector("input[type=password]") !== null || WALL_NAME.test(nameOf(el)) || WALL.test(text)
        || el.querySelector("iframe[src*=captcha], iframe[src*='challenges.cloudflare.com']") !== null;

    for (const [root, button] of VENDORS) {
        for (const el of findAll(root)) {
            if (el.closest(`[${MARK}]`) || isWanted(el) || holds(el, CONTENT)) continue;
            state.roots.add(el);
            const decline = (button && inside(el).find((n) => n.matches(button) && visible(n) && staysOnPage(n))) || findDecline(el);
            const shown = visible(el) || inside(el).some((n) => n.matches("button, [role=button], a") && visible(n));
            if (!shown) continue;
            if (!decline && PAY.test(textOf(el))) walls.push(el);
            else clear(el, decline);
        }
    }

    const handled = (el) => walls.some((w) => w.contains(el));
    applyHiding();
    const pageLength = document.body ? document.body.innerText.length : 0;
    const classify = (el, style) => {
        const dialog = el.matches("dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]");
        const name = nameOf(el);
        const pinned = style.position === "fixed" || dialog || (style.position === "absolute" && parseInt(style.zIndex) >= 10 && (POPUP_NAME.test(name) || CONSENT_NAME.test(name)));
        const bar = !pinned && (style.position === "sticky" || CONSENT_NAME.test(name));
        if (!pinned && !bar) return null;
        if (!visible(el) || el.matches("header, nav, body") || holds(el, `${CONTENT}, nav, [role=navigation]`)) return null;
        if (!pinned && el.closest(CONTENT)) return null;
        const frame = [...el.querySelectorAll("iframe")].concat(el.matches("iframe") ? [el] : []).find((f) => CONSENT_FRAME.test(`${f.id} ${f.name} ${f.title} ${f.src}`));
        const own = el.innerText || "";
        const text = textOf(el, own);
        const box = el.getBoundingClientRect();
        const rest = pageLength - (el.getRootNode() === document ? own.length : 0);
        const covers = box.width >= area.width * 0.9 && box.height >= area.height * 0.9;
        const isPage = !dialog && text.length > 0 && rest < 50 && (text.length > 600 || el.querySelector("h1") !== null || (covers && !(parseInt(style.zIndex) >= 1)));
        if (isPage) return CONSENT.test(text) ? "page" : null;
        if (frame && pinned && text.length < 300) return frame.hasAttribute("data-consent-wall") ? "wall" : "consent";
        if (bar && text.length < 40) return null;
        const answers = (n) => staysOnPage(n) && AGREE.test(labelOf(n)) && !SETTINGS.test(labelOf(n));
        const consent = CONSENT.test(text) && AGREE.test(text) && !SHOP.test(text) && text.length < (pinned ? 6000 : 1500)
            && (controls(el).some(pinned ? staysOnPage : answers) || (pinned && findClose(el)));
        if (consent) return !findDecline(el) && (PAY.test(text) || WALL.test(text)) ? "wall" : "consent";
        if (!pinned) return null;
        const central = box.left <= area.width / 2 && box.right >= area.width / 2 && box.top <= area.height * 0.6 && box.bottom >= area.height * 0.4;
        const modal = central && (dialog || POPUP_NAME.test(name) || (covers && parseInt(style.zIndex) >= 100));
        if (modal && isWall(el, text)) return "wall";
        if (SHOP.test(text) || text.length > 4000) return null;
        if (el.querySelector("h1") && document.querySelectorAll("h1").length < 2 && text.length > 600) return null;
        if (PROMO.test(text) && text.length < 1500) return "promo";
        if (strict || !modal || el.querySelector("video, canvas")) return null;
        if (rest < 50 || (text.length > 600 && text.length > rest)) return null;
        return text.length > 0 || el.querySelector("img, iframe") ? "popup" : null;
    };

    let done = null;
    for (const el of elements) {
        if (performance.now() > until) break;
        if (!el.isConnected || el.closest("svg") || done?.contains(el) || el.closest(`[${MARK}]`) || handled(el) || isWanted(el)) continue;
        const kind = classify(el, getComputedStyle(el));
        if (!kind) continue;
        if (kind === "page") {
            const decline = findDecline(el);
            if (decline && !state.clicked.has(decline)) {
                state.clicked.add(decline);
                acted++;
                decline.click();
            }
            continue;
        }
        done = el;
        if (kind === "wall") walls.push(el);
        else clear(el, kind === "consent" ? findDecline(el) : findClose(el));
    }
    applyHiding();
    state.acted ||= acted > 0;

    if (state.acted && !walls.length && document.body) {
        for (const el of elements) {
            if (performance.now() > until) break;
            if (!el.isConnected || el.closest(`[${MARK}]`) || isWanted(el)) continue;
            const style = getComputedStyle(el);
            if (style.position !== "fixed" || !visible(el) || tidy(el.innerText) || el.querySelector("img, video, canvas, iframe, input, svg") || el.matches("img, video, canvas, iframe")) continue;
            const box = el.getBoundingClientRect();
            if (box.width < area.width * 0.9 || box.height < area.height * 0.9) continue;
            const alpha = style.backgroundColor.match(/^rgba\(.*,\s*([\d.]+)\)$/);
            if (BACKDROP_NAME.test(nameOf(el)) || (parseInt(style.zIndex) >= 1 && alpha && parseFloat(alpha[1]) > 0)) hide(el);
        }
        for (const el of [document.documentElement, document.body]) {
            const style = getComputedStyle(el);
            if (/hidden|clip/.test(`${style.overflow} ${style.overflowY}`)) el.style.setProperty("overflow", "visible", "important");
            if (style.position === "fixed") el.style.setProperty("position", "static", "important");
        }
        for (const el of document.body.children) {
            if (el.hasAttribute(MARK) || !(el.getAttribute("aria-hidden") === "true" || el.inert) || !visible(el) || tidy(el.innerText).length < 100) continue;
            el.removeAttribute("aria-hidden");
            el.inert = false;
        }
    }
    applyHiding();
    return { acted, walls: walls.length };
}
