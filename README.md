# 瑞Boy的日常

Telegram 频道 [@rboyy_moments](https://t.me/rboyy_moments) 的网页版「朋友圈」，自动同步。

- 网页 <https://rboyy.github.io/moments/>
- RSS <https://rboyy.github.io/moments/feed.xml>

## 怎么发

在 Telegram 里往频道发文字或图片就行。当前工作流计划每 15 分钟运行一次，实际发布时间取决于任务调度和网络。

- 图片会下载进 `media/` 并存进仓库。Telegram 图片直链有效期很短，因此网页只引用本地文件。
- 转发或发图加附加留言时，Telegram 会产生同秒相邻的两条消息。网页会按原有规则合并成一条动态。
- 视频、文件、贴纸等媒体不下载，网页保留跳转 Telegram 的链接。
- 删除和编辑会在同步时反映。只有确认翻完频道历史后才会清理已删除帖子和不再引用的媒体。

## 同步命令

```bash
python3 sync.py
python3 sync.py --full
python3 sync.py --dry-run
```

普通同步每次仍沿页面游标翻完历史，以 Telegram 页面为准处理新增、编辑和删除。`--full` 忽略同步状态重新抓取完整历史，但仍复用已经存在且校验通过的本地媒体文件。`--dry-run` 只抓取、解析并打印变更摘要，不修改 `data/`、`media/` 或 `site/`。

媒体请求默认最多四路并发，每个请求有超时和指数退避重试。参数可以按本地网络调整。

```bash
python3 sync.py --workers 2 --timeout 20 --retries 4 --backoff 0.5
```

## 状态和媒体缓存

`data/sync-state.json` 保存版本号、最近一次写入成功状态的时间、每个帖子内容哈希、媒体 URL 到本地路径的映射、媒体摘要和失败清单。状态文件损坏时会打印警告并安全回退到全量同步，不会把空页面发布出去。

首次同步成功后会写入完整状态。若媒体下载失败，脚本会保存失败清单供下次重试。离线测试只在临时目录中创建状态文件。

媒体文件名由 URL 的 SHA-256 前缀和原始扩展名组成。相同 URL 只处理一次。文件缺失、内容为空，或与已知长度、SHA-256 不符时会重新下载。下载先写入 `media/` 同目录临时文件，完成后用原子替换。失败的媒体也会记录到 `data/media-failures.json`。

完整同步完成后，脚本只删除没有被任何当前帖子引用的媒体。翻页中断、页面结构异常、媒体下载失败或站点自检失败时不会做清理，也不会替换上一版站点。

项目根目录的 `.sync-cache` 是本机加速索引，已加入 `.gitignore`。它记录页面和解析结果的摘要，以及数据文件、媒体和站点的文件元数据。每次都抓取全部页面。若页面、脚本、模板、配置及本地文件均未变化，就跳过消息解析、媒体内容读取和整站生成。浏览量等页面装饰变化时会重新解析，合并后的帖子与图片 URL 一致仍可跳过发布。

本机索引依赖文件系统能可靠反映文件变化，检查设备、inode、大小、修改时间和状态变更时间。普通同步只对需要重新校验的媒体计算文件摘要。没有可复用的本机记录且已知媒体总量至少为 4 MiB 时，多文件校验与下载共用最多四个线程。删除索引或索引损坏后会重新校验并建立索引。`--full` 跳过本机索引，`--dry-run` 也不会写入索引。

## 发布和恢复

需要更新站点时，先在临时目录生成首页、每帖详情页 `p/<id>/index.html`、`sitemap.xml`、`feed.xml` 及全部媒体引用，并通过自检后才替换 `site/`。未改变的图片可从已验证的旧站点硬链接到临时站点，不支持硬链接时回退到复制。发布的图片与可写的 `media/` 缓存保持独立。替换失败会恢复旧目录。`data/posts.json` 按数字帖子 ID 升序稳定写出，内容未变化时不会重写数据、状态或站点，媒体也不会重复下载。

要回滚到最近一次成功版本，可以恢复 Git 中的 `data/posts.json`、`data/sync-state.json`、`media/` 和站点部署产物，然后重新运行普通同步。同步脚本没有发送 Git push 的逻辑，GitHub Actions 仍负责提交 `data/` 和 `media/`。

## 评论

用 Giscus（GitHub Discussions），复用博客的评论仓库 `rboyy/giscus-`（Announcements 分类），每帖对应一个 discussion（`mapping=specific`，term `moments/p<帖子id>`）。看评论不用登录，发言要 GitHub 账号。

## 测试

测试只使用固定 HTML 样例、临时目录和本地假 HTTP 服务，不访问真实频道。

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖独立详情页、分享元数据、站点地图、Atom 链接、翻页、图文与转帖留言合并、删帖、改帖、改图、媒体复用、并发和重试、`--full`、状态损坏回退、`--dry-run`、发布失败恢复、XSS 转义及合法 RSS 输出。性能回归测试检查实际抓取的页数、哈希次数、媒体复制和渲染调用，避免依赖机器速度。

## 离线性能基准

`tests/benchmark_sync.py` 使用固定 HTML、内存中的假 HTTP 响应和临时目录中的真实文件。默认每页 20 条，共 100 条帖子、100 张 256 KiB 图片。脚本先预热一次，再用 `time.perf_counter()` 统计 `sync()` 用时中位数。另跑一次单线程诊断，分别记录抓取、解析、帖子与文件哈希、媒体、索引及渲染发布耗时。诊断不计入中位数。

```bash
python3 tests/benchmark_sync.py --repeat 21 --temp-dir .
python3 tests/benchmark_sync.py --case edit --repeat 21 --temp-dir .
python3 tests/benchmark_sync.py --case checkout --repeat 21 --temp-dir .
python3 tests/benchmark_sync.py --posts 13 --photos 17 --kib 74 --repeat 21 --temp-dir .
```

用 `--baseline /path/to/previous/sync.py` 指定本地旧版，可在两份独立临时目录测量同一场景。脚本核对翻页顺序、变更摘要、媒体字节、帖子、去掉同步时间的状态和站点文件，输出一致才报告倍数。为保证两版产物相同，对照组使用性能改造前的同步逻辑，配上与当前版一致的详情页、站点地图、Atom 模板和自检。以下数据为本地同机对照，使用 Python 3.14.10、Linux、Btrfs，每组测 21 次。

| 场景 | 优化前 | 优化后 | 加速 |
| --- | ---: | ---: | ---: |
| 默认规模，页面及本地文件未变 `unchanged` | 97.091 ms | 0.972 ms | 99.85 倍 |
| 仅浏览量变化 `views` | 96.276 ms | 4.393 ms | 21.91 倍 |
| 编辑最旧的一条帖子 `edit` | 60.683 ms | 29.106 ms | 2.08 倍 |
| 删除站点后重建 `rebuild` | 46.485 ms | 22.478 ms | 2.07 倍 |
| 只保留数据和媒体，模拟新检出 `checkout` | 48.917 ms | 34.204 ms | 1.43 倍 |
| 13 条帖子、17 张 74 KiB 图片，未变 | 9.830 ms | 0.155 ms | 63.55 倍 |
| 100 条纯文字帖子，未变 | 18.661 ms | 0.500 ms | 37.32 倍 |
| 100 张 1 MiB 图片，未变 | 268.653 ms | 0.837 ms | 321.08 倍 |

默认无变化场景的五页全部抓取，文件哈希调用从 200 次降到 0 次，整站渲染从 1 次降到 0 次。实际加速倍数取决于媒体大小及本机索引是否命中。 计时不含 Python 启动、真实网络、首次下载或部署。GitHub Actions 的全新检出通常没有 `site/` 和 `.sync-cache`，应参考 `checkout` 行评估本地计算部分。
