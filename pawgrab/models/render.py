from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from pawgrab.models.common import CssSelector

MAX_SCREENSHOT_PIXELS = 40_000_000
MAX_IMAGE_SIDES = {"webp": 16_383, "jpeg": 65_500}

UrlGlob = Annotated[str, StringConstraints(min_length=1, max_length=2048, pattern=r"\S")]


class Viewport(BaseModel):
    model_config = {"extra": "forbid"}
    width: int = Field(ge=240, le=3840, description="Viewport width in CSS pixels")
    height: int = Field(ge=240, le=4320, description="Viewport height in CSS pixels")


class ClipRect(BaseModel):
    model_config = {"extra": "forbid"}
    x: int = Field(ge=0, le=100_000, description="Left edge in CSS pixels from the document origin")
    y: int = Field(ge=0, le=100_000, description="Top edge in CSS pixels from the document origin")
    width: int = Field(ge=1, le=16_383, description="Width in CSS pixels")
    height: int = Field(ge=1, le=16_383, description="Height in CSS pixels")

    @model_validator(mode="after")
    def _within_limit(self):
        if self.width * self.height > MAX_SCREENSHOT_PIXELS:
            raise ValueError(f"the rectangle covers more than {MAX_SCREENSHOT_PIXELS // 1_000_000} megapixels")
        return self


class ScreenshotOptions(BaseModel):
    model_config = {"extra": "forbid"}
    selector: CssSelector | None = Field(default=None, min_length=1, max_length=2000, description="Capture only the first element matching this CSS selector")
    clip: ClipRect | None = Field(default=None, description="Capture only this rectangle of the document")
    format: Literal["png", "jpeg", "webp"] = Field(default="png", description="Image format")
    quality: int | None = Field(default=None, ge=1, le=100, description="Compression quality for jpeg and webp")
    settle_animations: bool = Field(default=False, description="Finish CSS animations and transitions before the capture")

    @model_validator(mode="after")
    def _no_conflicts(self):
        if self.selector and self.clip:
            raise ValueError("'selector' and 'clip' cannot be combined")
        if self.quality is not None and self.format == "png":
            raise ValueError("'quality' needs format 'jpeg' or 'webp'")
        return self


class PdfOptions(BaseModel):
    model_config = {"extra": "forbid"}
    format: Literal["Letter", "Legal", "Tabloid", "A3", "A4", "A5"] = Field(default="Letter", description="Paper size")
    landscape: bool = Field(default=False, description="Landscape orientation")


class RenderOptions(BaseModel):
    viewport: Viewport | None = Field(default=None, description="Browser viewport size, used for layout, content and screenshots")
    mobile: bool = Field(default=False, description="Browse as a phone: size, touch, user agent and fingerprint all match one device")
    color_scheme: Literal["light", "dark"] | None = Field(default=None, description="Preferred color scheme reported to the page")
    wait_until: Literal["domcontentloaded", "load", "networkidle"] | None = Field(default=None, description="Page state to reach before reading the page. None = adaptive")
    wait_for_selector: CssSelector | None = Field(default=None, min_length=1, max_length=2000, description="Wait until an element matching this CSS selector is visible")
    block_popups: bool = Field(default=False, description="Decline cookie banners and close newsletter popups and other overlays. Login, payment and age walls are left in place")
    block_ads: bool = Field(default=False, description="Block ad network requests and remove ad slots from the page")
    screenshot_options: ScreenshotOptions | None = Field(default=None, description="Area and image options, for use with screenshot=true")
    pdf_options: PdfOptions | None = Field(default=None, description="Paper options, for use with pdf=true")
    network_urls: list[UrlGlob] | None = Field(
        default=None, min_length=1, max_length=10, description="Return the bodies of responses whose full URL matches one of these patterns, where * matches any characters"
    )

    def requested(self) -> dict:
        """The options that were set to something other than their default, as plain JSON values."""
        return {k: v for k, v in RenderOptions.model_dump(self, mode="json", include=set(RenderOptions.model_fields)).items() if v not in (None, False)}


def check_render_options(req):
    """Reject scrape options that contradict each other."""
    asked = req.requested()
    if asked and req.wait_for_js is False:
        raise ValueError(f"'{next(iter(asked))}' needs the browser and cannot be combined with wait_for_js=false")
    if req.mobile and req.viewport:
        raise ValueError("'mobile' and 'viewport' cannot be combined: the phone sets its own viewport")
    if req.mobile and req.session_id:
        raise ValueError("'mobile' and 'session_id' cannot be combined: a session keeps one browser identity")
    if req.pdf_options and not req.pdf:
        raise ValueError("'pdf_options' needs pdf=true")
    shot = req.screenshot_options
    if shot:
        if not req.screenshot:
            raise ValueError("'screenshot_options' needs screenshot=true")
        if (shot.selector or shot.clip) and req.screenshot_fullpage and "screenshot_fullpage" in req.model_fields_set:
            raise ValueError("'screenshot_fullpage' cannot be combined with a screenshot selector or clip")
        if shot.format == "webp" and req.monitor:
            raise ValueError("'monitor' cannot compare webp screenshots; use png or jpeg")
    return req
