"""Rust 服务器 RCON 远程命令插件。"""

from nonebot import get_driver, on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, PrivateMessageEvent
from nonebot.log import logger
from nonebot.plugin import PluginMetadata

from shared.config.command_aliases import (
    CommandDispatch,
    command_prefixes,
    handler_dispatch,
)
from shared.config.rust_rcon import is_qq_allowed_for_binding, match_rust_rcon_binding
from shared.config.rust_rcon_custom import (
    collect_explicit_mention_qq_ids,
    is_qq_allowed_for_custom_command,
    match_rust_rcon_custom_command,
    render_custom_command_template,
    resolve_steamid_target,
    template_needs_steamid,
)
from shared.config.rust_rcon_policy import is_rust_rcon_enabled
from shared.config.service import get_config_service
from shared.notify.message_template import safe_text_message
from shared.rust_player import store
from utils.rust_rcon.client import (
    RconAuthError,
    RconError,
    execute_rcon_command,
    summarize_rcon_command_for_log,
)

__plugin_meta__ = PluginMetadata(
    name="Rust RCON",
    description="通过群内 @机器人 触发词向 Rust 服务器发送 RCON 指令",
    usage="""
在 Web Admin → 设置 → Rust RCON 配置绑定，并在群组/好友页开启 RCON 开关。

群聊：@机器人 触发词 命令（如 @机器人 rcon1 status）
私聊：触发词 命令（如 rcon1 status）
自定义指令：@机器人 指令名 @群用户 或 @机器人 指令名 SteamID64
（每条指令可单独配置允许执行的 QQ 白名单）
""",
    type="application",
    homepage="https://github.com/cyxc1124/cyxcbot",
    supported_adapters={"~onebot.v11"},
)

driver = get_driver()
rust_rcon_cmd = on_message(priority=10, block=False)


@driver.on_startup
async def _rust_rcon_startup() -> None:
    snap = get_config_service().get_snapshot()
    enabled_count = sum(1 for binding in snap.rust_rcon_bindings if binding.enabled)
    custom_count = sum(
        1 for command in snap.rust_rcon_custom_commands if command.enabled
    )
    logger.info(
        "Rust RCON 插件已就绪: {} 个启用绑定 / {} 个总绑定，{} 个启用自定义指令",
        enabled_count,
        len(snap.rust_rcon_bindings),
        custom_count,
    )


def _mentioned_user_ids(event: GroupMessageEvent) -> list[str]:
    """Collect explicit @targets; skip reply-auto @ (``[reply][at]``)."""
    segments = [
        (segment.type, str(segment.data.get("qq", ""))) for segment in event.message
    ]
    return collect_explicit_mention_qq_ids(segments, self_id=str(event.self_id))


async def _execute_and_reply(
    *,
    binding,
    command: str,
    context: str,
    user_id: str,
    label: str,
) -> None:
    logger.info(
        "Rust RCON 请求: {} user={} binding={} alias={} command={}",
        context,
        user_id,
        binding.id,
        binding.alias,
        summarize_rcon_command_for_log(command),
    )

    try:
        result = await execute_rcon_command(
            binding.host, binding.port, binding.password, command
        )
    except RconAuthError:
        logger.warning("Rust RCON 认证失败: binding={}", binding.id)
        await rust_rcon_cmd.finish("RCON 认证失败，请检查 Web Admin 中的密码配置")
    except RconError:
        logger.warning("Rust RCON 失败: binding={}", binding.id)
        await rust_rcon_cmd.finish("RCON 执行失败，请检查绑定配置或稍后重试")
    except Exception:
        logger.opt(exception=True).error("Rust RCON 未预期错误: binding={}", binding.id)
        await rust_rcon_cmd.finish("RCON 执行失败，请稍后重试")

    await rust_rcon_cmd.finish(safe_text_message(f"[{label}]\n{result}"))


async def _handle_custom_command(
    event: GroupMessageEvent,
    text: str,
    snap,
    matching,
    prefixes: frozenset[str],
) -> bool:
    """Handle custom command when matched. Returns True if handled."""
    enabled_binding_ids = {
        binding.id for binding in matching.rust_rcon_bindings if binding.enabled
    }
    matched = match_rust_rcon_custom_command(
        text,
        matching.rust_rcon_custom_commands,
        enabled_binding_ids=enabled_binding_ids,
        prefixes=prefixes,
    )
    if matched is None:
        return False

    original, remainder = matched
    # 匹配基准固定，但不能沿用已撤销的白名单或已删除的指令。
    command = next(
        (
            item
            for item in snap.rust_rcon_custom_commands
            if item.id == original.id
            and item.enabled
            and item.name == original.name
            and item.binding_id == original.binding_id
        ),
        None,
    )
    if command is None:
        return True
    binding = next(
        (item for item in snap.rust_rcon_bindings if item.id == command.binding_id),
        None,
    )
    if binding is None or not binding.enabled:
        return True

    user_id = str(event.user_id)
    # 自定义指令用指令级 QQ 白名单（与绑定级任意 RCON 白名单独立）；不在名单时静默忽略。
    if not is_qq_allowed_for_custom_command(command, user_id):
        return True

    steam_id: str | None = None
    if template_needs_steamid(command.template):
        kind, value = resolve_steamid_target(remainder, _mentioned_user_ids(event))
        if kind is None:
            await rust_rcon_cmd.finish(
                f"请提供目标：{command.name} @群用户 或 {command.name} SteamID64"
            )
        if kind == "ambiguous_mention":
            await rust_rcon_cmd.finish("请只 @ 一个目标用户，或直接提供 SteamID64")
        if kind == "invalid_steamid":
            await rust_rcon_cmd.finish(
                "SteamID 格式无效，请使用 17 位 SteamID64（7656119xxxxxxxxxx）"
            )
        if kind == "qq":
            binding_row = await store.get_steam_binding(value)
            if binding_row is None:
                await rust_rcon_cmd.finish(
                    f"QQ {value} 未绑定 SteamID，请先让对方完成绑定"
                )
            steam_id = binding_row.steam_id
        else:
            steam_id = value

    try:
        rcon_command = render_custom_command_template(command.template, steam_id)
    except ValueError as exc:
        await rust_rcon_cmd.finish(str(exc))

    label = command.name
    context = f"group={event.group_id}"
    await _execute_and_reply(
        binding=binding,
        command=rcon_command,
        context=context,
        user_id=user_id,
        label=label,
    )
    return True


@rust_rcon_cmd.handle()
async def handle_rust_rcon(
    bot: Bot,
    event: GroupMessageEvent | PrivateMessageEvent,
    dispatch: CommandDispatch = None,
) -> None:
    snap = get_config_service().get_snapshot()
    matching = handler_dispatch(bot, event, dispatch).resolve(snap)
    prefixes = command_prefixes(matching.command_extra_prefixes)

    if isinstance(event, GroupMessageEvent):
        if not event.is_tome():
            return
        if not is_rust_rcon_enabled(snap, group_id=str(event.group_id)):
            return
        text = event.get_plaintext().strip()
        if await _handle_custom_command(event, text, snap, matching, prefixes):
            return
    elif isinstance(event, PrivateMessageEvent):
        if not is_rust_rcon_enabled(snap, user_id=str(event.user_id), is_private=True):
            return
        text = event.get_plaintext().strip()
    else:
        return

    matched = match_rust_rcon_binding(
        text, matching.rust_rcon_bindings, prefixes=prefixes
    )
    if matched is None:
        return

    original, command = matched
    binding = next(
        (
            item
            for item in snap.rust_rcon_bindings
            if item.id == original.id and item.enabled and item.alias == original.alias
        ),
        None,
    )
    if binding is None:
        return
    user_id = str(event.user_id)
    # 绑定级 QQ 白名单仅约束此处任意 RCON 命令；积分商城 giveto 见 rust_player._handle_shop_redeem。
    if not is_qq_allowed_for_binding(binding, user_id):
        return

    if not command:
        await rust_rcon_cmd.finish(
            f"请在触发词后输入 RCON 命令，例如：{binding.alias} status"
        )

    context = (
        f"group={event.group_id}"
        if isinstance(event, GroupMessageEvent)
        else f"user={event.user_id}"
    )
    label = binding.name or binding.alias
    await _execute_and_reply(
        binding=binding,
        command=command,
        context=context,
        user_id=user_id,
        label=label,
    )
