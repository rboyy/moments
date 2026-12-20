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

用 Giscus（GitHub Discussions），复用博客的评论仓库 `rboyy/giscus-`（Announcements 分类），每帖对应一个 discussion（`mapping=specific`，term `moments/p<帖子id>`）。看评论不用登录，发言要 GitHub 账号。
