from __future__ import annotations

TEXT_PROPS = ("font-family", "font-size", "font-weight", "line-height", "letter-spacing", "text-transform", "color")
BOX_PROPS = (
    "background-color",
    "background-image",
    "border-width",
    "border-style",
    "border-color",
    "border-radius",
    "padding-top",
    "padding-right",
    "padding-bottom",
    "padding-left",
    "box-shadow",
)

MEASURE_JS = """
() => {
  const MAX_ELEMENTS = 6000, MAX_KEYS = 200, MAX_STYLES = 60, MAX_SVG = 60000, MAX_URL = 200000;
  const TEXT = __TEXT__, BOX = __BOX__;
  const NOTICE = /cookie|consent|gdpr|onetrust|didomi|usercentrics/i;
  const BUTTON_CLASS = /(^|[\\s_-])(btn|button|cta)([\\s_-]|$)/i;
  const tallies = {background: new Map(), text: new Map(), border: new Map(), spacing: new Map(), radius: new Map(), shadow: new Map()};
  const roles = new Map();
  const width = innerWidth, pageHeight = Math.max(document.documentElement.scrollHeight, innerHeight);
  let cover = null;
  const classOf = el => (typeof el.className === 'string' ? el.className : '') + ' ' + (el.id || '');
  const clear = color => !color || color === 'transparent' || /^rgba\\(.*,\\s*0\\)$/.test(color) || /\\/\\s*0\\)$/.test(color);
  const shadowOf = cs => cs.boxShadow.split(/,(?![^(]*\\))/).map(layer => layer.trim())
    .filter(layer => !/^rgba\\([^)]*,\\s*0\\)|^[\\w-]+\\([^)]*\\/\\s*0\\)/.test(layer)).join(', ') || 'none';
  const radiusOf = cs => cs.borderRadius.replace(/[\\d.]+(e\\+?\\d+)?px/g, size => parseFloat(size) > 9999 ? '9999px' : size);
  const valueOf = (cs, p) => p === 'box-shadow' ? shadowOf(cs) : p === 'border-radius' ? radiusOf(cs) : cs.getPropertyValue(p);
  const bump = (name, key, weight) => {
    const tally = tallies[name];
    if (tally.has(key) || tally.size < MAX_KEYS) tally.set(key, (tally.get(key) || 0) + weight);
  };
  const add = (role, cs, props, weight) => {
    const style = {};
    for (const p of props) style[p] = String(valueOf(cs, p)).slice(0, 600);
    const key = JSON.stringify(style);
    if (!roles.has(role)) roles.set(role, new Map());
    const seen = roles.get(role);
    const entry = seen.get(key);
    if (entry) { entry.count += 1; entry.weight += weight; }
    else if (seen.size < MAX_STYLES) seen.set(key, {style, count: 1, weight});
  };
  const measure = (el, cs, rect) => {
    const tag = el.tagName, area = Math.min(rect.width, width) * rect.height;
    let own = 0;
    for (const node of el.childNodes) if (node.nodeType === 3) own += node.nodeValue.trim().length;
    const filled = !clear(cs.backgroundColor), gradient = cs.backgroundImage.includes('gradient(');
    const bordered = parseFloat(cs.borderTopWidth) > 0 && cs.borderTopStyle !== 'none' && !clear(cs.borderTopColor);
    const rounded = parseFloat(cs.borderTopLeftRadius) > 0, shadow = shadowOf(cs), raised = shadow !== 'none';
    if (filled) {
      bump('background', cs.backgroundColor, area);
      if (rect.width >= width * 0.95 && rect.height >= pageHeight * 0.7 && cs.position !== 'fixed') cover = cs.backgroundColor;
    }
    if (own) bump('text', cs.color, own);
    if (bordered) bump('border', cs.borderTopColor, 1);
    if (rounded) bump('radius', radiusOf(cs).slice(0, 100), 1);
    if (raised) bump('shadow', shadow.slice(0, 600), 1);
    for (const p of ['margin-top', 'margin-bottom', 'padding-top', 'padding-right', 'padding-bottom', 'padding-left', 'row-gap', 'column-gap']) {
      const size = parseFloat(cs.getPropertyValue(p));
      if (size > 0 && size <= 200) bump('spacing', size.toFixed(2).replace(/\\.?0+$/, '') + 'px', 1);
    }
    const length = (el.textContent || '').trim().length;
    if (/^H[1-6]$/.test(tag) && length) add(tag.toLowerCase(), cs, TEXT, Math.min(length, 80));
    else if (/^(P|LI|DD|BLOCKQUOTE)$/.test(tag) && own >= 20) add('body', cs, TEXT, own);
    else if (/^(DIV|SPAN|TD)$/.test(tag) && own >= 40) add('text', cs, TEXT, own);
    const link = tag === 'A';
    const native = tag === 'BUTTON' || el.getAttribute('role') === 'button' || (tag === 'INPUT' && /^(submit|button)$/.test(el.type));
    const styled = filled || gradient || bordered;
    const label = tag === 'INPUT' ? (el.value || '').length : length;
    if ((native || (link && (BUTTON_CLASS.test(classOf(el)) || (styled && parseFloat(cs.paddingLeft) >= 6)))) &&
        label > 0 && label <= 40 && rect.height >= 20 && rect.height <= 96 && rect.width >= 36 && rect.width <= 520 && (styled || !link)) {
      if (styled) add('button', cs, TEXT.concat(BOX), 1);
    } else if (link && own) add('link', cs, TEXT.concat(['text-decoration-line']), own);
    if ((tag === 'INPUT' && /^(text|email|search|tel|url|password|number)$/.test(el.type)) || tag === 'TEXTAREA' || tag === 'SELECT') {
      if (rect.width >= 60 && rect.height >= 18) add('input', cs, TEXT.concat(BOX), 1);
    }
    if (/^(DIV|ARTICLE|LI|SECTION|A)$/.test(tag) && !native && rect.width >= 160 && rect.width <= width * 0.7 && rect.height >= 80 && rect.height <= 1000 &&
        length >= 20 && el.childElementCount && (raised || (rounded && (filled || bordered)) || (bordered && filled))) add('card', cs, ['color'].concat(BOX), 1);
  };
  const SHAPES = ['fill', 'fill-opacity', 'fill-rule', 'stroke', 'stroke-width', 'stroke-opacity', 'opacity', 'stop-color', 'stop-opacity'];
  const copySvg = (svg, rect) => {
    const source = [svg, ...svg.querySelectorAll('*')];
    if (source.length > 400) return null;
    const clone = svg.cloneNode(true), target = [clone, ...clone.querySelectorAll('*')];
    source.forEach((el, i) => {
      const cs = getComputedStyle(el);
      for (const p of SHAPES) if (cs.getPropertyValue(p)) target[i].setAttribute(p, cs.getPropertyValue(p));
      if (cs.display === 'none' && !el.closest('defs, symbol')) target[i].setAttribute('display', 'none');
      target[i].removeAttribute('class'); target[i].removeAttribute('style');
    });
    clone.setAttribute('color', getComputedStyle(svg).color);
    const defs = document.createElementNS('http://www.w3.org/2000/svg', 'defs');
    for (const use of clone.querySelectorAll('use')) {
      const id = (use.getAttribute('href') || use.getAttribute('xlink:href') || '').replace(/^#/, '');
      const original = id && !clone.querySelector('#' + CSS.escape(id)) && document.getElementById(id);
      if (original && defs.childElementCount < 10) defs.appendChild(original.cloneNode(true));
    }
    if (defs.childElementCount) clone.prepend(defs);
    if (!clone.getAttribute('viewBox') && clone.getAttribute('width')) clone.setAttribute('viewBox', `0 0 ${rect.width} ${rect.height}`);
    clone.setAttribute('width', Math.round(rect.width)); clone.setAttribute('height', Math.round(rect.height));
    const text = new XMLSerializer().serializeToString(clone);
    return text.length <= MAX_SVG ? text : null;
  };
  const isHome = a => {
    try { const u = new URL(a.href, location.href); return u.host === location.host && !u.search && /^\\/([a-z]{2}([-_][a-zA-Z]{2})?\\/?)?$/.test(u.pathname) && !u.hash; }
    catch (e) { return false; }
  };
  const logos = [];
  const picture = (value, size) => { if (value.length <= MAX_URL) logos.push({kind: 'image', value, ...size}); };
  const collect = (holder, home) => {
    for (const el of [holder, ...holder.querySelectorAll('*')].slice(0, 60)) {
      if (logos.length >= 6) return;
      const rect = el.getBoundingClientRect(), cs = getComputedStyle(el);
      if (rect.width < 12 || rect.height < 8 || rect.width > 700 || rect.top + scrollY > 600 || cs.visibility === 'hidden') continue;
      const size = {width: Math.round(rect.width), height: Math.round(rect.height), home};
      if (el.tagName === 'IMG' && (el.currentSrc || el.src)) picture(el.currentSrc || el.src, size);
      else if (el.tagName.toLowerCase() === 'svg') { const value = copySvg(el, rect); if (value) logos.push({kind: 'svg', value, ...size}); }
      else {
        const found = /url\\("([^"]+)"\\)/.exec(cs.backgroundImage);
        if (found && !el.childElementCount) picture(found[1], size);
      }
    }
  };
  let visited = 0;
  const links = [], marked = [];
  const stack = [document.body];
  while (stack.length && visited < MAX_ELEMENTS) {
    const el = stack.pop();
    if (!el || el.nodeType !== 1 || /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|IFRAME)$/.test(el.tagName)) continue;
    visited += 1;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || (el !== document.body && NOTICE.test(classOf(el)))) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0 && cs.visibility !== 'hidden' && parseFloat(cs.opacity) > 0.1) measure(el, cs, rect);
    if (el.tagName === 'A' && links.length < 20 && isHome(el)) links.push(el);
    if (marked.length < 10 && /(^|[\\s_-])logo/i.test(classOf(el)) && el.closest('header, nav, [role=banner]')) marked.push(el);
    if (el.tagName.toLowerCase() === 'svg') continue;
    const children = [...el.children, ...(el.shadowRoot ? el.shadowRoot.children : [])];
    for (let i = children.length - 1; i >= 0; i--) stack.push(children[i]);
  }
  for (const a of links) collect(a, true);
  if (!logos.length) for (const el of marked) collect(el, false);
  const body = getComputedStyle(document.body), root = getComputedStyle(document.documentElement);
  const painted = [cover, body.backgroundColor, root.backgroundColor].find(c => !clear(c));
  const plain = !painted && (!/dark/.test(root.colorScheme) || /light/.test(root.colorScheme)) && !/url\\(|gradient/.test(body.backgroundImage + root.backgroundImage);
  const pairs = map => [...map.entries()].sort((a, b) => b[1] - a[1]).slice(0, 40);
  return {
    background: painted || (plain ? 'rgb(255, 255, 255)' : null),
    background_unset: !painted,
    text: body.color,
    roles: Object.fromEntries([...roles].map(([role, seen]) => [role, [...seen.values()].sort((a, b) => b.weight - a.weight).slice(0, 20)])),
    tallies: Object.fromEntries(Object.entries(tallies).map(([name, map]) => [name, pairs(map)])),
    logos,
  };
}
""".replace("__TEXT__", str(list(TEXT_PROPS))).replace("__BOX__", str(list(BOX_PROPS)))
