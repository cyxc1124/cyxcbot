"""Admission facts captured before polling. The same envelope spans all pages."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from shared.adapter.ids import normalize_target_id
from shared.push.types import PushEnqueueRequest


@dataclass(frozen=True, slots=True)
class CollectionContext:
    run_id: str
    source_plugin: str
    source_key: str
    started_at: datetime
    epochs: tuple[tuple[str, int], ...]
    members: tuple[tuple[str, str], ...]

    def bind(self, request: PushEnqueueRequest) -> PushEnqueueRequest:
        if (self.source_plugin, self.source_key) != (
            request.source_plugin,
            request.source_key,
        ):
            raise ValueError("推送采集上下文与来源不符")
        members = dict(self.members)
        if request.subscription_scope is not None:
            from shared.push.subscriptions import canonical_scope

            supplied = canonical_scope(request.subscription_scope.items())
            members = {k: v for k, v in members.items() if supplied.get(k) == v}
        return replace(request, subscription_scope=members)


def original_targets(recipients):
    return {(kind, normalize_target_id(raw)) for kind, raw in recipients}
