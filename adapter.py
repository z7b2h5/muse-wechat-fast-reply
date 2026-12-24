#!/usr/bin/env python3
"""wechat-ilink-bridge 适配器：把 wxb fetch 的新消息转成任务文件，供 Hook 唤醒工作 agent。

只负责收消息和写任务，不负责发送。发送由工作 agent 用 `wxb send` 完成。
Python 标准库，无第三方依赖。

用法：
  adapter.py serve [--once]            循环 fetch 并写 tasks.json（默认无限循环）
  adapter.py --dry-run --input-file <假 fetch JSON> [--state-dir <目录>]
                                       离线测试转换逻辑，不调 node、不联网
  adapter.py claim --by <名字>         领最早的一条 pending 任务（语义同旧桥接）
  adapter.py wait-next [--timeout 180]  温存窗口：轮询等下一条 pending 并原子 claim，
                                       超时退出码 3；期间写 state/warm.json 心跳，
                                       Hook 见心跳未过期不重复唤醒（且不标记 seen）
  adapter.py complete --message-id <id> --result-file <文件> [--failed]
                                       写执行结果，成功则状态变为 ready_to_send

任务文件：state/tasks.json，格式与旧桥接 ~/workspace/wechat-bridge/state/tasks.json 兼容。
去重：state/seen.json（message_id 持久化）。
allowlist：state/allowlist.json，第一个发送者写入，之后只接受该发送者。
单实例：state/adapter.lock（fcntl flock，进程退出自动释放）。
日志：logs/adapter.log，只记脱敏元数据，不记 token 或完整聊天内容。
"""
import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time

DEPLOY_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_STATE_DIR = os.path.join(DEPLOY_DIR, "state")
LOGS_DIR = os.path.join(DEPLOY_DIR, "logs")

WX_ENV = {
    "WX_STATE_DIR": DEFAULT_STATE_DIR,
    "WX_CHANNEL_VERSION": "3.0.0-beta-1/wxb-0.2.0",
    "WX_BASE_URL": "https://ilinkai.weixin.qq.com",
    "WX_FETCH_TIMEOUT_MS": "35000",
}

STALE_LOCK_SECONDS = 120
SEEN_CAP = 5000
FETCH_CMD_TIMEOUT = 120


# ---------- 小工具 ----------

def mask(user_id):
    s = str(user_id or "")
    if len(s) <= 4:
        return "***"
    return s[:4] + "..."


def log(state_dir, kind, **fields):
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": kind}
        entry.update(fields)
        with open(os.path.join(LOGS_DIR, "adapter.log"), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def atomic_write_json(path, data):
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def tasks_path(state_dir):
    return os.path.join(state_dir, "tasks.json")


def load_tasks(state_dir):
    data = load_json(tasks_path(state_dir), {"tasks": []})
    tasks = data.get("tasks") if isinstance(data, dict) else None
    return tasks if isinstance(tasks, list) else []


def save_tasks(state_dir, tasks):
    atomic_write_json(tasks_path(state_dir),
                      {"tasks": tasks, "updated_at": time.time()})


def load_seen(state_dir):
    data = load_json(os.path.join(state_dir, "seen.json"), {"seen": []})
    seen = data.get("seen") if isinstance(data, dict) else None
    return set(seen) if isinstance(seen, list) else set()


def save_seen(state_dir, seen):
    items = sorted(seen)[-SEEN_CAP:]
    atomic_write_json(os.path.join(state_dir, "seen.json"), {"seen": items})


def load_allowlist(state_dir):
    data = load_json(os.path.join(state_dir, "allowlist.json"), {})
    return data.get("allowed_user_id") if isinstance(data, dict) else None


def save_allowlist(state_dir, user_id):
    atomic_write_json(os.path.join(state_dir, "allowlist.json"),
                      {"allowed_user_id": user_id, "set_at": time.time()})


# ---------- wxb 残留锁清理 ----------

def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def cleanup_stale_locks(state_dir):
    """wxb 的账号锁（state/accounts/<id>.lock）无过期恢复，VM 被替换后会残留。
    mtime 超过 120 秒且锁里记录的进程已不在（或锁文件读不出且创建时间也很久），就删掉。
    正常 fetch/send 持锁最多约 15 秒加几次重试，不会超过 120 秒。"""
    accounts_dir = os.path.join(state_dir, "accounts")
    if not os.path.isdir(accounts_dir):
        return
    now = time.time()
    for name in os.listdir(accounts_dir):
        if not name.endswith(".lock"):
            continue
        path = os.path.join(accounts_dir, name)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if now - mtime <= STALE_LOCK_SECONDS:
            continue
        pid = None
        created_at = None
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
            pid = payload.get("pid")
            created_at = payload.get("createdAt")
        except (OSError, ValueError):
            pass
        created_age = None
        if created_at:
            try:
                created_age = now - time.mktime(time.strptime(
                    str(created_at)[:19], "%Y-%m-%dT%H:%M:%S"))
            except (ValueError, OverflowError):
                created_age = None
        if pid is not None and pid_alive(pid) and (
                created_age is None or created_age < 600):
            log(state_dir, "stale_lock_kept",
                lock=name, pid=pid, age_seconds=int(now - mtime))
            continue
        try:
            os.remove(path)
            log(state_dir, "stale_lock_removed",
                lock=name, pid=pid, age_seconds=int(now - mtime))
        except OSError:
            pass


# ---------- fetch 与转换 ----------

def run_fetch(state_dir):
    """跑一次 wxb fetch，返回解析后的 data 字典；失败返回 None。"""
    env = dict(os.environ)
    env.update(WX_ENV)
    env["WX_STATE_DIR"] = state_dir
    try:
        proc = subprocess.run(
            ["node", "src/cli/index.js", "fetch", "--json", "--timeout", "35000"],
            cwd=DEPLOY_DIR, env=env, capture_output=True, text=True,
            timeout=FETCH_CMD_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        log(state_dir, "fetch_error", error=type(e).__name__)
        return None
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        log(state_dir, "fetch_bad_output",
            exit_code=proc.returncode, stdout_len=len(proc.stdout))
        return None
    if not out.get("ok"):
        err = out.get("error") or {}
        log(state_dir, "fetch_failed",
            code=err.get("code"), message=str(err.get("message", ""))[:120])
        return None
    return out.get("data") or {}


def notify_start(state_dir):
    """通道启动时通知 iLink 后端对齐在线状态（notifystart）。
    换绑后下行可能静默丢弃（sendmessage ret:0 但不投递），
    官方插件启动时调此接口对齐路由；失败只记日志不阻塞。"""
    env = dict(os.environ); env.update(WX_ENV); env["WX_STATE_DIR"] = state_dir
    try:
        proc = subprocess.run(
            ["node", "src/cli/index.js", "notify-start", "--json"],
            cwd=DEPLOY_DIR, env=env, capture_output=True, text=True, timeout=20)
        ok = False
        try:
            ok = bool(json.loads(proc.stdout).get("ok"))
        except ValueError:
            pass
        log(state_dir, "notify_start", ok=ok, exit_code=proc.returncode)
    except (OSError, subprocess.TimeoutExpired) as e:
        log(state_dir, "notify_start_failed", error=type(e).__name__)


def process_message(state_dir, msg, account_id, seen, tasks):
    """处理一条 wxb 归一化消息。返回 (结果, message_id)。"""
    mid = str(msg.get("id") or "")
    if not mid:
        log(state_dir, "no_id", from_mask=mask(msg.get("fromUserId")))
        return "no_id", ""
    if mid in seen:
        return "duplicate", mid
    seen.add(mid)
    group_id = str(msg.get("groupId") or "")
    if group_id:
        log(state_dir, "ignored_group", message_id=mid,
            from_mask=mask(msg.get("fromUserId")), group_mask=mask(group_id))
        return "ignored_group", mid
    sender = str(msg.get("fromUserId") or "")
    allowed = load_allowlist(state_dir)
    if not allowed:
        if not sender:
            log(state_dir, "ignored_no_sender", message_id=mid)
            return "ignored_no_sender", mid
        save_allowlist(state_dir, sender)
        log(state_dir, "allowlist_set", from_mask=mask(sender))
        allowed = sender
    if sender != allowed:
        log(state_dir, "ignored_sender", message_id=mid, from_mask=mask(sender))
        return "ignored_sender", mid
    text = msg.get("text") or ""
    items = msg.get("items") or []
    has_non_text = (msg.get("type") != "text") or any(
        (item or {}).get("kind") not in ("text",) for item in items)
    task = {
        "message_id": mid,
        "from_user_id": sender,
        "account_id": account_id,
        "to_user_id": str(msg.get("toUserId") or ""),
        "session_id": str(msg.get("sessionId") or ""),
        "text": text,
        "has_non_text": bool(has_non_text),
        "source": "wechat-ilink",
        "received_at": time.time(),
        "status": "pending",
    }
    tasks.append(task)
    log(state_dir, "task_created", message_id=mid, from_mask=mask(sender),
        text_len=len(text), has_non_text=bool(has_non_text))
    return "accepted", mid


def spawn_typing(state_dir, account_id, user_id):
    """收到绑定用户消息后立即发「正在输入」，异步不阻塞 fetch 循环。"""
    if not account_id or not user_id:
        return
    env = dict(os.environ); env.update(WX_ENV); env["WX_STATE_DIR"] = state_dir
    try:
        subprocess.Popen(
            ["node", "src/cli/index.js", "typing", "--account", account_id,
             "--user", user_id, "--json"],
            cwd=DEPLOY_DIR, env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log(state_dir, "typing_spawned", from_mask=mask(user_id))
    except OSError as e:
        log(state_dir, "typing_spawn_failed", error=type(e).__name__)


def process_fetch_output(state_dir, data):
    """处理一次 fetch 的 data，返回各结果的计数。"""
    os.makedirs(state_dir, exist_ok=True)
    account_id = str(data.get("accountId") or "")
    messages = data.get("messages") or []
    seen = load_seen(state_dir)
    counts = {}
    with tasks_lock(state_dir):
        tasks = load_tasks(state_dir)
        for msg in messages:
            result, _ = process_message(state_dir, msg, account_id, seen, tasks)
            counts[result] = counts.get(result, 0) + 1
        save_seen(state_dir, seen)
        save_tasks(state_dir, tasks)
    if counts.get("accepted") and os.path.abspath(state_dir) == os.path.abspath(DEFAULT_STATE_DIR):
        # accepted 只可能是 allowlist 绑定用户（process_message 已过滤）
        accepted = [t for t in tasks if t.get("status") == "pending"]
        if accepted:
            spawn_typing(state_dir, account_id, accepted[-1].get("from_user_id"))
    return counts


# ---------- claim / complete（语义同旧桥接） ----------

class tasks_lock:
    """tasks.json 读-改-写互斥锁：温存 worker 与 Hook 新唤醒 worker 并发 claim 时
    保证同一任务只被领一次。fcntl flock，进程退出自动释放。"""
    def __init__(self, state_dir):
        self.path = os.path.join(state_dir, "tasks.lock")
        self.f = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.f = open(self.path, "w", encoding="utf-8")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self.f:
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()
        return False


def _claim_locked(state_dir, by):
    """在 tasks_lock 内调用。领到返回任务 dict（已落盘），没有返回 None。"""
    tasks = load_tasks(state_dir)
    for t in tasks:
        if t.get("status") == "pending":
            # 连发合并：同一发送者其余 pending 一并领走，文本按序拼接
            merged = [o for o in tasks if o is not t
                      and o.get("status") == "pending"
                      and o.get("from_user_id") == t.get("from_user_id")]
            if merged:
                parts = [t.get("text") or ""] + [o.get("text") or "" for o in merged]
                t["text"] = "\n".join(x for x in parts if x)
                t["has_non_text"] = bool(t.get("has_non_text")) or any(
                    o.get("has_non_text") for o in merged)
                t["merged_message_ids"] = [o.get("message_id") for o in merged]
                for o in merged:
                    o["status"] = "merged"
                    o["merged_into"] = t.get("message_id")
            t["status"] = "executing"
            t["claimed_at"] = time.time()
            t["claimed_by"] = by
            save_tasks(state_dir, tasks)
            return t
    return None


def cmd_claim(state_dir, by):
    os.makedirs(state_dir, exist_ok=True)
    with tasks_lock(state_dir):
        task = _claim_locked(state_dir, by)
    if task is None:
        print(json.dumps({"task": None, "message": "没有待执行任务。"},
                         ensure_ascii=False))
        return 3
    print(json.dumps(task, ensure_ascii=False))
    return 0


# ---------- 温存窗口 ----------

WARM_PROCESSING_GRACE = 900  # claim 后心跳宽限：worker 处理期间 Hook 不重复唤醒


def _warm_path(state_dir):
    return os.path.join(state_dir, "warm.json")


def _write_warm(state_dir, by, until):
    atomic_write_json(_warm_path(state_dir),
                      {"by": by, "pid": os.getpid(), "until": until,
                       "updated_at": time.time()})


def _clear_warm(state_dir):
    try:
        os.remove(_warm_path(state_dir))
    except OSError:
        pass


def cmd_wait_next(state_dir, by, timeout, interval):
    """温存窗口：轮询 tasks.json，有 pending 立即原子 claim 并输出任务 JSON；
    超时输出 {"task": null} 退出码 3。期间维护 warm.json 心跳供 Hook 判断。"""
    os.makedirs(state_dir, exist_ok=True)
    deadline = time.time() + timeout
    log(state_dir, "warm_wait_start", by=by, timeout=timeout)
    while True:
        with tasks_lock(state_dir):
            task = _claim_locked(state_dir, by)
            if task is not None:
                _write_warm(state_dir, by,
                            time.time() + WARM_PROCESSING_GRACE)
        if task is not None:
            log(state_dir, "warm_claimed", by=by,
                message_id=task.get("message_id"))
            print(json.dumps(task, ensure_ascii=False))
            return 0
        remaining = deadline - time.time()
        if remaining <= 0:
            _clear_warm(state_dir)
            log(state_dir, "warm_timeout", by=by, timeout=timeout)
            print(json.dumps({"task": None, "message": "温存窗口超时，无新任务。"},
                             ensure_ascii=False))
            return 3
        _write_warm(state_dir, by, deadline)
        time.sleep(min(interval, remaining))


def cmd_complete(state_dir, message_id, result_file, result_text, failed):
    os.makedirs(state_dir, exist_ok=True)
    tasks = load_tasks(state_dir)
    for t in tasks:
        if str(t.get("message_id")) == str(message_id):
            result = ""
            if result_file:
                with open(result_file, encoding="utf-8") as f:
                    result = f.read()
            elif result_text is not None:
                result = result_text
            if failed:
                t["status"] = "failed"
                t["error"] = result or "执行失败（未提供原因）"
            else:
                t["status"] = "ready_to_send"
                t["result"] = result
                outbox = os.path.join(state_dir, "outbox")
                os.makedirs(outbox, exist_ok=True)
                atomic_write_json(
                    os.path.join(outbox, "%s.json" % t["message_id"]),
                    {"message_id": t["message_id"],
                     "to_user_id": t["from_user_id"],
                     "account_id": t.get("account_id"),
                     "text": result, "status": "ready_to_send"})
            t["completed_at"] = time.time()
            save_tasks(state_dir, tasks)
            print(json.dumps({"message_id": t["message_id"],
                              "status": t["status"]}, ensure_ascii=False))
            return 0
    print(json.dumps({"ok": False, "message": "找不到任务 %s" % message_id},
                     ensure_ascii=False))
    return 1


def cmd_mark_sent(state_dir, message_id):
    os.makedirs(state_dir, exist_ok=True)
    tasks = load_tasks(state_dir)
    for t in tasks:
        if str(t.get("message_id")) == str(message_id):
            t["status"] = "sent"
            t["sent_at"] = time.time()
            save_tasks(state_dir, tasks)
            print(json.dumps({"message_id": t["message_id"],
                              "status": t["status"]}, ensure_ascii=False))
            return 0
    print(json.dumps({"ok": False, "message": "找不到任务 %s" % message_id},
                     ensure_ascii=False))
    return 1


def cmd_typing_loop(state_dir, account_id, user_id, seconds, interval):
    """长任务期间周期性续「正在输入」。worker 后台启动，seconds 到期自停；
    只对真实 state 目录生效，dry-run 目录直接退出防误发。"""
    if os.path.abspath(state_dir) != os.path.abspath(DEFAULT_STATE_DIR):
        print(json.dumps({"typing_loop": False, "reason": "dry_run_state"},
                         ensure_ascii=False))
        return 0
    deadline = time.time() + seconds
    sent = 0
    while time.time() < deadline:
        spawn_typing(state_dir, account_id, user_id)
        sent += 1
        time.sleep(min(interval, max(0, deadline - time.time())))
    print(json.dumps({"typing_loop": True, "sent": sent}, ensure_ascii=False))
    return 0


# ---------- 主循环 ----------

def acquire_lock(state_dir):
    os.makedirs(state_dir, exist_ok=True)
    lock_path = os.path.join(state_dir, "adapter.lock")
    f = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("另一个适配器实例正在运行，退出。", file=sys.stderr)
        return None
    f.write(str(os.getpid()))
    f.flush()
    return f


def serve(state_dir, once):
    lock = acquire_lock(state_dir)
    if lock is None:
        return 2
    pid_path = os.path.join(state_dir, "adapter.pid")
    stop = {"flag": False}

    def _handler(signum, frame):
        stop["flag"] = True

    old_term = signal.signal(signal.SIGTERM, _handler)
    old_int = signal.signal(signal.SIGINT, _handler)
    try:
        with open(pid_path, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        log(state_dir, "adapter_started", pid=os.getpid())
        notify_start(state_dir)
        while not stop["flag"]:
            cleanup_stale_locks(state_dir)
            data = run_fetch(state_dir)
            if data is not None:
                counts = process_fetch_output(state_dir, data)
                if counts:
                    log(state_dir, "fetch_counts", **counts)
            else:
                time.sleep(5)
            if once:
                break
            if stop["flag"]:
                break
            time.sleep(0.2)
        return 0
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)
        try:
            os.remove(pid_path)
        except OSError:
            pass
        log(state_dir, "adapter_stopped", pid=os.getpid())


def main(argv=None):
    parser = argparse.ArgumentParser(description="wechat-ilink-bridge 适配器")
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve")
    p_serve.add_argument("--once", action="store_true")
    p_serve.add_argument("--state-dir", default=DEFAULT_STATE_DIR)

    p_dry = sub.add_parser("dry-run")
    p_dry.add_argument("--input-file", required=True)
    p_dry.add_argument("--state-dir", required=True)

    p_claim = sub.add_parser("claim")
    p_claim.add_argument("--by", default="muse-worker-hook")
    p_claim.add_argument("--state-dir", default=DEFAULT_STATE_DIR)

    p_complete = sub.add_parser("complete")
    p_complete.add_argument("--message-id", required=True)
    p_complete.add_argument("--result-file")
    p_complete.add_argument("--result")
    p_complete.add_argument("--failed", action="store_true")
    p_complete.add_argument("--state-dir", default=DEFAULT_STATE_DIR)

    p_wait = sub.add_parser("wait-next")
    p_wait.add_argument("--by", default="muse-worker-hook")
    p_wait.add_argument("--timeout", type=float, default=180)
    p_wait.add_argument("--interval", type=float, default=3)
    p_wait.add_argument("--state-dir", default=DEFAULT_STATE_DIR)

    p_typing = sub.add_parser("typing-loop")
    p_typing.add_argument("--account", required=True)
    p_typing.add_argument("--user", required=True)
    p_typing.add_argument("--seconds", type=float, default=600)
    p_typing.add_argument("--interval", type=float, default=20)
    p_typing.add_argument("--state-dir", default=DEFAULT_STATE_DIR)

    p_sent = sub.add_parser("mark-sent")
    p_sent.add_argument("--message-id", required=True)
    p_sent.add_argument("--state-dir", default=DEFAULT_STATE_DIR)

    args = parser.parse_args(argv)
    if args.command == "serve":
        return serve(args.state_dir, args.once)
    if args.command == "dry-run":
        with open(args.input_file, encoding="utf-8") as f:
            data = json.load(f)
        counts = process_fetch_output(args.state_dir, data)
        print(json.dumps(counts, ensure_ascii=False))
        return 0
    if args.command == "mark-sent":
        return cmd_mark_sent(args.state_dir, args.message_id)
    if args.command == "claim":
        return cmd_claim(args.state_dir, args.by)
    if args.command == "wait-next":
        return cmd_wait_next(args.state_dir, args.by, args.timeout, args.interval)
    if args.command == "typing-loop":
        return cmd_typing_loop(args.state_dir, args.account, args.user,
                               args.seconds, args.interval)
    if args.command == "complete":
        return cmd_complete(args.state_dir, args.message_id,
                            args.result_file, args.result, args.failed)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
