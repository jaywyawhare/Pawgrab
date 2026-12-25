from urllib.parse import urlsplit

from fastapi import APIRouter, Query

from pawgrab.api.jobs import paging
from pawgrab.config import settings
from pawgrab.engine import webhook, webhook_log
from pawgrab.exceptions import ErrorCode, PawgrabError
from pawgrab.models.common import ErrorResponse
from pawgrab.models.webhook import DeliveryListResponse, DeliveryStatus, TestWebhookRequest, TestWebhookResponse, WebhookDelivery
from pawgrab.utils.url_safety import SSRFError

router = APIRouter(tags=["Webhooks"])
_NOT_FOUND = {404: {"model": ErrorResponse, "description": "Delivery not found"}}
_BUSY = {409: {"model": ErrorResponse, "description": "The delivery is being sent right now"}}


def _public(delivery: dict) -> WebhookDelivery:
    """A delivery without its URL's path, query and credentials."""
    parts = urlsplit(delivery["url"])
    return WebhookDelivery(**delivery, target=f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}")


async def _require(delivery_id: str) -> dict:
    delivery = await webhook_log.get(delivery_id)
    if delivery is None:
        raise PawgrabError.not_found(delivery_id, "Webhook delivery")
    return delivery


@router.get("/webhooks/deliveries", response_model=DeliveryListResponse)
async def list_deliveries(
    job_id: str | None = Query(default=None, max_length=100),
    status: DeliveryStatus | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
):
    """List webhook deliveries of the last seven days, newest first."""
    deliveries, total = await webhook_log.search(job_id=job_id, status=status, page=page, limit=limit)
    return DeliveryListResponse(deliveries=[_public(d) for d in deliveries], **paging(total, page, limit))


@router.get("/webhooks/deliveries/{delivery_id}", response_model=WebhookDelivery, responses=_NOT_FOUND)
async def get_delivery(delivery_id: str):
    """Show one webhook delivery with its payload and attempts."""
    return _public(await _require(delivery_id))


@router.post("/webhooks/deliveries/{delivery_id}/redeliver", response_model=WebhookDelivery, responses={**_NOT_FOUND, **_BUSY})
async def redeliver(delivery_id: str):
    """Send a delivery again now, with the same payload and id and a fresh signature."""
    delivery = await _require(delivery_id)
    if not await webhook.redeliver(delivery):
        raise PawgrabError(409, ErrorCode.VALIDATION_ERROR, "This delivery is being sent right now")
    return _public(delivery)


@router.post("/webhooks/test", response_model=TestWebhookResponse, responses={400: {"model": ErrorResponse, "description": "URL targets a private address"}})
async def test_webhook(req: TestWebhookRequest):
    """Send one sample payload with job_type 'test' to a URL and report what the receiver answered."""
    try:
        attempt = await webhook.send_test(str(req.url))
    except SSRFError:
        raise PawgrabError.private_url() from None
    return TestWebhookResponse(**attempt, delivered=attempt["accepted"], signed=bool(settings.webhook_secret))
