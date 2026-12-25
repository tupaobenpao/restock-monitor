#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BABY, THE STARS SHINE BRIGHT (store.babyssb.co.jp) 补货监控

原理：调用店铺的官方 UCP/MCP 商品接口（只读），读取每个 SKU（颜色/尺码）
的 availability.available。当某个 SKU 从「无货」变成「有货」时发提醒。
不需要浏览器，不模拟点击，也不做自动下单。

用法：
  python3 monitor.py                       # 前台循环监控（Ctrl+C 停止）
  python3 monitor.py --once                # 只查一轮
  python3 monitor.py --probe <链接或handle> # 查看某商品全部 SKU 的库存
  python3 monitor.py --test-notify         # 测试通知通道
  python3 monitor.py --no-notify --once    # 只打印，不真正推送

云端版（GitHub Actions 每 5 分钟跑一次 --once）：
  推送走 Telegram，token / chat_id 从环境变量读（GitHub Secrets 注入）：
    TELEGRAM_BOT_TOKEN  TELEGRAM_CHAT_ID（多个用逗号分隔）

配置：同目录 config.json  （监控哪些商品 / 间隔 / 通知方式）
状态：同目录 state.json   （上一次的库存快照；删掉它 = 重新建立基线，不报警）
日志：同目录 monitor.log
"""

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DEFAULT_STATE_PATH = os.path.join(BASE_DIR, "state.json")
DEFAULT_LOG_PATH = os.path.join(BASE_DIR, "monitor.log")

# 店铺的 UCP/MCP 接口（脚本只调用 search_catalog 这个只读工具）
MCP_URL = "https://baby-the-stars-shine-bright.myshopify.com/api/ucp/mcp"
MCP_PROTOCOL_VERSION = "2025-06-18"
AGENT_PROFILE = "https://shopify.dev/ucp/agent-profiles/2026-08-25/valid-with-capabilities.json"
USER_AGENT = "restock-monitor/1.0 (personal use)"

ZERO_DECIMAL_CURRENCIES = {"JPY", "KRW", "VND", "CLP", "ISK"}
LOG_FILE = DEFAULT_LOG_PATH
_LAST_HEARTBEAT = 0.0


def now_str():
    return datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def log(msg, echo=True):
    """打印并追加到 monitor.log（超过 5MB 自动轮转）。"""
    line = "[%s] %s" % (now_str(), msg)
    if echo:
        print(line, flush=True)
    try:
        d = os.path.dirname(LOG_FILE)
        if d:
            os.makedirs(d, exist_ok=True)
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 5 * 1024 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".1")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ----------------------------------------------------------------------------
# UCP/MCP 接口
# ----------------------------------------------------------------------------

def mcp_call(method, params, timeout=40, retries=4):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        "User-Agent": USER_AGENT,
    }
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(MCP_URL, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            parsed = json.loads(raw)
            if "error" in parsed:
                err = parsed["error"]
                raise RuntimeError("MCP error %s: %s" % (err.get("code"), err.get("message")))
            return parsed["result"]
        except urllib.error.HTTPError as e:
            last_err = e
            wait = 5 * attempt
            if e.code == 429:
                wait = 60
                try:
                    ra = e.headers.get("Retry-After") if e.headers else None
                    if ra and ra.strip().isdigit():
                        wait = min(int(ra.strip()), 120)
                except Exception:
                    pass
                log("接口返回 429（限流），%ds 后重试（%d/%d）" % (wait, attempt, retries))
            else:
                wait = min(wait, 20)
                log("接口 HTTP %s，%ds 后重试（%d/%d）" % (e.code, wait, attempt, retries))
            if attempt < retries:
                time.sleep(wait)
        except Exception as e:  # 网络错误 / JSON 解析错误 等
            last_err = e
            if attempt < retries:
                time.sleep(min(3 * attempt, 15))
    raise RuntimeError("接口请求失败：%s" % last_err)


def search_product(handle):
    """按 handle 搜索商品，返回含全部 variants 与真实库存的商品对象；找不到返回 None。"""
    args = {
        "meta": {"ucp-agent": {"profile": AGENT_PROFILE}},
        "catalog": {
            "query": handle,
            "pagination": {"limit": 10},
            "filters": {"available": False},  # false = 无货的商品也要返回
        },
    }
    result = mcp_call("tools/call", {"name": "search_catalog", "arguments": args})
    content = result.get("content") or []
    text = None
    for c in content:
        if c.get("type") == "text" and c.get("text"):
            text = c["text"]
            break
    if not text:
        raise RuntimeError("商品接口返回为空")
    inner = json.loads(text)
    products = inner.get("products") or []
    target = handle.lower()
    for p in products:
        if (p.get("handle") or "").lower() == target:
            return p
    return None


def extract_variants(product):
    out = []
    for v in product.get("variants") or []:
        price = v.get("price") or {}
        opts = v.get("options") or []
        out.append({
            "id": v.get("id") or "",
            "title": v.get("title") or "",
            "sku": v.get("sku") or "",
            "available": bool((v.get("availability") or {}).get("available")),
            "amount": price.get("amount"),
            "currency": price.get("currency") or "JPY",
            "checkout_url": v.get("checkout_url") or "",
            "options": ["%s: %s" % (o.get("name"), o.get("label")) for o in opts],
        })
    return out


# ----------------------------------------------------------------------------
# 商品解析与过滤
# ----------------------------------------------------------------------------

def parse_handle(value):
    """从完整商品链接 / handle 里提取 handle。"""
    if isinstance(value, dict):
        value = value.get("url") or value.get("handle") or ""
    s = (value or "").strip()
    m = re.search(r"/products/([A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    return s.strip("/").split("/")[-1] if s else ""


def variant_matches(v, item):
    """
    可选过滤：item["only"] 里的关键词必须【全部】出现在 SKU 名称里；
    item["exclude"] 里的关键词出现任意一个就跳过。
    关键词不区分大小写。列表为空 = 不过滤（该商品所有 SKU 都看）。
    """
    # 指定 variant_ids（在 Telegram 里点按钮选的）：只盯名单里的 SKU
    vids = item.get("variant_ids") or []
    if vids and (v.get("id") or "") not in vids:
        return False
    hay = " ".join([v.get("title", "")] + v.get("options", [])).lower()
    only = [str(k).lower() for k in (item.get("only") or []) if k]
    exclude = [str(k).lower() for k in (item.get("exclude") or []) if k]
    if only and not all(k in hay for k in only):
        return False
    if exclude and any(k in hay for k in exclude):
        return False
    return True


def fmt_price(amount, currency):
    if amount is None:
        return ""
    currency = currency or "JPY"
    if currency in ZERO_DECIMAL_CURRENCIES:
        if currency == "JPY":
            return "¥%s" % format(int(amount), ",")
        return "%s %s" % (format(int(amount), ","), currency)
    return "%s %.2f" % (currency, amount / 100.0)


# ----------------------------------------------------------------------------
# 状态 / 配置
# ----------------------------------------------------------------------------

def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        raise ValueError("config.json 顶层应该是一个对象")
    return cfg


def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
        if isinstance(state, dict):
            state.setdefault("products", {})
            return state
    except (OSError, ValueError):
        pass
    return {"products": {}}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ----------------------------------------------------------------------------
# 通知
# ----------------------------------------------------------------------------

def notify_macos(title, message, sound="Glass"):
    script = (
        "on run argv\n"
        "  display notification (item 1 of argv) with title (item 2 of argv) sound name (item 3 of argv)\n"
        "end run"
    )
    subprocess.run(
        ["osascript", "-e", script, message, title, sound],
        check=True, timeout=15, capture_output=True, text=True,
    )


def notify_bark(bark_url, title, body, url=None):
    payload = {"title": title, "body": body, "group": "裙子补货", "sound": "bell"}
    if url:
        payload["url"] = url
    req = urllib.request.Request(
        bark_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 400:
            raise RuntimeError("HTTP %s" % resp.status)


def notify_wecom(webhook_url, title, body):
    payload = {"msgtype": "text", "text": {"content": "%s\n%s" % (title, body)}}
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status >= 400:
            raise RuntimeError("HTTP %s" % resp.status)


def notify_telegram(token, chat_ids, title, body, url=None):
    text = "%s\n%s" % (title, body)
    last_err = None
    for chat_id in chat_ids:
        payload = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": False,
        }
        if url:
            payload["link_preview_options"] = {"url": url, "prefer_large_media": True}
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendMessage" % token,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            if not data.get("ok"):
                raise RuntimeError(data.get("description") or "telegram error")
        except Exception as e:
            last_err = e
            continue
    if last_err is not None:
        raise last_err


def send_alert(cfg, alert, dry_run=False):
    notify_cfg = cfg.get("notify") or {}
    if dry_run:
        log("[dry-run 不推送] %s | %s" % (alert["title"], alert["message"].replace("\n", " | ")))
        return
    if notify_cfg.get("macos") and sys.platform == "darwin":
        try:
            notify_macos(alert["title"], alert["message"], notify_cfg.get("sound") or "Glass")
            log("已发送 macOS 通知")
        except Exception as e:
            log("macOS 通知失败：%s" % e)
    bark = (notify_cfg.get("bark_url") or "").strip()
    if bark:
        try:
            notify_bark(bark, alert["title"], alert["message"], alert.get("url"))
            log("已发送 Bark 推送")
        except Exception as e:
            log("Bark 推送失败：%s" % e)
    wecom = (notify_cfg.get("wecom_webhook") or "").strip()
    if wecom:
        try:
            notify_wecom(wecom, alert["title"], alert["message"])
            log("已发送企业微信推送")
        except Exception as e:
            log("企业微信推送失败：%s" % e)
    tg_enabled = notify_cfg.get("telegram", False)
    if tg_enabled:
        token = (os.environ.get("TELEGRAM_BOT_TOKEN") or notify_cfg.get("telegram_bot_token") or "").strip()
        raw_ids = (os.environ.get("TELEGRAM_CHAT_ID") or notify_cfg.get("telegram_chat_id") or "")
        chat_ids = [x.strip() for x in str(raw_ids).split(",") if x.strip()]
        if not token or not chat_ids:
            log("Telegram 未配置（缺 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID），跳过推送")
        else:
            try:
                notify_telegram(token, chat_ids, alert["title"], alert["message"], alert.get("url"))
                log("已发送 Telegram 推送（%d 个会话）" % len(chat_ids))
            except Exception as e:
                log("Telegram 推送失败：%s" % e)


# ----------------------------------------------------------------------------
# 一轮检查
# ----------------------------------------------------------------------------

def build_alert(product_title, product_url, note, restocked, fresh):
    lines = []
    for v in restocked:
        lines.append("补货了！%s（%s）" % (v["title"], fmt_price(v["amount"], v["currency"])))
    for v in fresh:
        lines.append("新上架 SKU：%s（%s）" % (v["title"], fmt_price(v["amount"], v["currency"])))
    if note:
        lines.append("备注：%s" % note)
    lines.append("商品：%s" % product_title)
    lines.append("链接：%s" % product_url)
    return {
        "title": "裙子补货提醒",
        "message": "\n".join(lines),
        "url": product_url,
        "product": product_title,
    }


def poll_once(cfg, state, state_path, dry_run=False):
    global _LAST_HEARTBEAT
    products = cfg.get("products") or []
    if not products:
        log("config.json 里还没有要监控的商品（products 是空的）")
        state["updated_at"] = now_str()
        save_state(state_path, state)
        return []
    base = state.setdefault("products", {})
    alerts = []
    ok_count = 0
    for idx, raw_item in enumerate(products):
        item = raw_item if isinstance(raw_item, dict) else {"url": raw_item}
        if item.get("enabled") is False:
            continue
        handle = parse_handle(item)
        if not handle:
            log("无法解析这个商品条目：%r" % (raw_item,))
            continue
        note = item.get("note") or ""
        try:
            product = search_product(handle)
        except Exception as e:
            log("[%s] 查询失败：%s" % (handle, e))
        else:
            if product is None:
                log("[%s] 暂时查不到这个商品（可能已下架/隐藏），保持上次状态" % handle)
            else:
                ok_count += 1
                variants = extract_variants(product)
                title = product.get("title") or handle
                url = product.get("url") or ("https://store.babyssb.co.jp/products/%s" % handle)
                prev_entry = base.get(handle)
                new_variants = {}
                for v in variants:
                    new_variants[v["id"]] = {
                        "title": v["title"],
                        "available": v["available"],
                        "amount": v["amount"],
                        "currency": v["currency"],
                    }
                if prev_entry is None:
                    # 第一次见到这个商品：只建立基线，不报警
                    watched = [v for v in variants if variant_matches(v, item)]
                    avail = [v for v in watched if v["available"]]
                    log("[%s] 已建立基线：%s（监测 %d 个 SKU，当前有货 %d 个）"
                        % (handle, title, len(watched), len(avail)))
                else:
                    prev_variants = prev_entry.get("variants") or {}
                    restocked = []
                    fresh = []
                    for v in variants:
                        if not variant_matches(v, item):
                            continue
                        old = prev_variants.get(v["id"])
                        if v["available"]:
                            if old is not None and not old.get("available"):
                                restocked.append(v)
                            elif old is None:
                                fresh.append(v)
                    if restocked or fresh:
                        alerts.append(build_alert(title, url, note, restocked, fresh))
                        names = ", ".join(v["title"] for v in restocked + fresh)
                        log("[%s] 发现库存变化：%s -> %s" % (handle, title, names))
                base[handle] = {
                    "title": title,
                    "url": url,
                    "variants": new_variants,
                    "checked_at": now_str(),
                }
        if idx < len(products) - 1:
            time.sleep(1.0)  # 多个商品之间稍微歇一下，别刷太快

    state["updated_at"] = now_str()
    save_state(state_path, state)
    for alert in alerts:
        send_alert(cfg, alert, dry_run=dry_run)

    # 心跳：每 30 分钟在日志里留一行，方便确认脚本还活着
    if time.time() - _LAST_HEARTBEAT >= 1800:
        _LAST_HEARTBEAT = time.time()
        log("心跳：本轮检查 %d/%d 个商品正常，发现 %d 条新提醒"
            % (ok_count, len([p for p in products]), len(alerts)))
    return alerts


# ----------------------------------------------------------------------------
# 命令行入口
# ----------------------------------------------------------------------------

def cmd_probe(value):
    handle = parse_handle(value)
    if not handle:
        print("用法：python3 monitor.py --probe <商品链接或 handle>")
        return 1
    try:
        product = search_product(handle)
    except Exception as e:
        print("查询失败：%s" % e)
        return 1
    if not product:
        print("没查到商品：%s" % handle)
        return 1
    variants = extract_variants(product)
    print("商品：%s" % (product.get("title") or ""))
    print("handle：%s" % (product.get("handle") or ""))
    print("链接：%s" % (product.get("url") or ""))
    print("共 %d 个 SKU：" % len(variants))
    for i, v in enumerate(variants, 1):
        flag = "有货" if v["available"] else "无货"
        print("  %2d. [%s] %s  %s" % (i, flag, v["title"], fmt_price(v["amount"], v["currency"])))
    return 0


def main():
    global LOG_FILE
    ap = argparse.ArgumentParser(description="store.babyssb.co.jp 补货监控")
    ap.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="配置文件路径")
    ap.add_argument("--state", default=DEFAULT_STATE_PATH, help="状态文件路径")
    ap.add_argument("--once", action="store_true", help="只检查一轮就退出")
    ap.add_argument("--probe", metavar="URL_OR_HANDLE", help="查看某商品全部 SKU 的库存")
    ap.add_argument("--test-notify", action="store_true", help="发一条测试通知")
    ap.add_argument("--no-notify", action="store_true", help="只打印提醒，不真正推送")
    args = ap.parse_args()

    LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(args.state)), "monitor.log")

    if args.probe:
        sys.exit(cmd_probe(args.probe))

    if args.test_notify:
        try:
            cfg = load_config(args.config)
        except Exception as e:
            log("读取配置失败：%s" % e)
            sys.exit(1)
        send_alert(cfg, {
            "title": "裙子补货监控 · 测试",
            "message": "通知通道正常，收到这条就说明补货时能提醒到你。",
            "url": "",
        }, dry_run=args.no_notify)
        sys.exit(0)

    if args.once:
        try:
            cfg = load_config(args.config)
        except Exception as e:
            log("读取配置失败：%s" % e)
            sys.exit(1)
        state = load_state(args.state)
        alerts = poll_once(cfg, state, args.state, dry_run=args.no_notify)
        log("本轮结束：%d 条新提醒" % len(alerts))
        sys.exit(0)

    # 循环模式
    log("监控启动（Ctrl+C 或关掉终端可停止）")
    while True:
        cfg = None
        try:
            cfg = load_config(args.config)
            state = load_state(args.state)
            poll_once(cfg, state, args.state, dry_run=args.no_notify)
        except KeyboardInterrupt:
            log("收到中断，监控停止")
            break
        except Exception as e:
            log("本轮出错（下轮继续）：%s" % e)
        try:
            interval = int((cfg or {}).get("interval_seconds") or 60)
        except (TypeError, ValueError):
            interval = 60
        interval = max(10, interval)
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            log("收到中断，监控停止")
            break


if __name__ == "__main__":
    main()
