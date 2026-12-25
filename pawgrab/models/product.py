from typing import Literal

from pydantic import BaseModel, Field, HttpUrl

Availability = Literal["in_stock", "limited", "preorder", "backorder", "made_to_order", "in_store_only", "out_of_stock", "discontinued", "reserved"]
ProductSource = Literal["shopify", "json_ld", "microdata", "embedded_state", "opengraph"]


class ProductRequest(BaseModel):
    url: HttpUrl
    wait_for_js: bool | None = Field(default=None, description="Force JS rendering. None = auto-detect based on page content")
    timeout: int = Field(default=30000, ge=1000, le=120000, description="Request timeout in milliseconds")
    headers: dict[str, str] | None = Field(default=None, max_length=100, description="Custom HTTP request headers, e.g. Accept-Language to choose a market")
    cookies: dict[str, str] | None = Field(default=None, max_length=100, description="Custom cookies to send with the request")


class ProductVariant(BaseModel):
    id: str | None = None
    name: str | None = None
    sku: str | None = None
    gtin: str | None = None
    price: float | None = None
    list_price: float | None = None
    currency: str | None = None
    availability: Availability | None = None
    options: dict[str, str] = Field(default_factory=dict, description="Option values that tell this variant apart, e.g. {'Size': 'M'}")
    image: str | None = None
    url: str | None = None


class Product(BaseModel):
    name: str
    brand: str | None = None
    description: str | None = None
    price: float | None = Field(default=None, description="Current price; the lowest one when the product has a range")
    price_high: float | None = Field(default=None, description="Highest price, set only when variants or offers differ in price")
    list_price: float | None = Field(default=None, description="Price before the discount, set only when it is above price")
    currency: str | None = Field(default=None, description="ISO 4217 code")
    availability: Availability | None = None
    rating: float | None = None
    best_rating: float | None = Field(default=None, description="Top of the rating scale, when the page states it")
    review_count: int | None = None
    sku: str | None = None
    gtin: str | None = Field(default=None, description="GTIN, EAN, UPC or ISBN-13 with a valid check digit")
    mpn: str | None = None
    images: list[str] = []
    variants: list[ProductVariant] = []


class ProductResponse(BaseModel):
    success: bool
    url: str = Field(description="Address of the page after redirects")
    is_product_page: bool
    product: Product | None = Field(default=None, description="The product, or null when the page is not about a single product")
    sources: dict[str, ProductSource] = Field(default_factory=dict, description="Which data on the page each product field was read from")
    reason: str | None = Field(default=None, description="Why the page does not count as a product page")
    warnings: list[str] = Field(default_factory=list)
