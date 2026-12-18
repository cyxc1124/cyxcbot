"""Main API router."""

from fastapi import APIRouter

from admin.api.v1 import (
    about,
    ai_image,
    ai_image_cache,
    auth,
    bilibili,
    connections,
    douyin,
    douyin_link_parser,
    groups,
    link_parser,
    logs,
    monitors,
    private,
    proxies,
    push,
    rust_players,
    rust_rcon,
    rust_rcon_custom,
    rust_rcon_policies,
    rust_shop,
    settings,
    setup,
    targets,
    x,
    x_link_parser,
)

api_router = APIRouter(prefix="/api/v1")

api_router.include_router(setup.router)
api_router.include_router(auth.router)
api_router.include_router(about.router)
api_router.include_router(settings.router)
api_router.include_router(ai_image.router)
api_router.include_router(ai_image_cache.router)
api_router.include_router(proxies.router)
api_router.include_router(bilibili.router)
api_router.include_router(douyin.router)
api_router.include_router(x.router)
api_router.include_router(targets.router)
api_router.include_router(monitors.router)
api_router.include_router(push.router)
api_router.include_router(connections.router)
api_router.include_router(groups.router)
api_router.include_router(private.router)
api_router.include_router(link_parser.router)
api_router.include_router(douyin_link_parser.router)
api_router.include_router(x_link_parser.router)
api_router.include_router(rust_rcon.router)
api_router.include_router(rust_rcon_custom.router)
api_router.include_router(rust_rcon_policies.router)
api_router.include_router(rust_players.router)
api_router.include_router(rust_shop.router)
api_router.include_router(logs.router)
