import re
from typing import Literal

import idna
from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator

_FREE_MAIL = frozenset(
    """gmail.com googlemail.com icloud.com me.com mac.com aol.com aim.com proton.me protonmail.com protonmail.ch pm.me tutanota.com tutamail.com tuta.io
    tuta.com zoho.com zohomail.com zohomail.in mail.com email.com usa.com fastmail.com fastmail.fm hushmail.com hey.com yandex.ru yandex.com ya.ru mail.ru bk.ru
    inbox.ru list.ru rambler.ru web.de t-online.de freenet.de posteo.de mailbox.org laposte.net orange.fr wanadoo.fr free.fr sfr.fr libero.it virgilio.it
    tiscali.it alice.it uol.com.br bol.com.br terra.com.br ig.com.br qq.com foxmail.com 163.com 126.com yeah.net sina.com sina.cn sohu.com aliyun.com naver.com
    daum.net hanmail.net nate.com rediffmail.com comcast.net verizon.net att.net sbcglobal.net bellsouth.net cox.net charter.net earthlink.net btinternet.com
    btopenworld.com sky.com virginmedia.com ntlworld.com talktalk.net blueyonder.co.uk bigpond.com optusnet.com.au telus.net rogers.com shaw.ca wp.pl o2.pl
    onet.pl interia.pl seznam.cz centrum.cz abv.bg ukr.net duck.com mailinator.com guerrillamail.com 10minutemail.com tempmail.com temp-mail.org yopmail.com
    sharklasers.com trashmail.com getnada.com maildrop.cc dispostable.com throwawaymail.com moakt.com mohmal.com""".split()
)
_FREE_MAIL_FAMILY = re.compile(r"^(?:yahoo|ymail|rocketmail|hotmail|outlook|live|msn|gmx|yandex)\.[a-z]{2,3}(?:\.[a-z]{2})?$")
_DOMAIN = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})$")


def normalize_domain(value: str) -> str:
    """Bare lowercase host of a domain or of a pasted address, in its ASCII form."""
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", value.strip().lower())
    host = re.split(r"[/?#]", host, maxsplit=1)[0].rstrip(".")
    try:
        host = idna.encode(host, uts46=True).decode() if not host.isascii() else host
    except UnicodeError:
        host = ""
    if not _DOMAIN.match(host):
        raise ValueError("not a valid domain name, expected something like example.com")
    return host


class StyleguideRequest(BaseModel):
    domain: str | None = Field(default=None, max_length=2048, description="Domain whose homepage is read, such as example.com")
    url: HttpUrl | None = Field(default=None, description="A single page to read instead of a homepage")
    timeout: int = Field(default=60000, ge=5000, le=120000, description="Time limit in milliseconds")
    cache_ttl: int | None = Field(default=None, ge=0, le=2592000, description="Cache TTL in seconds. 0 = skip cache, None = use server default")

    @field_validator("domain")
    @classmethod
    def _check_domain(cls, value: str | None) -> str | None:
        return None if value is None else normalize_domain(value)

    @model_validator(mode="after")
    def _check_target(self):
        targets = [name for name in ("domain", "url", "email") if name in type(self).model_fields]
        if sum(getattr(self, name) is not None for name in targets) != 1:
            raise ValueError(f"give exactly one of {', '.join(targets)}")
        return self


class BrandRequest(StyleguideRequest):
    email: str | None = Field(default=None, max_length=320, description="Work email address; only its domain is used. Free and disposable mail providers are refused")

    @field_validator("email")
    @classmethod
    def _check_email(cls, value: str | None) -> str | None:
        if value is None:
            return None
        local, _, host = value.strip().rpartition("@")
        if not local or re.search(r"[\s@]", local):
            raise ValueError("not a valid email address")
        host = normalize_domain(host)
        if host in _FREE_MAIL or _FREE_MAIL_FAMILY.match(host):
            raise ValueError("a free or disposable mail provider says nothing about the sender's company; use a work email address")
        return f"{local}@{host}"


class Sourced(BaseModel):
    value: str
    source: str = Field(description="Where on the site the value was found")
    confidence: float = Field(ge=0, le=1)


class BrandLogo(BaseModel):
    url: str = Field(description="Address of the image; a data URL for a logo drawn inline in the page")
    type: Literal["logo", "icon"] = Field(description="logo for the mark shown on the site, icon for favicons and app icons")
    format: str = Field(description="svg, png, jpeg, webp, gif, avif or ico, read from the file itself")
    width: int | None = None
    height: int | None = None
    background: Literal["light", "dark", "any"] | None = Field(default=None, description="Background the image can be read on; null when its pixels could not be decoded")
    colors: list[str] = Field(default=[], description="Main colors of the image, most used first")
    source: str
    confidence: float = Field(ge=0, le=1)


class BrandColor(BaseModel):
    hex: str
    role: Literal["primary", "secondary", "accent", "background", "surface", "text", "link", "border"] | None = None
    sources: list[str] = Field(description="What uses the color: page, text, button, link, border, card, logo, theme-color or a CSS variable name")
    confidence: float = Field(ge=0, le=1)


class FontFace(BaseModel):
    url: str
    format: str | None = None
    weight: str | None = None
    style: str | None = None
    unicode_range: str | None = None


class BrandFont(BaseModel):
    family: str
    source: Literal["google", "adobe", "hosted"] | None = Field(default=None, description="Where the font files come from; null for a system font or when no file was found")
    used_for: list[str] = Field(description="Styles that name this font first, such as h1, body and button")
    faces: list[FontFace] = []


class SocialLink(BaseModel):
    platform: str
    url: str
    source: str
    confidence: float = Field(ge=0, le=1)


class ContactDetail(Sourced):
    kind: Literal["email", "phone"]
    page_url: str


class BrandAddress(BaseModel):
    formatted: str
    street: str | None = None
    city: str | None = None
    region: str | None = None
    postal_code: str | None = None
    country: str | None = None
    source: str
    confidence: float = Field(ge=0, le=1)
    page_url: str


class BrandResponse(BaseModel):
    success: bool = True
    domain: str = Field(description="Host that answered, after redirects")
    url: str
    method: Literal["computed", "css"] = Field(description="computed when styles were measured in a browser, css when read from stylesheets")
    name: Sourced | None = None
    description: Sourced | None = None
    slogan: Sourced | None = None
    language: Sourced | None = None
    industry: Sourced | None = Field(default=None, description="Only when the site states it, or a configured LLM backs it with a quote from the page")
    logos: list[BrandLogo] = Field(default=[], description="Logos and icons, best first")
    social_image: Sourced | None = Field(default=None, description="Preview image the site offers to social networks")
    colors: list[BrandColor] = Field(default=[], description="Colors, most characteristic first")
    fonts: list[BrandFont] = []
    socials: list[SocialLink] = []
    contacts: list[ContactDetail] = []
    address: BrandAddress | None = None
    links: dict[str, str] = Field(default={}, description="Key pages the site links to, such as careers, privacy and terms")
    warnings: list[str] = []
    cache_hit: bool = False


class TextStyle(BaseModel):
    font_family: str | None = None
    font_stack: list[str] = []
    font_size: str | None = None
    font_weight: str | None = None
    line_height: str | None = None
    letter_spacing: str | None = None
    text_transform: str | None = None
    color: str | None = None
    samples: int = Field(description="Elements on the page with this style")
    confidence: float = Field(ge=0, le=1)


class ComponentStyle(TextStyle):
    background_color: str | None = None
    background_image: str | None = None
    border: str | None = None
    border_radius: str | None = None
    padding: str | None = None
    box_shadow: str | None = None
    css: str = Field(description="The style as ready-to-use CSS declarations")


class ScaleStep(BaseModel):
    value: str
    count: int = Field(description="How often the page uses it")


class Components(BaseModel):
    button_primary: ComponentStyle | None = None
    button_secondary: ComponentStyle | None = None
    input: ComponentStyle | None = None
    card: ComponentStyle | None = None


class StyleguideResponse(BaseModel):
    success: bool = True
    domain: str
    url: str
    method: Literal["computed", "css"] = Field(description="computed when styles were measured in a browser, css when read from stylesheets")
    mode: Literal["light", "dark"] | None = None
    typography: dict[str, TextStyle] = Field(default={}, description="Styles of h1 to h6, body and link; only what the page uses")
    colors: list[BrandColor] = []
    spacing: list[ScaleStep] = Field(default=[], description="Most used paddings, margins and gaps, smallest first")
    radii: list[ScaleStep] = Field(default=[], description="Corner radii, most used first")
    shadows: list[ScaleStep] = Field(default=[], description="Box shadows, most used first")
    fonts: list[BrandFont] = []
    components: Components = Components()
    warnings: list[str] = []
    cache_hit: bool = False
