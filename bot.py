#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram 交互机器人：在 Telegram 里自己选择要盯哪件裙子 / 哪些颜色尺码。

由 GitHub Actions 定时触发（每 5 分钟）：
  - 处理朋友发来的指令（/add /list /del /stock …）
  - 如果还有「选 SKU」的会话没点完，就在本次运行里长轮询最多 BOT_ALIVE_SECONDS 秒，
    这样朋友点按钮时能立刻有反应（不用等下一轮定时）

指令：
  /add <商品链接>   查商品，弹出按钮选要盯的 SKU（✅=盯 ⬜=不盯）
  /list             看正在监控哪些商品
  /stock            看每个被盯 SKU 现在的库存
  /del <序号或链接>  删除一个商品
  /test             发一条测试消息
  /help             帮助
"""
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import monitor

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(BASE_DIR, "state.json")
TG_STATE_PATH = os.path.join(BASE_DIR, "tg_state.json")

MAX_SKUS_SHOWN = 80  # 一个商品 SKU 太多时只展示前 N 个


# ----------------------------------------------------------------------------
# Telegram API
# ----------------------------------------------------------------------------

def tg_api(method, payload=None, timeout=30):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("缺 TELEGRAM_BOT_TOKEN")
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            d = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            raise RuntimeError("HTTP %s" % e.code)
        raise RuntimeError("telegram %s: %s" % (method, d.get("description") or e.code))
    if not d.get("ok"):
        raise RuntimeError("telegram %s: %s" % (method, d.get("description")))
    return d.get("result")


def send(chat_id, text, keyboard=None, reply_to=None):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    if keyboard is not None:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    return tg_api("sendMessage", payload)


def edit(chat_id, message_id, text, keyboard=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if keyboard is not None:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    try:
        return tg_api("editMessageText", payload)
    except Exception:
        # 内容没变化 / 消息太老 等情况：至少试着把按钮换掉
        if keyboard is not None:
            try:
                tg_api("editMessageReplyMarkup", {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "reply_markup": {"inline_keyboard": keyboard},
                })
            except Exception:
                pass
        return None


def answer_cb(cq_id, text=None):
    payload = {"callback_query_id": cq_id}
    if text:
        payload["text"] = text
    try:
        tg_api("answerCallbackQuery", payload)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# tg_state.json（offset + 进行中的选择会话）
# ----------------------------------------------------------------------------

def load_tg_state():
    try:
        with open(TG_STATE_PATH, "r", encoding="utf-8") as f:
            s = json.load(f)
        if isinstance(s, dict):
            s.setdefault("offset", 0)
            s.setdefault("sessions", {})
            return s
    except (OSError, ValueError):
        pass
    return {"offset": 0, "sessions": {}}


def save_tg_state(s):
    tmp = TG_STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, TG_STATE_PATH)


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


# ----------------------------------------------------------------------------
# 文本/键盘
# ----------------------------------------------------------------------------

HELP_TEXT = (
    "裙子补货监控机器人\n"
    "\n"
    "/add 商品链接 — 添加要盯的裙子，然后点按钮选颜色/尺码\n"
    "/list — 看正在监控哪些商品\n"
    "/stock — 看每个被盯 SKU 现在有没有货\n"
    "/del 序号或链接 — 删除一个商品\n"
    "/test — 发一条测试消息\n"
    "/help — 显示这份帮助\n"
    "\n"
    "也可以直接把商品链接发给我（store.babyssb.co.jp/products/...），等同 /add。\n"
    "只在「无货 → 有货」时提醒，第一次添加只建基线不报警。"
)


def variant_label(v):
    return v.get("title") or " / ".join(v.get("options") or []) or (v.get("sku") or v.get("id") or "SKU")


def session_text(sess):
    n = len(sess["variants"])
    sel = len(sess["selected"])
    lines = [
        "商品：%s" % (sess.get("title") or sess.get("handle")),
        "共 %d 个 SKU，已选 %d 个。" % (n, sel),
        "点按钮切换：✅=盯，⬜=不盯；选好后点「💾 保存」。",
        "（现在显示的有货/无货是查询那一刻的状态）",
    ]
    return "\n".join(lines)


def session_keyboard(sess):
    rows = []
    sel = set(sess.get("selected") or [])
    sid = sess["sid"]
    for i, v in enumerate(sess["variants"]):
        mark = "✅" if i in sel else "⬜"
        stock = "有货" if v.get("available") else "无货"
        label = "%s %d. %s · %s" % (mark, i + 1, variant_label(v), stock)
        if v.get("amount") is not None:
            label += " " + monitor.fmt_price(v.get("amount"), v.get("currency"))
        rows.append([{"text": label, "callback_data": "t:%s:%d" % (sid, i)}])
    rows.append([
        {"text": "全部选", "callback_data": "all:%s" % sid},
        {"text": "全不选", "callback_data": "none:%s" % sid},
    ])
    rows.append([
        {"text": "💾 保存（%d 个）" % len(sel), "callback_data": "save:%s" % sid},
        {"text": "取消", "callback_data": "cancel:%s" % sid},
    ])
    return rows


def new_sid(sessions):
    for _ in range(20):
        sid = "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(4))
        if sid not in sessions:
            return sid
    return "".join(random.choice("0123456789") for _ in range(6))


# ----------------------------------------------------------------------------
# 指令
# ----------------------------------------------------------------------------

URL_RE = re.compile(r"https?://[^\s]+|(?:store\.)?babyssb\.co\.jp/products/[A-Za-z0-9_-]+|/products/[A-Za-z0-9_-]+")


def cmd_add(chat_id, value, tg_state):
    handle = monitor.parse_handle(value)
    if not handle:
        send(chat_id, "用法：/add 商品链接（store.babyssb.co.jp/products/xxxxx）")
        return
    send(chat_id, "正在查询 %s …" % handle)
    try:
        product = monitor.search_product(handle)
    except Exception as e:
        send(chat_id, "查询失败：%s" % e)
        return
    if not product:
        send(chat_id, "没查到商品：%s（可能链接不对，或者商品已下架/隐藏）" % handle)
        return
    variants = monitor.extract_variants(product)
    if not variants:
        send(chat_id, "这个商品没有查到任何 SKU：%s" % handle)
        return
    truncated = False
    if len(variants) > MAX_SKUS_SHOWN:
        variants = variants[:MAX_SKUS_SHOWN]
        truncated = True
    title = product.get("title") or handle
    url = product.get("url") or ("https://store.babyssb.co.jp/products/%s" % handle)

    # 同一个商品旧的选择会话丢掉
    for sid, s in list(tg_state["sessions"].items()):
        if str(s.get("chat_id")) == str(chat_id) and s.get("handle", "").lower() == handle.lower():
            del tg_state["sessions"][sid]

    sid = new_sid(tg_state["sessions"])
    sess = {
        "sid": sid,
        "chat_id": str(chat_id),
        "handle": handle,
        "title": title,
        "url": url,
        "variants": [
            {
                "id": v.get("id") or "",
                "title": variant_label(v),
                "available": bool(v.get("available")),
                "amount": v.get("amount"),
                "currency": v.get("currency") or "JPY",
            }
            for v in variants
        ],
        "selected": list(range(len(variants))),
        "created_at": monitor.now_str(),
    }
    tg_state["sessions"][sid] = sess
    text = session_text(sess)
    if truncated:
        text += "\n⚠️ SKU 太多，只显示了前 %d 个；其余请用 /del 后手工编辑 config.json。" % MAX_SKUS_SHOWN
    msg = send(chat_id, text, keyboard=session_keyboard(sess))
    sess["message_id"] = (msg or {}).get("message_id")


def item_handle(item):
    return monitor.parse_handle(item).lower()


def cmd_list(chat_id):
    cfg = monitor.load_config(CONFIG_PATH)
    products = cfg.get("products") or []
    if not products:
        send(chat_id, "现在还没有监控任何商品。\n发 /add 商品链接 来添加。")
        return
    state = monitor.load_state(STATE_PATH)
    sp = state.get("products") or {}
    lines = ["正在监控 %d 个商品：" % len(products)]
    for i, raw in enumerate(products, 1):
        item = raw if isinstance(raw, dict) else {"url": raw}
        handle = monitor.parse_handle(item)
        entry = sp.get(handle) or {}
        title = item.get("note") or entry.get("title") or handle
        if item.get("enabled") is False:
            status = "（已停用）"
        else:
            status = ""
        vids = item.get("variant_ids") or []
        if vids:
            filter_desc = "指定 %d 个 SKU" % len(vids)
        elif item.get("only") or item.get("exclude"):
            filter_desc = "关键词过滤（only=%s exclude=%s）" % (item.get("only") or [], item.get("exclude") or [])
        else:
            filter_desc = "全部 SKU"
        lines.append("%d. %s%s\n    %s · %s\n    %s" % (
            i, title, status, handle, filter_desc,
            "https://store.babyssb.co.jp/products/%s" % handle,
        ))
    lines.append("\n删除：/del 序号；添加：/add 商品链接")
    send(chat_id, "\n".join(lines))


def cmd_stock(chat_id):
    cfg = monitor.load_config(CONFIG_PATH)
    products = cfg.get("products") or []
    if not products:
        send(chat_id, "现在还没有监控任何商品。发 /add 商品链接 来添加。")
        return
    state = monitor.load_state(STATE_PATH)
    sp = state.get("products") or {}
    lines = []
    for i, raw in enumerate(products, 1):
        item = raw if isinstance(raw, dict) else {"url": raw}
        handle = monitor.parse_handle(item)
        entry = sp.get(handle) or {}
        variants = entry.get("variants") or {}
        title = item.get("note") or entry.get("title") or handle
        if not variants:
            lines.append("%d. %s：还没检查过（下一轮定时任务会建基线）" % (i, title))
            continue
        vids = item.get("variant_ids") or []
        watched = []
        for vid, info in variants.items():
            vv = {"id": vid, "title": info.get("title") or "", "options": [], "sku": ""}
            if vids and vid not in vids:
                continue
            if not monitor.variant_matches(vv, item):
                continue
            watched.append(info)
        avail = [w for w in watched if w.get("available")]
        lines.append("%d. %s（检查于 %s）：%d 个 SKU，有货 %d 个" % (
            i, title, entry.get("checked_at") or "?", len(watched), len(avail)))
        for w in watched:
            flag = "🟢 有货" if w.get("available") else "⚪ 无货"
            lines.append("   %s %s" % (flag, w.get("title") or ""))
    send(chat_id, "\n".join(lines))


def cmd_del(chat_id, arg):
    cfg = monitor.load_config(CONFIG_PATH)
    products = cfg.get("products") or []
    if not products:
        send(chat_id, "现在没有监控任何商品。")
        return
    if not arg:
        send(chat_id, "用法：/del 序号 或 /del 商品链接（序号看 /list）")
        return
    idx = None
    if arg.isdigit():
        n = int(arg)
        if 1 <= n <= len(products):
            idx = n - 1
    else:
        h = monitor.parse_handle(arg).lower()
        for i, raw in enumerate(products):
            it = raw if isinstance(raw, dict) else {"url": raw}
            if monitor.parse_handle(it).lower() == h:
                idx = i
                break
    if idx is None:
        send(chat_id, "没找到这个商品（序号看 /list）")
        return
    removed = products.pop(idx)
    cfg["products"] = products
    save_config(cfg)
    it = removed if isinstance(removed, dict) else {"url": removed}
    h = monitor.parse_handle(it)
    state = monitor.load_state(STATE_PATH)
    if h in (state.get("products") or {}):
        state["products"].pop(h, None)
        monitor.save_state(STATE_PATH, state)
    send(chat_id, "已删除：%s（%s）" % (it.get("note") or h, h))


def save_session(sess):
    cfg = monitor.load_config(CONFIG_PATH)
    products = cfg.setdefault("products", [])
    handle = sess["handle"]
    sel = sorted(set(sess["selected"]))
    all_idx = list(range(len(sess["variants"])))
    entry = None
    entry_idx = None
    for i, raw in enumerate(products):
        it = raw if isinstance(raw, dict) else {"url": raw}
        if monitor.parse_handle(it).lower() == handle.lower():
            if not isinstance(raw, dict):
                raw = {"url": raw}
                products[i] = raw
            entry = raw
            entry_idx = i
            break
    if entry is None:
        entry = {"url": sess["url"], "note": "", "only": [], "exclude": []}
        products.append(entry)
        entry_idx = len(products) - 1
    entry["url"] = sess["url"]
    entry.pop("enabled", None)
    if sel == all_idx:
        entry.pop("variant_ids", None)
        desc = "全部 %d 个 SKU（以后新上的 SKU 也会盯）" % len(all_idx)
    else:
        entry["variant_ids"] = [sess["variants"][i]["id"] for i in sel]
        names = ["  • " + sess["variants"][i]["title"] for i in sel[:25]]
        if len(sel) > 25:
            names.append("  • … 还有 %d 个" % (len(sel) - 25))
        desc = "%d 个指定 SKU：\n%s" % (len(sel), "\n".join(names))
    save_config(cfg)
    return "✅ 已保存并开始监控\n商品：%s\n盯：%s\n\n第一次检查只建基线、不报警；之后只要「无货 → 有货」就推送到这里。\n/list 查看，/del %d 删除。" % (
        sess.get("title") or handle, desc, entry_idx + 1)


# ----------------------------------------------------------------------------
# 更新分发
# ----------------------------------------------------------------------------

def handle_text(chat_id, text, tg_state):
    s = text.strip()
    if not s:
        return
    parts = s.split(None, 1)
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        send(chat_id, HELP_TEXT)
    elif cmd == "/add":
        cmd_add(chat_id, arg or "", tg_state)
    elif cmd == "/list":
        cmd_list(chat_id)
    elif cmd == "/stock":
        cmd_stock(chat_id)
    elif cmd == "/del":
        cmd_del(chat_id, arg)
    elif cmd == "/test":
        send(chat_id, "裙子补货监控 · 测试\n通知通道正常，收到这条就说明补货时能提醒到你。")
    elif URL_RE.search(s):
        cmd_add(chat_id, URL_RE.search(s).group(0), tg_state)
    else:
        send(chat_id, "没看懂这个指令。\n\n" + HELP_TEXT)


def handle_callback(cq, chat_id, tg_state):
    cq_id = cq.get("id")
    data = cq.get("data") or ""
    msg = cq.get("message") or {}
    message_id = msg.get("message_id")
    parts = data.split(":")
    action = parts[0] if parts else ""
    sid = parts[1] if len(parts) > 1 else ""
    sess = tg_state["sessions"].get(sid)
    if not sess or str(sess.get("chat_id")) != str(chat_id):
        answer_cb(cq_id, "这个选择已过期，重新发 /add 吧")
        return
    if action == "t" and len(parts) > 2:
        try:
            idx = int(parts[2])
        except ValueError:
            answer_cb(cq_id)
            return
        sel = set(sess.get("selected") or [])
        if idx in sel:
            sel.discard(idx)
        elif 0 <= idx < len(sess["variants"]):
            sel.add(idx)
        sess["selected"] = sorted(sel)
    elif action == "all":
        sess["selected"] = list(range(len(sess["variants"])))
    elif action == "none":
        sess["selected"] = []
    elif action == "cancel":
        tg_state["sessions"].pop(sid, None)
        answer_cb(cq_id, "已取消")
        edit(chat_id, message_id, "已取消，没有保存。")
        return
    elif action == "save":
        if not sess.get("selected"):
            answer_cb(cq_id, "至少选一个 SKU")
            return
        text = save_session(sess)
        tg_state["sessions"].pop(sid, None)
        answer_cb(cq_id, "已保存")
        edit(chat_id, message_id, text)
        return
    else:
        answer_cb(cq_id)
        return
    answer_cb(cq_id)
    edit(chat_id, message_id, session_text(sess), keyboard=session_keyboard(sess))


def handle_update(u, tg_state, allowed):
    if "callback_query" in u:
        cq = u["callback_query"]
        chat = (((cq.get("message") or {}).get("chat")) or {})
        chat_id = str(chat.get("id"))
        if allowed and chat_id not in allowed:
            answer_cb(cq.get("id"))
            return
        handle_callback(cq, chat_id, tg_state)
    elif "message" in u:
        m = u["message"]
        chat_id = str(((m.get("chat") or {}).get("id")))
        text = (m.get("text") or "").strip()
        if not text:
            return
        if allowed and chat_id not in allowed:
            return  # 陌生人不理
        handle_text(chat_id, text, tg_state)


def main():
    tg_state = load_tg_state()
    raw_allowed = os.environ.get("TELEGRAM_CHAT_ID") or ""
    allowed = {x.strip() for x in raw_allowed.split(",") if x.strip()}
    try:
        alive = float(os.environ.get("BOT_ALIVE_SECONDS") or "240")
    except ValueError:
        alive = 240.0
    deadline = time.time() + alive
    max_loops = 60

    for _ in range(max_loops):
        has_sess = bool(tg_state["sessions"])
        timeout = 25 if has_sess else 0
        try:
            updates = tg_api("getUpdates", {
                "offset": tg_state.get("offset", 0),
                "timeout": timeout,
                "allowed_updates": ["message", "callback_query"],
            }, timeout=timeout + 20)
        except Exception as e:
            print("getUpdates 失败：%s" % e, flush=True)
            break
        for u in updates or []:
            tg_state["offset"] = int(u.get("update_id", 0)) + 1
            try:
                handle_update(u, tg_state, allowed)
            except Exception as e:
                print("处理 update 出错：%s" % e, flush=True)
            save_tg_state(tg_state)
        if updates:
            save_tg_state(tg_state)
        if not tg_state["sessions"]:
            break
        if time.time() >= deadline:
            break
    save_tg_state(tg_state)
    print("bot 本轮结束：剩余进行中的选择 %d 个" % len(tg_state["sessions"]), flush=True)


if __name__ == "__main__":
    main()
