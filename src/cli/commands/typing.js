import { parseCliArgs } from "../../config/load-config.js";
import { cliSuccess, WxbError } from "../../core/errors.js";
import { IlinkClient } from "../../core/ilink-client.js";
import { resolveSendAccount } from "../../core/send-text.js";
import { resolveContextToken } from "../../state/context-token-store.js";

// 只发「正在输入」指示（status=1），不发消息、不持账号锁。
// 收到用户消息后由 adapter 立即调用，让用户知道已接单；
// 真正回复时 send --typing 会再走一遍 start/stop 收尾。
export async function runTypingCommand(argv, context) {
  const flags = parseCliArgs(argv);
  const stateDir = context.config.stateDir;
  const userId = flags.user === true ? undefined : flags.user;
  if (!userId) {
    throw new WxbError("TARGET_USER_REQUIRED", "typing requires --user <id>", { retryable: false });
  }
  const account = await resolveSendAccount(stateDir, flags.account === true ? undefined : flags.account);
  const contextToken = await resolveContextToken(stateDir, account.accountId, userId);
  if (!contextToken) {
    return cliSuccess({ typing: false, reason: "no_context_token" });
  }
  const client = context.client ?? new IlinkClient({
    baseUrl: account.baseUrl ?? context.config.baseUrl,
    channelVersion: context.config.channelVersion
  });
  const timeoutMs = 5000;
  const config = await client.getConfig({ token: account.token, userId, contextToken, timeoutMs });
  const typingTicket = config.typing_ticket ?? config.typingTicket
    ?? config.data?.typing_ticket ?? config.data?.typingTicket;
  if (!typingTicket) {
    return cliSuccess({ typing: false, reason: "no_typing_ticket" });
  }
  await client.sendTyping({ token: account.token, userId, typingTicket, status: 1, timeoutMs });
  return cliSuccess({ typing: true });
}
