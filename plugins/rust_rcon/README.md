# Rust RCON 远控

在 Web Admin 中启用群或好友的 Rust 远控权限，并将发送者加入对应的服务器绑定或自定义指令白名单。OneBot 群聊用 `@机器人 rcon1 status`，私聊用 `rcon1 status`。`rcon1` 是示例绑定的触发词。详见[远控配置与用法](../../docs/docs/plugins/rust-rcon.md)。

认证或连接失败时，插件记录绑定 ID 并尝试回复一次。遇到意外错误时，日志还会记录异常类型。WebRCON 地址包含密码，传输层错误和 QQ 回信失败的日志都省略该地址。若回信失败，请先核实命令是否执行，再决定是否重发。
