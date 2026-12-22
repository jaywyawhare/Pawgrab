from __future__ import annotations

import re

from lxml import etree
from lxml import html as lxml_html


def has_math(html: str) -> bool:
    lowered = html.lower()
    return any(hint in lowered for hint in ("<math", "katex", "mathjax", "math/tex", "<mjx-", "<m:math"))


def _has_class(*names: str) -> str:
    return " or ".join(f"contains(concat(' ', normalize-space(@class), ' '), ' {name} ')" for name in names)


_MATHJAX2 = etree.XPath(f".//*[{_has_class('MathJax_Preview', 'MathJax', 'MathJax_Display', 'MathJax_SVG')}]")
_FORMULAS = etree.XPath(f".//*[{_has_class('katex-display', 'katex', 'mwe-math-element')} or self::mjx-container or local-name()='math' or local-name()='m:math']")
_IS_DISPLAY = etree.XPath(
    f"boolean(ancestor-or-self::*[{_has_class('katex-display', 'MathJax_Display')} or @display='true' or @display='block'] | .//*[local-name()='math'][@display='block'])"
)
_NOT_PRESENTATION = ("annotation", "annotation-xml", "")
_MAX_DEPTH = 60

_FUNCTIONS = frozenset("sin cos tan cot sec csc sinh cosh tanh arcsin arccos arctan log ln exp lim sup inf max min det dim ker deg gcd arg Pr".split())
_SYMBOL_TABLE = r"""
∑ \sum  ∏ \prod  ∫ \int  ∮ \oint  ∞ \infty  ∂ \partial  ∇ \nabla  √ \surd  ≤ \le  ≥ \ge  ≠ \ne  ≈ \approx  ≡ \equiv  ∼ \sim  ≃ \simeq  ≅ \cong
∝ \propto  × \times  ÷ \div  ± \pm  ∓ \mp  ⋅ \cdot  · \cdot  ∘ \circ  ⊕ \oplus  ⊗ \otimes  ∈ \in  ∉ \notin  ∋ \ni  ⊂ \subset  ⊆ \subseteq  ⊃ \supset
⊇ \supseteq  ∪ \cup  ∩ \cap  ∅ \emptyset  → \to  ← \leftarrow  ↔ \leftrightarrow  ⇒ \Rightarrow  ⇐ \Leftarrow  ⇔ \Leftrightarrow  ↦ \mapsto
∀ \forall  ∃ \exists  ¬ \neg  ∧ \wedge  ∨ \vee  ⊥ \perp  ∥ \parallel  ∣ \mid  ∠ \angle  … \ldots  ⋯ \cdots  ⋮ \vdots  ⋱ \ddots  ℝ \mathbb{R}
ℕ \mathbb{N}  ℤ \mathbb{Z}  ℚ \mathbb{Q}  ℂ \mathbb{C}  ℏ \hbar  ℓ \ell  ⟨ \langle  ⟩ \rangle  ⌊ \lfloor  ⌋ \rfloor  ⌈ \lceil  ⌉ \rceil  ‖ \|  { \{
} \}  % \%  # \#  & \&  α \alpha  β \beta  γ \gamma  δ \delta  ε \varepsilon  ϵ \epsilon  ζ \zeta  η \eta  θ \theta  ϑ \vartheta  ι \iota  κ \kappa
λ \lambda  μ \mu  ν \nu  ξ \xi  π \pi  ρ \rho  σ \sigma  ς \varsigma  τ \tau  υ \upsilon  φ \varphi  ϕ \phi  χ \chi  ψ \psi  ω \omega  Γ \Gamma
Δ \Delta  Θ \Theta  Λ \Lambda  Ξ \Xi  Π \Pi  Σ \Sigma  Φ \Phi  Ψ \Psi  Ω \Omega
""".split()
_SYMBOLS = dict(zip(_SYMBOL_TABLE[::2], _SYMBOL_TABLE[1::2], strict=True)) | {"′": "'", "−": "-"} | dict.fromkeys("\u2061\u2062\u2063\u2064", "")
_ACCENTS = {
    **dict.fromkeys("¯‾", r"\overline"),
    **dict.fromkeys("^ˆ", r"\hat"),
    **dict.fromkeys("~˜", r"\tilde"),
    **dict.fromkeys("→⃗", r"\vec"),
    "˙": r"\dot",
    "¨": r"\ddot",
    "⏞": r"\overbrace",
}


def _local(el) -> str:
    return el.tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1].lower() if isinstance(el.tag, str) else ""


def _symbols(text: str) -> str:
    return "".join(f"{_SYMBOLS[c]} " if _SYMBOLS.get(c, "").startswith("\\") and _SYMBOLS[c][-1].isalpha() else _SYMBOLS.get(c, c) for c in text)


def _group(tex: str) -> str:
    return tex if len(tex) == 1 else f"{{{tex}}}"


def mathml_to_tex(el, depth: int = 0) -> str:
    """Render a MathML element as TeX."""
    tag = _local(el)
    if tag in _NOT_PRESENTATION:
        return ""
    text = " ".join((el.text or "").split())
    if tag in ("mi", "mn", "mo"):
        text = text or "".join(el.itertext()).strip()
        if text in _FUNCTIONS:
            return f"\\{text} "
        if tag == "mi" and len(text) > 1 and text.isascii() and text.isalpha():
            return f"\\mathrm{{{text}}}"
        return _symbols(text)
    if tag in ("mtext", "ms"):
        text = "".join(el.itertext())
        return f"\\text{{{text}}}" if text.strip() else " "
    if tag == "mspace":
        return " "
    if depth > _MAX_DEPTH:
        return _symbols("".join(el.itertext()))
    parts = [mathml_to_tex(child, depth + 1).strip() for child in el if _local(child) not in _NOT_PRESENTATION]
    if tag == "semantics":
        return parts[0] if parts else ""
    if tag == "mfrac" and len(parts) == 2:
        return f"\\frac{{{parts[0]}}}{{{parts[1]}}}"
    if tag == "msqrt":
        return f"\\sqrt{{{_join(parts)}}}"
    if tag == "mroot" and len(parts) == 2:
        return f"\\sqrt[{parts[1]}]{{{parts[0]}}}"
    if tag in ("mover", "munder") and len(parts) == 2:
        mark = "".join(el[-1].itertext()).strip()
        if tag == "mover" and mark in _ACCENTS:
            return f"{_ACCENTS[mark]}{{{parts[0]}}}"
    if tag in ("msub", "munder") and len(parts) == 2:
        return f"{_base(parts[0])}_{_group(parts[1])}"
    if tag in ("msup", "mover") and len(parts) == 2:
        return f"{_base(parts[0])}^{_group(parts[1])}"
    if tag in ("msubsup", "munderover") and len(parts) == 3:
        return f"{_base(parts[0])}_{_group(parts[1])}^{_group(parts[2])}"
    if tag == "mfenced":
        separator = (el.get("separators") or ",").strip()[:1]
        return el.get("open", "(") + separator.join(parts) + el.get("close", ")")
    if tag == "mtable":
        return "\\begin{matrix}" + " \\\\ ".join(parts) + "\\end{matrix}"
    if tag in ("mtr", "mlabeledtr"):
        return " & ".join(parts)
    return _join(parts)


def _base(tex: str) -> str:
    return tex if len(tex) <= 1 or re.fullmatch(r"\\[A-Za-z]+(?:\{[^{}]*\})?|\w+", tex) else f"{{{tex}}}"


def _join(parts: list[str]) -> str:
    """Concatenate, keeping a control word apart from a following letter."""
    out = ""
    for part in parts:
        out += f" {part}" if part[:1].isalpha() and re.search(r"\\[A-Za-z]+$", out) else part
    return out


def _source(el) -> str:
    """TeX for one rendered formula: its own source if present, else converted MathML."""
    notes = el.xpath(".//*[local-name()='annotation'][contains(@encoding, 'tex') or contains(@encoding, 'TeX')]")
    if notes and (notes[0].text or "").strip():
        return notes[0].text.strip()
    maths = [el] if _local(el) == "math" else [node for node in el.iter() if _local(node) == "math"]
    if not maths:
        return ""
    return (maths[0].get("alttext") or "").strip() or mathml_to_tex(maths[0]).strip()


def normalize_math(tree) -> None:
    """Swap every rendered formula in *tree* for ``<span class="math">$tex$</span>``, in place."""
    scripts = tree.xpath(".//script[starts-with(@type, 'math/tex')]")
    if scripts:
        for shown in _MATHJAX2(tree):
            if shown.getparent() is not None:
                shown.drop_tree()
        for script in scripts:
            _replace(script, (script.text or "").strip(), "mode=display" in script.get("type", ""))
    done = set()
    for el in _FORMULAS(tree):
        if el.getparent() is None or any(ancestor in done for ancestor in el.iterancestors()):
            continue
        tex = _source(el)
        if tex:
            done.add(el)
            _replace(el, tex, _IS_DISPLAY(el))


def _replace(el, tex: str, display: bool) -> None:
    if not tex or el.getparent() is None:
        return
    tex = " ".join(tex.split())
    span = lxml_html.Element("span", {"class": "math"})
    span.text = f"$${tex}$$" if display else f"${tex}$"
    span.tail = el.tail
    el.getparent().replace(el, span)
