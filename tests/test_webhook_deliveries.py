import asyncio
import time
from unittest.mock import AsyncMock

import orjson
import pytest

from pawgrab.config import settings
from pawgrab.engine import webhook, webhook_log
from pawgrab.queue import manager, worker
from pawgrab.utils.webhook_signature import sign_webhook, verify_webhook
from tests.conftest import ADMIN, LocalHandler


@pytest.fixture
def receiver(serve, monkeypatch):
    """A local webhook receiver that answers with the statuses in ``answers``, then 200."""

    class Handler(LocalHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            self.server.received.append((dict(self.headers), body))
            self.reply(status=self.server.answers.pop(0) if self.server.answers else 200)

    server = serve(Handler)
    server.received, server.answers = [], []
    server.url = f"{server.base}/hook/T0PS3CRET?k=v"
    monkeypatch.setattr(settings, "webhook_secret", "s3cr3t")
    return server


async def _send(receiver, **kwargs):
    return await webhook.send_webhook(receiver.url, job_id="abcdefabcdef", job_type="crawl", status="completed", **kwargs)


async def test_delivery_is_logged_without_the_secret_part_of_its_url(api, receiver):
    receiver.answers = [503]
    assert await _send(receiver) is True
    listing = await api.get("/webhooks/deliveries", params={"job_id": "abcdefabcdef", "status": "delivered"}, headers=ADMIN)
    assert "T0PS3CRET" not in listing.text and "s3cr3t" not in listing.text
    delivery = listing.json()["deliveries"][0]
    assert [a["status_code"] for a in delivery["attempts"]] == [503, 200] and delivery["payload"]["status"] == "completed"
    assert {headers["X-Webhook-Id"] for headers, _ in receiver.received} == {delivery["id"]}
    assert (await api.get("/webhooks/deliveries?status=failed", headers=ADMIN)).json()["total"] == 0


async def test_receiver_can_verify_what_it_got(receiver, fake_redis):
    await _send(receiver)
    headers, body = receiver.received[0]
    stamp, signature = headers["X-Pawgrab-Timestamp"], headers["X-Pawgrab-Signature"]
    assert verify_webhook(body, stamp, signature, "s3cr3t")
    assert not verify_webhook(body + b" ", stamp, signature, "s3cr3t")
    assert not verify_webhook(body, stamp, signature, "other")
    assert not verify_webhook(body, stamp, signature, "")
    assert not verify_webhook(body, None, None, "s3cr3t")
    assert not verify_webhook(body, "1e9", "sha256=é", "s3cr3t")
    old = str(int(time.time()) - 301)
    assert not verify_webhook(body, old, sign_webhook(body, old, "s3cr3t"), "s3cr3t")


async def test_outage_longer_than_the_first_retries_is_retried_by_the_worker(receiver, fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "webhook_retries", 1)
    receiver.answers = [500] * 3
    assert await _send(receiver) is False
    (delivery,), _ = await webhook_log.search()
    assert delivery["status"] == "retrying" and delivery["next_attempt_at"] > time.time() + 200
    assert await worker.retry_webhooks({}) == 0

    def due():
        fake_redis.data["pawgrab:webhooks:retry"] = dict.fromkeys(fake_redis.data["pawgrab:webhooks:retry"], 1)

    due()
    assert await worker.retry_webhooks({}) == 1
    assert (await webhook_log.search())[0][0]["next_attempt_at"] > time.time() + 1500
    due()
    assert await worker.retry_webhooks({}) == 1
    (delivery,), total = await webhook_log.search()
    assert (delivery["status"], len(delivery["attempts"]), total) == ("delivered", 4, 1)
    assert not fake_redis.data["pawgrab:webhooks:retry"]


async def test_retries_end_and_rejections_are_final(receiver, fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "webhook_retries", 0)
    receiver.answers = [500] * 10
    await _send(receiver)
    for _ in range(3):
        fake_redis.data["pawgrab:webhooks:retry"] = dict.fromkeys(fake_redis.data["pawgrab:webhooks:retry"], 1)
        await worker.retry_webhooks({})
    (delivery,), _ = await webhook_log.search()
    assert (delivery["status"], len(delivery["attempts"])) == ("failed", 4) and not fake_redis.data["pawgrab:webhooks:retry"]
    receiver.answers = [410]
    await _send(receiver)
    assert (await webhook_log.search())[0][0]["status"] == "failed"


async def test_delivery_lost_with_its_process_is_picked_up(receiver, fake_redis, monkeypatch):
    monkeypatch.setattr(webhook, "_attempt", AsyncMock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        await _send(receiver)
    monkeypatch.undo()
    monkeypatch.setattr(settings, "allow_private_urls", True)
    monkeypatch.setattr(manager, "get_redis", AsyncMock(return_value=fake_redis))
    fake_redis.data["pawgrab:webhooks:retry"] = dict.fromkeys(fake_redis.data["pawgrab:webhooks:retry"], 1)
    for lease in [key for key in fake_redis.data if key.endswith(":busy")]:
        del fake_redis.data[lease]
    assert await worker.retry_webhooks({}) == 1
    deliveries, total = await webhook_log.search()
    assert (deliveries[0]["status"], total, len(receiver.received)) == ("delivered", 1, 1)


async def test_redelivery_repeats_the_payload(api, receiver):
    receiver.answers = [404]
    assert await _send(receiver) is False
    delivery = (await api.get("/webhooks/deliveries", headers=ADMIN)).json()["deliveries"][0]
    assert delivery["status"] == "failed"
    again = await api.post(f"/webhooks/deliveries/{delivery['id']}/redeliver", headers=ADMIN)
    assert again.status_code == 200 and again.json()["status"] == "delivered" and len(again.json()["attempts"]) == 2
    assert receiver.received[0][1] == receiver.received[1][1] and receiver.received[0][0]["X-Webhook-Id"] == receiver.received[1][0]["X-Webhook-Id"]
    assert (await api.post("/webhooks/deliveries/nope/redeliver", headers=ADMIN)).status_code == 404


async def test_only_one_process_sends_a_delivery_at_a_time(api, receiver, fake_redis, monkeypatch):
    receiver.answers = [404, 404]
    await _send(receiver)
    delivery_id = (await api.get("/webhooks/deliveries", headers=ADMIN)).json()["deliveries"][0]["id"]
    path = f"/webhooks/deliveries/{delivery_id}/redeliver"
    entered, release, attempt = asyncio.Event(), asyncio.Event(), webhook._attempt

    async def slow(*args):
        entered.set()
        await release.wait()
        return await attempt(*args)

    monkeypatch.setattr(webhook, "_attempt", slow)
    first = asyncio.create_task(api.post(path, headers=ADMIN))
    await entered.wait()
    assert (await api.post(path, headers=ADMIN)).status_code == 409
    release.set()
    assert (await first).status_code == 200
    assert (await api.post(path, headers=ADMIN)).json()["status"] == "delivered"
    assert len((await webhook_log.get(delivery_id))["attempts"]) == len(receiver.received) == 3


async def test_test_delivery(api, receiver, monkeypatch):
    receiver.answers = [204, 500]
    ok = (await api.post("/webhooks/test", json={"url": receiver.url}, headers=ADMIN)).json()
    assert ok["delivered"] and ok["signed"] and ok["status_code"] == 204
    assert orjson.loads(receiver.received[0][1])["job_type"] == "test"
    assert (await api.post("/webhooks/test", json={"url": receiver.url}, headers=ADMIN)).json()["delivered"] is False
    monkeypatch.setattr(settings, "allow_private_urls", False)
    blocked = await api.post("/webhooks/test", json={"url": receiver.url}, headers=ADMIN)
    assert blocked.status_code == 400 and len(receiver.received) == 2


async def test_keys_have_their_own_deliveries_and_secrets(api, receiver):
    one, two = [(await api.post("/keys", json={"name": n, "allowed_domains": ["a.com"]}, headers=ADMIN)).json() for n in "ab"]
    assert one["webhook_secret"] != two["webhook_secret"] and "s3cr3t" not in (one["webhook_secret"], two["webhook_secret"])
    assert await _send(receiver, owner=one["id"]) is True
    headers, body = receiver.received[0]
    assert verify_webhook(body, headers["X-Pawgrab-Timestamp"], headers["X-Pawgrab-Signature"], one["webhook_secret"])
    mine = (await api.get("/webhooks/deliveries", headers={"Authorization": f"Bearer {one['key']}"})).json()
    assert mine["total"] == 1
    other = {"Authorization": f"Bearer {two['key']}"}
    assert (await api.get("/webhooks/deliveries", headers=other)).json()["total"] == 0
    path = f"/webhooks/deliveries/{mine['deliveries'][0]['id']}"
    assert (await api.get(path, headers=other)).status_code == 404 and (await api.post(f"{path}/redeliver", headers=other)).status_code == 404
    assert (await api.get(path, headers=ADMIN)).status_code == 200


async def test_webhooks_are_sent_without_redis(receiver):
    assert await _send(receiver) is True
