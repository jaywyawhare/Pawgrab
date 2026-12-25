from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, model_validator

from .common import CssSelector

_MAX_RULES = 100
_MAX_RULE_DEPTH = 5
_SHORTHAND = re.compile(r"(?P<selector>.*?)(?:@(?P<attribute>[A-Za-z_][\w:.-]*))?", re.S)


def _expand_shorthand(value: Any) -> Any:
    """Turn "a@href" into its object form."""
    if not isinstance(value, str):
        return value
    match = _SHORTHAND.fullmatch(value.strip())
    return {"selector": (match["selector"].strip() or None), "attribute": match["attribute"]}


def _measure(rules: dict[str, ParseRule], depth: int = 1) -> int:
    """Count the rules at every level, refusing trees that nest too deep."""
    if depth > _MAX_RULE_DEPTH:
        raise ValueError(f"rules nest deeper than {_MAX_RULE_DEPTH} levels")
    return len(rules) + sum(_measure(rule.rules, depth + 1) for rule in rules.values() if rule.rules)


def _check_size(rules: dict[str, ParseRule]) -> dict[str, ParseRule]:
    if _measure(rules) > _MAX_RULES:
        raise ValueError(f"more than {_MAX_RULES} rules in total")
    return rules


class ParseRule(BaseModel):
    model_config = {"extra": "forbid"}
    selector: CssSelector | None = Field(default=None, max_length=2000, description="CSS selector; omit it in a nested rule to read the matched element itself")
    attribute: str | None = Field(
        default=None, min_length=1, max_length=200, description="Attribute to read instead of the text; addresses such as href and src come back absolute"
    )
    multiple: bool = Field(default=False, description="Return every match as a list instead of the first match")
    rules: dict[str, ParseRuleInput] | None = Field(default=None, min_length=1, max_length=_MAX_RULES, description="Rules applied inside each match, returning an object")
    type: Literal["string", "number", "integer", "boolean", "url", "html"] | None = Field(
        default=None, description="Convert the value; one that cannot be converted is null. 'string' keeps an attribute as written"
    )

    @model_validator(mode="after")
    def _check(self):
        if self.selector is None and self.attribute is None and self.type is None:
            raise ValueError("a rule needs a 'selector', an 'attribute' or a 'type'")
        if self.rules and (self.attribute or self.type):
            raise ValueError("'rules' cannot be combined with 'attribute' or 'type'")
        if self.attribute and self.type == "html":
            raise ValueError("type 'html' cannot be combined with 'attribute'")
        return self


ParseRuleInput = Annotated[ParseRule, BeforeValidator(_expand_shorthand, json_schema_input_type=str | ParseRule)]
ParseRule.model_rebuild()


class PageOutputOptions(BaseModel):
    links: bool = Field(default=False, description="Return the page's links with their text, rel values and whether they stay on the site")
    images: bool = Field(default=False, description="Return the page's images with alt text and declared dimensions, one entry per picture")
    emails: bool = Field(default=False, description="Return the email addresses found in mailto links and visible text")
    phone_numbers: bool = Field(default=False, description="Return the phone numbers found in tel links and visible text, normalised")
    page_metadata: bool = Field(default=False, description="Return Open Graph and Twitter tags, canonical URL, favicon, headings, JSON-LD and microdata")
    include_links: bool = Field(default=True, description="Keep links in markdown; false leaves only their text")
    include_images: bool = Field(default=True, description="Keep images in markdown")
    parse_rules: Annotated[dict[str, ParseRuleInput], AfterValidator(_check_size)] | None = Field(
        default=None,
        min_length=1,
        max_length=_MAX_RULES,
        description='Named fields to read with CSS selectors, returned in \'parsed\'. A rule is "h1", "a@href" or an object',
        examples=[{"title": "h1", "books": {"selector": ".product", "multiple": True, "rules": {"url": "a@href", "price": {"selector": ".price", "type": "number"}}}}],
    )


class ScrapeOutputOptions(PageOutputOptions):
    raw_html: bool = Field(default=False, description="Return the page's HTML before any cleaning, as rendered when a browser was used")
    raw_base64: bool = Field(default=False, description="Return the original response body as base64 with its content type; works for binary files too")
    image_dimensions: bool = Field(default=False, description="Return images, reading the size of those that do not declare one from the first bytes of the file")

    def output_options(self) -> ScrapeOutputOptions | None:
        """The output options that differ from the defaults, or None."""
        chosen = {name: getattr(self, name) for name, field in ScrapeOutputOptions.model_fields.items() if getattr(self, name) != field.default}
        return ScrapeOutputOptions.model_construct(**chosen) if chosen else None


class RawBody(BaseModel):
    content_type: str | None = None
    size: int = Field(description="Bytes in the body before encoding")
    base64: str


class PageLink(BaseModel):
    url: str
    text: str = ""
    rel: list[str] = Field(default_factory=list)
    internal: bool = Field(description="Whether the link stays on the site, subdomains included")


class PageImage(BaseModel):
    url: str
    alt: str | None = None
    width: int | None = None
    height: int | None = None
    dimensions: Literal["declared", "probed"] | None = Field(default=None, description="Whether the size came from the markup or from the file")
    source: Literal["img", "background", "poster", "svg"] = "img"


class PhoneNumber(BaseModel):
    number: str = Field(description="E.164 when the country is known, otherwise the national digits")
    text: str = Field(description="The number as the page writes it")
    extension: str | None = None


class PageHeading(BaseModel):
    level: int
    text: str
    id: str | None = None


class PageDetails(BaseModel):
    title: str | None = None
    description: str | None = None
    language: str | None = None
    canonical: str | None = None
    favicon: str | None = None
    robots: str | None = None
    keywords: str | None = None
    open_graph: dict[str, str | list[str]] = Field(default_factory=dict, description="Open Graph tags without their 'og:' prefix; a repeated tag is a list")
    twitter: dict[str, str | list[str]] = Field(default_factory=dict, description="Twitter card tags without their 'twitter:' prefix")
    headings: list[PageHeading] = Field(default_factory=list)
    json_ld: list[Any] = Field(default_factory=list, description="Every JSON-LD block as written")
    microdata: list[dict[str, Any]] = Field(default_factory=list, description="Top-level microdata items as {type, id, properties}, up to about 1 MB")


class PageOutputs(BaseModel):
    links: list[PageLink] | None = None
    images: list[PageImage] | None = None
    emails: list[str] | None = None
    phone_numbers: list[PhoneNumber] | None = None
    page_metadata: PageDetails | None = None
    parsed: dict[str, Any] | None = Field(default=None, description="Values read by parse_rules")


class ScrapeOutputs(PageOutputs):
    raw_html: str | None = None
    raw_base64: RawBody | None = None
