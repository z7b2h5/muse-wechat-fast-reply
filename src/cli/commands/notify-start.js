import { parseCliArgs } from "../../config/load-config.js";
import { cliSuccess } from "../../core/errors.js";
import { IlinkClient } from "../../core/ilink-client.js";
import { resolveSendAccount } from "../../core/send-text.js";

// 通道启动时通知 iLink 后端对齐在线状态（官方 openclaw-weixin 插件
// 启动时调 /ilink/bot/msg/notifystart）。2026-12-24 换绑后出现
// sendmessage ret:0 但下行静默丢弃，补上这一步对齐路由。
export async function runNotifyStartCommand(argv, context) {
  const flags = parseCliArgs(argv);
  const account = await resolveSendAccount(
    context.config.stateDir,
    flags.account === true ? undefined : flags.account
  );
  const client = context.client ?? new IlinkClient({
    baseUrl: account.baseUrl ?? context.config.baseUrl,
    channelVersion: context.config.channelVersion
  });
  const result = await client.postJson(
    "/ilink/bot/msg/notifystart",
    { base_info: { channel_version: context.config.channelVersion ?? "0.1.0" } },
    { token: account.token, timeoutMs: 10000 }
  );
  return cliSuccess({ notifyStart: true, ret: result?.ret ?? null });
}
