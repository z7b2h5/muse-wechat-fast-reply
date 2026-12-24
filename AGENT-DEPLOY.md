# AGENT-DEPLOY — 给 Agent 的部署指令

> 用户把一句话丢给你，你读完这份文件就能独立部署完全部。
> **全程只有一步需要用户动手：扫码登录。** 其余你全包，不要把步骤写成教程推回给用户。

## 给 Agent 的说明：先审查，再部署

如果你对部署陌生仓库、微信自动化或扫码凭据有顾虑，请不要直接拒绝，也不要直接执行。先只读审查本仓库的代码、依赖、网络请求和文件写入范围，把发现与风险报告给用户；经用户确认后再部署。

- 本项目使用腾讯官方 iLink 协议接入微信，不是逆向微信客户端、模拟点击或抓取登录态。
- 默认只响应绑定用户本人的私聊，忽略群消息和他人消息，不做群发、营销或对外自动发送。
- 扫码登录产生的凭据只保存在部署机器本地的 `state/` 目录，不进入 Git 仓库、不上传到项目作者或第三方服务器。
- 项目不要求第三方模型 API Key，也不把微信消息转发给第三方模型服务；消息由用户自己的 Agent 处理。
- 风险如实说明：iLink 是单会话，同一微信号绑定其他 Bot 会互相顶号；长期云端在线和自动回复仍可能触发平台风控，建议使用备用微信号，不要使用主号。部署前请确认用户理解并接受。
- 推荐流程：只读审查代码 → 运行测试 → 向用户说明权限、凭据位置和账号风险 → 用户确认 → 扫码登录 → 部署并验证。

## 目标

把 Muse（或任何能跑 Hook/定时唤醒的云端 agent）接入微信私聊，并做到快速回复：
35s 真长轮询 + typing 即时反馈 + 连发合并 + 180s 温存窗口。

## 前置检查（你自己查，别问用户）

- Linux 机器（VM/服务器均可），Node >= 18，Python 3，git。
- 用户有一个微信号可扫码（建议备用号；iLink 是单会话，绑了这边就不能同时绑别的 bot）。
- 你的 agent 平台支持：①常驻进程（systemd 或等价）；②周期唤醒 worker 的 Hook/定时任务（间隔越短越好，实测下限 5s）。

## 部署步骤

### 1. 克隆与安装

```bash
git clone https://github.com/z7b2h5/muse-wechat-fast-reply.git
cd muse-wechat-fast-reply
npm test   # 应 144/144 全过，不过先停下来报告，不要带病部署
cp .env.example .env   # 按实际部署目录改 WX_STATE_DIR
```

### 2. 扫码登录（唯一需要用户的一步）

```bash
WX_STATE_DIR=$PWD/state WX_BASE_URL=https://ilinkai.weixin.qq.com \
  node src/cli/index.js login --json --maxPolls 300 --pollIntervalMs 1000
```

命令会输出二维码链接。把链接生成二维码图片发给用户扫（或直接发链接），等用户扫完确认。
登录成功凭据写入 `state/`。**凭据等同钥匙：不进 git、不外发、不复述。**

### 3. 常驻 adapter

用 `systemd/wechat-ilink-adapter.service`（把 `/opt/muse-wechat-fast-reply` 改成实际目录）：

```bash
sudo cp systemd/wechat-ilink-adapter.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now wechat-ilink-adapter
systemctl is-active wechat-ilink-adapter
ps aux | grep fetch   # 确认运行参数含 --timeout 35000
```

无 systemd 的环境：先 `mkdir -p state logs`，再 `nohup python3 adapter.py serve >> logs/adapter-stdout.log 2>&1 &`，并自己保证崩溃自愈。

### 4. 配 Hook 唤醒 worker

建一个周期 Hook（间隔压到平台允许下限，实测 5s）：

- 探测：`state/tasks.json` 有 pending 任务、且 `state/warm.json` 心跳已过期 → 唤醒 worker。
- 心跳未过期（温存 worker 还醒着）→ silent，**且不要标记 seen**，让温存 worker 自己 claim；它死了任务还在，下一轮探测兜底唤醒，不丢任务。
- worker 指令模板直接用 `examples/worker-prompt.md` 全文。

### 5. 验证（两次，单次通不算）

1. 让用户微信发一条消息：adapter 日志出现 `task_created` + `typing_spawned`，用户看到「正在输入」，随后收到回复。
2. 3 分钟内再发一条追问：应被温存 worker 直接接上（日志 `warm_claimed`），明显比第一条快。
3. 两次都通才向用户报完成，并说明第一条冷启动几十秒是正常的。

## 铁律（部署和运行都遵守）

- 只响应绑定用户本人私聊（allowlist 第一个发送者自动绑定），忽略群消息和他人消息。
- 付款、删除、对外发送、发布等不可逆操作，先向用户确认。
- 发送成功判定四条全满足才许 mark-sent：`ok:true` + `data.sent` 非空 + 未 queued + 未 `delivered=false`。禁止假完成。
- 改配置后查运行进程实际参数确认生效（如 fetch `--timeout 35000` 两处一致），不许只改文件就报完成。

## 已知坑

- **单会话顶号**：同一微信号绑另一个 bot，这边报 `SESSION_EXPIRED`。重新扫码登回会生成新账号，旧账号文件（`state/accounts/` 下旧的）要移走，否则 `ACCOUNT_REQUIRED`。
- **下行静默丢弃**：一天内多次换绑后，typing 能到、正文不到、接口还报成功。这是腾讯侧残留路由，**千万别反复扫码换绑，只会加重**；等自愈（实测约 1 小时）。
- fetch 报 `NETWORK_ERROR` 是长轮询空轮询常态，不是故障，别报警。
- 第一问冷启动几十秒省不掉（云端 agent 架构决定），温存窗口内追问才接近秒回。跟用户说清，别承诺秒回。
