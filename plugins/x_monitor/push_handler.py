"""Render the saved post and submit only the parts approved by the platform."""

from __future__ import annotations

import asyncio
import json
import shutil
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.log import logger
from sqlalchemy import update

from shared.adapter import outbound
from shared.config.service import get_config_service
from shared.config.shared_media import chmod_shared_media_file, ensure_shared_media_dir
from shared.db.defaults import utcnow
from shared.db.models import PushQueueItem
from shared.notify import x_delivery
from shared.notify.at_all import X_AT_ALL_FALLBACK
from shared.push import media
from shared.push.contracts import (
    PreparedPushMessage,
    ReleaseValidationResult,
    TargetSendResult,
)
from shared.push.legacy_compat import X_QUEUE_PLAN_PREFIX
from shared.push.tasks import retry_transaction, sqlite_contention
from shared.push.types import (
    ACTIVE_QUEUE_STATUSES,
    CHANNEL_OFFICIAL_QQ,
    CHANNEL_ONEBOT,
    MEDIA_STATUS_DEFERRED,
    MEDIA_STATUS_DEGRADED,
    MEDIA_STATUS_NONE,
)
from utils.x_api.download import materialize_tweet_media
from utils.x_api.models import TweetItem, TweetMediaItem

_DOWNLOAD_LIMIT = 3


def snapshot(tweet, template):
    entries = [dict(kind=entry.kind, url=entry.url) for entry in tweet.media_items]
    if not entries:
        entries = [dict(kind="image", url=url) for url in tweet.media_urls]
    return dict(
        snapshot_kind="x_tweet",
        tweet_id=str(tweet.id),
        template=template,
        **tweet.to_snapshot_dict(),
        media_items=entries,
    )


def summary(data):
    body = " ".join(data["text"].split()) or f"{len(data['media_items'])} 项媒体"
    return f"@{data['username']} {body}"[:240]


def _render(data, item):
    tweet = TweetItem.from_snapshot_dict(data)
    entries = data.get("media_items") or []
    available = []
    for part in entries:
        path = media.resolve_media_path(part.get("file", ""))
        if path:
            available.append(
                TweetMediaItem(part["kind"], part.get("url", ""), path.resolve())
            )

    def attachments():
        for part in available:
            segment = (
                MessageSegment.video if part.kind == "video" else MessageSegment.image
            )
            yield segment(part.file_path)

    message = x_delivery.render_tweet(tweet, data["template"], attachments)
    batches = x_delivery.reply_batches(message)
    if not batches:
        raise ValueError("推文模板没有可发送的正文或可用媒体")
    message = Message([seg for batch in batches for seg in batch])
    fingerprint = x_delivery.plan_fingerprint(
        batches, at_all_enabled=item.at_all_configured
    )
    old = data.get("legacy_fingerprint", "").removeprefix(x_delivery.ROSTER_PREFIX)
    compatible = frozenset()
    if (
        old
        and x_delivery.saved_plan(old).body == x_delivery.saved_plan(fingerprint).body
    ):
        compatible = frozenset({old})
    if "legacy_fingerprint" in data:
        # A migrated item may have both original offsets and fresh queue
        # receipts. Only the recipient bound by freeze_render changes format.
        fingerprint = X_QUEUE_PLAN_PREFIX + fingerprint
    missing = len(available) != len(entries)
    return PreparedPushMessage(
        message,
        fingerprint=fingerprint,
        compatible_fingerprints=compatible,
        total_parts_by_channel={
            CHANNEL_ONEBOT: len(batches),
            CHANNEL_OFFICIAL_QQ: len(outbound.convert_onebot_message(message)),
        },
        at_all_prefix_channels=frozenset((CHANNEL_ONEBOT, CHANNEL_OFFICIAL_QQ)),
        media_status=MEDIA_STATUS_DEGRADED if missing else item.media_status,
        media_note="部分媒体不可用，按已保存的文字及剩余素材发送"
        if missing
        else item.media_note,
    )


@asynccontextmanager
async def _onebot_batches(message):
    with ExitStack() as temp:
        localized = Message()
        for segment in message:
            uri = segment.data.get("file")
            if not isinstance(uri, str) or not uri.startswith("file:"):
                localized.append(segment)
                continue
            path = Path.from_uri(uri)
            if segment.type == "image":
                localized.append(
                    MessageSegment.image(await asyncio.to_thread(path.read_bytes))
                )
            elif segment.type == "video":
                shared = (
                    get_config_service().get_snapshot().link_parser_shared_media_dir
                )
                copy = temp.enter_context(
                    NamedTemporaryFile(
                        dir=ensure_shared_media_dir(shared),
                        prefix="x_",
                        suffix=path.suffix,
                        delete_on_close=False,
                    )
                )
                copy.close()
                await asyncio.to_thread(shutil.copyfile, path, copy.name)
                path = Path(copy.name).resolve()
                chmod_shared_media_file(path)
                localized.append(MessageSegment.video(path))
            else:
                localized.append(segment)
        yield x_delivery.reply_batches(localized)


class XPushHandler:
    def __init__(self, monitor):
        self.m = monitor
        self.d = monitor.dispatcher
        self.downloads = {}
        self._archive_waiters: dict[asyncio.Task, int] = {}
        self.slots = asyncio.Semaphore(_DOWNLOAD_LIMIT)
        self.background_slots = asyncio.Semaphore(_DOWNLOAD_LIMIT - 1)

    async def get_active_targets(self, source_key):
        cfg = self.m.config
        return set(cfg.x_monitor_mapping.get(source_key, [])), set(
            cfg.x_monitor_user_mapping.get(source_key, [])
        )

    async def validate_before_release(self, item):
        if self.m._stopped:
            return ReleaseValidationResult("unverifiable", "X 监控已停止")
        data = json.loads(item.payload_json)
        expected = data.get("user_id")
        bound = self.m.config.x_user_ids.get(item.source_key)
        # The first lookup must prove ownership before any rendering.
        if bound and not expected and data.get("snapshot_kind") == "x_legacy_pending":
            return ReleaseValidationResult("valid")
        if not expected or expected != bound:
            return ReleaseValidationResult(
                "unverifiable", "X 账号已变化，不能沿用历史接收范围"
            )
        return ReleaseValidationResult("valid")

    async def stop(self):
        tasks = list(self.downloads.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _report_unobserved(self, item_id, task):
        # 完成回调与最后一个等待者退出可能以任意顺序发生。
        if not task.done() or self._archive_waiters.get(task) != 0:
            return
        del self._archive_waiters[task]
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning(
                "X 推送消息 {} 后台归档失败（{}）",
                item_id,
                type(error).__name__,
            )

    def _download_task(self, item):
        if self.m._stopped:
            raise RuntimeError("X 监控已停止")
        task = self.downloads.get(item.id)
        if task is None:
            task = asyncio.create_task(self._archive(item))
            self.downloads[item.id] = task
            self._archive_waiters[task] = 0

            def done(t):
                self.downloads.pop(item.id, None)
                self._report_unobserved(item.id, t)

            task.add_done_callback(done)
        return task

    async def archive(self, item, *, background=False):
        task = self.downloads.get(item.id)
        if background and task is None:
            # Wait before registering the shared task so a manual release can
            # start the same post immediately. Its stored state is read again.
            await self.background_slots.acquire()
            try:
                if self.m._stopped:
                    return
                task = self._download_task(item)
            finally:
                if task is None:
                    self.background_slots.release()
                else:
                    # Cancellation of a waiter does not end the shared download.
                    task.add_done_callback(lambda _: self.background_slots.release())
        else:
            task = self._download_task(item)
        if task in self._archive_waiters:
            self._archive_waiters[task] += 1
        try:
            saved = await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            if background and self.m._stopped:
                return None
            raise RuntimeError("推文保存已中断") from None
        except Exception:
            if background:
                # 历史归档没有上层批次。等所有等待者退出后再决定是否需要告警。
                return None
            # 前台准备任务收到失败，由所属批次记录。
            self._archive_waiters.pop(task, None)
            raise
        finally:
            if task in self._archive_waiters:
                self._archive_waiters[task] -= 1
                self._report_unobserved(item.id, task)
        if not saved and not background:
            raise ValueError("推文已处理")
        return saved

    async def _archive(self, item):
        async with self.slots:
            saved = await self.d.store.get_item(item.id)
            if (
                not saved
                or saved.dedupe_key != item.dedupe_key
                or saved.status not in ACTIVE_QUEUE_STATUSES
            ):
                # A queued archive may have been released or ignored meanwhile.
                return None
            data = json.loads(saved.payload_json)
            if not self.m.session_ready:
                raise ValueError("X 监控会话暂不可用，请重新加载设置后再试")
            if data.get("snapshot_kind") == "x_legacy_pending":
                tweet = await self.m.client.get_tweet_by_id(saved.event_id)
                if (
                    not tweet
                    or str(tweet.id) != saved.event_id
                    or tweet.username.lower() != saved.source_key.lower()
                    or not tweet.author_id
                    or tweet.author_id != self.m.config.x_user_ids.get(saved.source_key)
                ):
                    raise ValueError("旧推文未保存正文且无法核实原帖，等待人工处理")
                data.update(snapshot(tweet, self.m.config.message_templates.push))
                data["user_id"] = tweet.author_id
            elif saved.media_status != MEDIA_STATUS_DEFERRED:
                return saved
            tweet = TweetItem.from_snapshot_dict(data)
            entries = data["media_items"]
            tweet.media_items = [
                TweetMediaItem(p["kind"], "" if p.get("file") else p["url"])
                for p in entries
            ]
            if entries:
                with TemporaryDirectory(prefix="x-push-") as directory:
                    try:
                        await materialize_tweet_media(
                            self.m.session, tweet, Path(directory)
                        )
                    except Exception:
                        logger.warning(
                            "X 推文 {} 媒体获取失败，保留正文", saved.event_id
                        )
                    for part, entry in zip(tweet.media_items, entries, strict=True):
                        if part.file_path:
                            entry["file"] = await asyncio.to_thread(
                                media.store_file, part.file_path
                            )
            data["media_items"], status, note = await asyncio.to_thread(
                media.prepare_media_items, entries
            )
            if any(not p.get("file") for p in entries):
                status, note = (
                    MEDIA_STATUS_DEGRADED,
                    "媒体未完整下载，可按保存的正文及剩余素材放行",
                )

            async def persist():
                async with self.d.session() as db, self.d.store.worker_transaction(db):
                    media.retain_snapshot_media(db, data)
                    await db.execute(
                        update(PushQueueItem)
                        .where(
                            PushQueueItem.id == saved.id,
                            PushQueueItem.dedupe_key == saved.dedupe_key,
                            PushQueueItem.payload_json == saved.payload_json,
                            PushQueueItem.status.in_(ACTIVE_QUEUE_STATUSES),
                        )
                        .values(
                            payload_json=json.dumps(data, ensure_ascii=False),
                            summary=summary(data),
                            media_status=status if entries else MEDIA_STATUS_NONE,
                            media_note=note,
                            updated_at=utcnow(),
                            version=PushQueueItem.version + 1,
                        )
                    )

            await retry_transaction(persist, retryable=sqlite_contention)
            return await self.d.store.get_item(saved.id)

    async def prepare_message(self, item, *, at_all):
        data = json.loads(item.payload_json)
        if (
            item.media_status == MEDIA_STATUS_DEFERRED
            or data.get("snapshot_kind") == "x_legacy_pending"
        ):
            saved = await self.archive(item)
            if not saved or saved.media_status == MEDIA_STATUS_DEFERRED:
                raise ValueError("推文素材尚未就绪")
            # Final submission checks use the execution's original detached item.
            item.payload_json = saved.payload_json
            data = json.loads(saved.payload_json)
            item = saved
        if not data.get("user_id") or data["user_id"] != self.m.config.x_user_ids.get(
            item.source_key
        ):
            raise ValueError("推文作者与当前订阅不符，等待复核")
        if not data.get("id") or data["id"] != item.event_id:
            raise ValueError("推文快照不完整")
        return await asyncio.to_thread(_render, data, item)

    async def send_to_target(
        self, item, prepared, target, *, at_all, effective_start, on_part_sent, can_send
    ):
        group = target.target_type == "group"
        if target.channel == CHANNEL_OFFICIAL_QQ:
            opts = dict(
                start=effective_start, on_part_sent=on_part_sent, can_send=can_send
            )
            if group:
                await outbound.send_group(
                    target.target_id,
                    prepared.payload,
                    at_all=at_all,
                    at_all_fallback=X_AT_ALL_FALLBACK,
                    **opts,
                )
            else:
                await outbound.send_user(target.target_id, prepared.payload, **opts)
        else:
            async with _onebot_batches(prepared.payload) as batches:
                if group and at_all:
                    batches.insert(0, Message(X_AT_ALL_FALLBACK))
                for index in range(effective_start, len(batches)):
                    if group:
                        prefix = at_all and index == 0
                        await outbound.send_group(
                            target.target_id,
                            batches[index],
                            at_all=prefix,
                            reminder_only=prefix,
                            at_all_fallback=X_AT_ALL_FALLBACK,
                            can_send=can_send,
                        )
                    else:
                        await outbound.send_user(
                            target.target_id, batches[index], can_send=can_send
                        )
        return TargetSendResult(True)
