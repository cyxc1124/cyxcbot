"""主动富媒体上传与消息提交间的送达边界。"""

from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.qq import Bot
from test_push_dispatcher import (
    CHANNEL_OFFICIAL_QQ,
    PlannedTarget,
    ReleaseValidationResult,
    TargetSendResult,
    _FakeHandler,
)
from test_push_dispatcher import dispatcher_env as dispatcher_env
from test_push_transport import req

from shared.adapter import outbound
from shared.push import PreparedPushMessage


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "outcome",
    [
        "expired",
        "upload_timeout",
        "post_timeout",
        "sent",
        "fallback",
        "missing_ref",
        "missing_id",
    ],
)
async def test_reserve_media_only_after_upload(
    dispatcher_env, monkeypatch, scope, outcome
):
    store, dispatcher, *_ = dispatcher_env
    request = req()
    request.targets = [PlannedTarget(scope, "OPENID_B")]
    queued = await store.enqueue(request)
    calls = []
    expired = False

    async def in_flight():
        item = await store.get_item(queued.item_id)
        return item.targets[0].in_flight_part

    class TestBot(Bot):
        async def post_group_files(
            self, *, srv_send_msg, file_type, file_data, **target
        ):
            nonlocal expired
            calls.append(("upload", target, await in_flight()))
            assert srv_send_msg is False
            assert (file_type, file_data) == (1, b"photo")
            if outcome == "upload_timeout" or (
                outcome == "fallback" and len(calls) == 1
            ):
                raise TimeoutError("media upload")
            expired = outcome == "expired"
            return SimpleNamespace(
                file_info=None if outcome == "missing_ref" else "photo-ref"
            )

        post_c2c_files = post_group_files

        async def post_group_messages(self, *, msg_seq, msg_type, media, **target):
            calls.append(("post", target, await in_flight()))
            assert (msg_seq, msg_type, media.file_info) == (1, 7, "photo-ref")
            if outcome == "post_timeout":
                raise TimeoutError("message post")
            return SimpleNamespace(id=None if outcome == "missing_id" else "sent")

        post_c2c_messages = post_group_messages

    bots = [TestBot(None, "first", None)]
    if outcome in {"fallback", "post_timeout", "missing_id"}:
        bots.append(TestBot(None, "second", None))
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: bots)
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    monkeypatch.setattr(outbound, "_official_last_sent", {})

    async def prepare(item, *, at_all):
        return PreparedPushMessage(
            payload=Message(MessageSegment.image(b"photo")),
            total_parts_by_channel={CHANNEL_OFFICIAL_QQ: 1},
        )

    async def validate(item):
        return ReleaseValidationResult("expired" if expired else "valid")

    async def send(item, prepared, target, *, can_send, on_part_sent, **kwargs):
        deliver = outbound.send_group if scope == "group" else outbound.send_user
        await deliver(
            target.target_id,
            prepared.payload,
            can_send=can_send,
            on_part_sent=on_part_sent,
        )
        return TargetSendResult(True, part_progress=1, total_parts=1)

    active = {"100": {"OPENID_B"}}
    dispatcher.register_handler(
        "dynamic_monitor",
        _FakeHandler(
            active_groups=active,
            active_users=active,
            on_send=send,
            prepare_fn=prepare,
            validation_fn=validate,
        ),
    )
    await dispatcher.release_items([queued.item_id], wait_for_completion=True)
    item = await store.get_item(queued.item_id)
    target = item.targets[0]
    addr = {"group_openid" if scope == "group" else "openid": "OPENID_B"}
    expected = [("upload", addr, None)]
    if outcome == "fallback":
        expected.append(("upload", addr, None))
    if outcome in ("sent", "post_timeout", "fallback", "missing_id"):
        expected.append(("post", addr, 0))
    assert calls == expected
    if outcome == "expired":
        assert item.status == "expired"
    else:
        assert (
            target.status
            == {
                "sent": "sent",
                "fallback": "sent",
                "missing_ref": "pending",
                "upload_timeout": "pending",
                "post_timeout": "uncertain",
                "missing_id": "uncertain",
            }[outcome]
        )
        assert target.part_progress == int(outcome in ("sent", "fallback"))
        if outcome in ("missing_ref", "upload_timeout"):
            audit = (await dispatcher.list_records(queue_item_id=queued.item_id))[0][0][
                0
            ]
            assert audit.target_failed == 0 and target.in_flight_part is None
            assert (
                dispatcher_env[2].last_sent_at(CHANNEL_OFFICIAL_QQ, scope, "OPENID_B")
                is None
            )


async def test_multipart_upload_preserves_sequence_on_resume(monkeypatch):
    posted = []

    class TestBot(Bot):
        async def post_group_upload(self, **kwargs):
            assert kwargs["srv_send_msg"] is False and kwargs["file_type"] == 2
            assert kwargs["file_name"] == "video.mp4"
            return SimpleNamespace(file_info="video-ref")

        async def post_group_messages(self, **kwargs):
            posted.append((kwargs["msg_seq"], kwargs["media"].file_info))
            return SimpleNamespace(id="sent")

    monkeypatch.setattr(outbound, "_official_last_sent", {})
    monkeypatch.setattr(outbound, "_OFFICIAL_MIN_INTERVAL", 0)
    await outbound._send_official_parts(
        TestBot(None, "mock", None),
        [("text", "already sent"), ("video", bytes(10 * 1024 * 1024 + 1))],
        group_id="OPENID_B",
        start=1,
        can_send=lambda: True,
    )
    assert posted == [(2, "video-ref")]


@pytest.mark.parametrize("scope", ["group", "user"])
@pytest.mark.parametrize(
    "stage", ["not_ready", "cancel", "cancel_retry", "retry", "retry_failed", "timeout"]
)
async def test_sdk_rechecks_each_actual_post(monkeypatch, scope, stage):
    """只替代底层 I/O，保留 SDK 真实的请求准备、重试与错误包装。"""
    from nonebot.adapters.qq import Adapter
    from nonebot.adapters.qq.exception import NetworkError, UnauthorizedException
    from nonebot.drivers import Response
    from yarl import URL

    from shared.notify.delivery import DeliveryCancelledError

    trace = []

    class Guard:
        valid = True
        in_flight = False

        def __call__(self):
            return self.valid

        async def before_part(self):
            assert not self.in_flight
            trace.append("reserve")
            self.in_flight = True
            return True

        async def not_sent(self, *, attempted):
            assert attempted
            if self.in_flight:
                trace.append("release")
                self.in_flight = False

    guard = Guard()

    class MockAdapter:
        _call_api = Adapter._call_api

        def get_api_base(self):
            return URL("https://qq.invalid/")

        def get_auth_base(self):
            return URL("https://qq.invalid/ready")

        async def request(self, request):
            path = request.url.path
            if path == "/ready":
                trace.append("prepare")
                assert not guard.in_flight
                if stage == "not_ready" or (
                    "post" in trace and stage == "retry_failed"
                ):
                    raise TimeoutError()
                if stage == "cancel" or ("post" in trace and stage == "cancel_retry"):
                    guard.valid = False
                return Response(200, content=b'{"access_token":"","expires_in":3600}')
            assert path.endswith("/messages")
            assert guard.in_flight
            trace.append("post")
            if stage == "timeout":
                raise TimeoutError()
            if trace.count("post") == 1:
                return Response(401, content=b'{"code":401,"message":"retry"}')
            return Response(200, content=b'{"id":"mock"}')

    adapter = MockAdapter()
    bot = Bot(adapter, "mock", SimpleNamespace(id="mock", secret=""))
    monkeypatch.setattr(outbound, "iter_official_bots", lambda: [bot])
    monkeypatch.setattr(outbound, "_official_last_sent", {})
    send = outbound.send_group if scope == "group" else outbound.send_user
    pending = send("OPENID_B", Message("hello"), can_send=guard)
    if stage == "retry":
        await pending
    else:
        error = {
            "not_ready": TimeoutError,
            "cancel": DeliveryCancelledError,
            "cancel_retry": DeliveryCancelledError,
            "retry_failed": UnauthorizedException,
            "timeout": NetworkError,
        }[stage]
        with pytest.raises(error):
            await pending

    expected = ["prepare"]
    if stage not in {"not_ready", "cancel"}:
        expected.extend(["reserve", "post"])
        if stage != "timeout":
            expected.extend(["release", "prepare"])
            if stage == "retry":
                expected.extend(["reserve", "post"])
    assert trace == expected
    assert bot.adapter is adapter
