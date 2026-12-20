# 瑞Boy的日常

Telegram 频道 [@rboyy_moments](https://t.me/rboyy_moments) 的网页版「朋友圈」，自动同步。

- 网页：https://rboyy.github.io/moments/
- RSS：https://rboyy.github.io/moments/feed.xml

## 怎么发

在 Telegram 里往频道发文字/图片就行。网页每 15 分钟同步一次。

- 图片会下载进 `media/` 并存进仓库（Telegram 的图片直链几小时就过期，必须本地化）。
- 视频/文件/贴纸不下载，网页上给一个跳转 Telegram 的链接。
- 删帖/改帖：全量重建（Actions → sync → Run workflow → 勾 full）后才会反映。

## 评论

频道关联了讨论群「瑞Boy的日常 · 评论区」，新帖会自动转发过去；网页通过 Telegram 评论组件嵌入评论区（需要 Telegram 账号登录才能发言）。

## 结构

- `sync.py`：抓 `t.me/s/rboyy_moments` → `data/posts.json` + `media/` + `site/`（纯标准库）
- `.github/workflows/sync.yml`：每 15 分钟跑一次，提交变化并部署 GitHub Pages
