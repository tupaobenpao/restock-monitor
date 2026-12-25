# 裙子补货监控 · 云端版（GitHub Actions + Telegram）

不依赖你的 Mac：脚本放在 GitHub 的私有仓库里，由 GitHub 的服务器每 5 分钟跑一次；补货时把消息推到 **Telegram**（可以只推给朋友的账号）。

- 走店铺官方 UCP/MCP 只读接口，不需要浏览器、不自动下单
- 首次运行只建基线不报警；之后只在「无货 → 有货」时发一条 Telegram
- 状态存在仓库的 `state.json` 里，每次运行后自动提交回去

## 一次性准备工作（大约 10 分钟）

### 1. 建一个 Telegram 机器人

1. 在 Telegram 里搜 **@BotFather**，发 `/newbot`，按提示起个名字
2. 它会给你一串 **token**（长得像 `123456789:AAH...`）——记下来

### 2. 让朋友的账号能收到这个机器人的消息

1. 把机器人链接（`https://t.me/你的机器人用户名`）发给朋友，让他在 Telegram 里点开并点 **Start**（随便发一句也行）
2. 在浏览器打开 `https://api.telegram.org/bot<你的token>/getUpdates`
   - 找到 `"chat":{"id":123456789, ...}`，这个数字就是 **chat_id**
   - 想同时推给多个人（比如你自己也收一份）：让每个人都给机器人发一句，再把他们各自的 chat id 用英文逗号拼起来，如 `123456789,987654321`
   - 如果 `getUpdates` 返回空：让朋友再给机器人发一句话，然后刷新

### 3. 把这份目录传到一个 GitHub 私有仓库

在 github.com 新建一个 **Private** 仓库（例如 `restock-monitor`），把本目录 `cloud/` 里的全部文件传上去（保持 `.github/workflows/monitor.yml` 的目录结构）。

> 推荐方式：本地 `git push`，或 GitHub 网页「Add file → Upload files」直接拖上去（注意 `.github` 开头的隐藏文件夹网页拖拽可能传不上去，最好用 git 推送）。

### 4. 把 Telegram 信息存成仓库 Secrets

仓库 → **Settings → Secrets and variables → Actions → New repository secret**，加两个：

| Name | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | 第 1 步拿到的 token |
| `TELEGRAM_CHAT_ID` | 第 2 步拿到的 chat id（多个用逗号隔开） |

### 5. 测试

仓库 → **Actions** → 左侧 `restock-monitor` → **Run workflow** → 勾选 `test_notify` → Run。
朋友的 Telegram 应该马上收到一条「裙子补货监控 · 测试」。

## 在 Telegram 里自己选要盯的裙子

机器人每 5 分钟处理一次指令；选 SKU 的时候会保持连接几分钟，点按钮是立刻响应的。

| 指令 | 作用 |
|---|---|
| `/add 商品链接` | 查商品，弹出每个 SKU 的按钮（✅=盯，⬜=不盯），点选后按「💾 保存」 |
| `/list` | 看正在监控哪些商品 |
| `/stock` | 看每个被盯 SKU 现在的库存 |
| `/del 序号` | 删除一个商品（序号看 `/list`） |
| `/test` | 发一条测试消息 |
| `/help` | 帮助 |

也可以直接把商品链接发进对话（`store.babyssb.co.jp/products/...`），等同 `/add`。
保存后下一次定时检查自动生效；第一次只建基线不报警，之后「无货 → 有货」推送到这个对话。
只有 `TELEGRAM_CHAT_ID` 里的账号能用这些指令，陌生人发消息会被忽略。

## 手动改 config.json（可选）

## 填要监控的商品

仓库里直接编辑 `config.json`（网页点铅笔图标即可），在 `products` 里加：

```json
"products": [
  {
    "url": "https://store.babyssb.co.jp/products/b50op308",
    "note": "朋友想买的裙子",
    "only": [],
    "exclude": []
  }
]
```

- `url`：商品链接或 handle
- `note`：备注，会出现在 Telegram 消息里
- `only`：只盯包含全部这些关键词的 SKU（不区分大小写）；空数组 = 全盯
- `exclude`：SKU 名里出现任意一个关键词就不看
- `enabled`: `false` 可临时停掉这一项

> 想知道某件商品有哪些颜色/尺码、哪些现在有货，可以在本机 `~/Desktop/裙子监控` 下运行：
> `/usr/bin/python3 monitor.py --probe '商品链接'`，把输出的完整 SKU 名称贴进 `only` 里最稳（日文颜色名会互相包含，比如 `ピンク` 会命中 `ローズピンク`）。

改完 `config.json` 后不用手动跑：下一次定时任务（≤5 分钟）自动生效；第一次看到这个商品只建基线，不报警。

## 注意事项

- **粒度**：GitHub Actions 的定时任务最快就是每 5 分钟一次，而且高峰期可能延迟几十秒到几分钟。抢手货秒没的话这套不适合。
- **只能监控公开可售的商品**：接口查不到已下架/隐藏的商品，脚本会保留上次状态、不误报。
- **接口 429 限流**：如果 Actions 日志里频繁出现 429，说明 GitHub 的出口 IP 被店铺限流了，需要换到自己的 VPS / Cloudflare。
- **定时任务别停**：仓库只要 60 天没有任何提交，GitHub 会自动暂停 scheduled workflow。脚本每次都会更新 `state.json` 并提交，所以平时不会触发；如果手动在 Actions 里点过 "Disable workflow"，记得重新启用。
- 查看运行记录：仓库 → Actions → 每次运行的日志；状态快照：仓库里的 `state.json`。
