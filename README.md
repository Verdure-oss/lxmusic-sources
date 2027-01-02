# 洛雪 / 澜音 音源固定链接

把 [guoyue2010/lxmusic-](https://github.com/guoyue2010/lxmusic-) 最新 Release 里的 `.js` 音源自动同步成固定链接，每天实测五个平台的 128k 音乐链接是否可用、给出可排序的实测分，并归档上游全部 Release 更新日志。

**索引页：<https://verdure-oss.github.io/lxmusic-sources/>**

**更新日志：<https://verdure-oss.github.io/lxmusic-sources/changelog.html>**（机器可读：`releases.json`）

## 使用

1. 打开索引页，搜索或按平台筛选，找到想要的音源，点「复制固定链接」。
2. 洛雪：设置 → 自定义源管理 → 在线导入，粘贴链接。
3. 澜音：先装好 LX 兼容插件；再在 插件管理 → 添加插件 → 插件格式选「洛雪插件 (LX)」→ 在线导入，粘贴链接。

固定链接形如 `https://verdure-oss.github.io/lxmusic-sources/s/<音源id>.js`。音源 id 由 `@name` 去掉版本号后哈希生成，**不含版本号**；上游发新 Release 后，同一 URL 的内容自动替换为最新版。

如果播放器没有刷新已导入的脚本，重新在线导入同一条链接即可。

首页的「刷新实测」按钮会在不刷新整个页面的情况下重新获取最新实测结果，并更新各平台徽标、实测分、筛选计数和排序；搜索、当前平台筛选和排序选择会保留。若音源清单或脚本版本本身有变化，按钮会提示重新载入页面。

## 实测徽标怎么读

工作流每次同步后自动测一次。测试口径固定：

- 只测 **128k 标准音质** 的 `musicUrl`，不是无损音质测试；
- 每个平台用同一首测试歌曲的 `musicInfo` 调用源脚本的 `musicUrl`；
- 拿到链接后实际 HTTP GET 音频前 64 KiB，检查响应为 200/206 且内容开头是可识别的音频格式（ID3、FLAC、Ogg、WAV、MP4、MP3 帧等）；
- 显示耗时是「调用取链 → 读到音频字节」的墙钟时间（含源脚本内部请求和重定向），不是播放器加载速度。

卡片上的标注：

- `实测 x/5`：最近一次云端测试中有 x 个平台通过；`未检测` 表示当前脚本尚未有实测结果。
- `平台 ✓ 1.8s`：该平台通过，附上述耗时。
- `平台 – 未测`：源脚本没有声明该平台，或声明了但不支持 `musicUrl`/128k。
- `平台 ✕ 本次失败`：本次没通过，可展开「查看失败原因」；原因文本由源脚本返回，已截断并清理部分 URL 参数。
- `平台 ! 疑似失效`：该平台在按北京时间的两个不同检测日期里连续失败；某平台通过即清零。同一天重复运行不会重复累计。
- `实测分 N`：0–100 的可用性分。平台覆盖 85 分按权重分配：QQ 音乐、网易云音乐各 2 份，酷狗、酷我、咪咕各 1 份（QQ、网易约各 24.3 分，其余约各 12.1 分）；速度 15 分（通过平台的平均耗时 ≤1 秒满分、≥10 秒 0 分，中间线性）。通过了平台但测不到耗时，速度记 0。未检测不显示分数，测过但零通过显示 0 分。
- 这个分数只反映 128k `musicUrl` 的可用性和响应速度，**不是音质排名**；本页不会因单次失败自动删除音源。
- 卡片上的「按实测分从高到低」按总分降序排列，同分按平均耗时升序、再按原分组顺序；它不改变上游的 `优质 / 一般` 分类，筛选可以和搜索叠加。

每种源脚本的 SHA-256 变化后，旧实测结果不会继续使用，页面回到「未检测」，由当次工作流重新测试并覆盖。

筛选按钮可以只看某个平台 128k 实测通过的音源，或「仅看实测可用」（至少一个平台通过）；可以和搜索框叠加。上游 Release 偶尔会附人工测试截图，本页不以它为输入，数字来自每天自动生成、口径固定的结果。

## 更新日志

- `changelog.html`：从 GitHub Releases API 分页拉取的全部已发布 Release，按发布时间从新到旧排列，可搜索版本号或更新内容。
- `releases.json`：同一份日志的机器可读版（`tag`、`publishedAt`、`htmlUrl`、`prerelease`、`current`、`body` 等）。
- 首页的「上游本期更新说明」仍保留当前发布说明，并增加「查看全部更新日志」入口。
- 正文只渲染安全子集（标题、列表、引用、简单表格、链接、加粗等），不注入原始 HTML；原文中的图片显示为保留原始链接的「查看图片」入口。
- 页面只展示上游的文字日志，不解析或采信其中的人工测试分数；实测分仍来自本仓库每天自动运行的五平台测试。

## 自动更新与隔离

`.github/workflows/sync.yml` 每天运行一次（UTC `17 0 * * *`，即北京时间 08:17），也支持在 Actions 页面手动 `workflow_dispatch`。工作流分两个 job：

1. **health**（`contents: read`）：拉取最新 Release → 下载 zip → 解压 `.js` → 生成待测任务 → 用 Node 在沙箱里加载每个源并测试五平台 → 只把 `health-state.json` 作为 artifact 上传。
2. **build**（有写入权限）：不执行任何音源脚本；下载 `health-state.json` → 用 `scripts/sync.py` 重新渲染页面和 `sources.json` → 仅当状态文件变化时提交 `sync-state.json` / `health-state.json` → 部署 GitHub Pages。

第三方源脚本是混淆的、不可信代码，`node:vm` 不是安全边界。因此 health job 不持有仓库写权限：checkout 设置 `persist-credentials: false`，只有同步步骤临时使用 `GITHUB_TOKEN`，真正运行音源脚本的步骤不传 token。build job 只消费结构化状态并做转义渲染。

其他行为：

- 上游 zip 里的中文文件名按 GBK 解码（zip 未标 UTF-8 的旧式打包）。
- `site/` 是每次构建的产物，不提交；上游没变化且实测状态没变化时不会产生多余提交。实测时间戳每天变化，所以正常每日运行通常会提交一次 `health-state.json`。
- 若 Actions 被停用，请在 Actions 页面手动运行或重新启用工作流。

## 本地运行

```powershell
$env:GITHUB_TOKEN = gh auth token
python scripts/sync.py
node scripts/health_test.mjs --jobs health-jobs.json --state health-state.json --only 534143029b
```

`--only` 接受逗号分隔的音源 id 或完整名称（只测部分源时，写入的 state 只包含这些源，别拿它覆盖完整状态）。全量测试耗时可能较长，需要外网；也可以不带 `--only` 跑全量。测试脚本不要放在有仓库写 token 的环境里运行第三方源。

`scripts/sync.py` 只依赖 Python 3.11+ 标准库（工作流使用 3.12），`scripts/health_test.mjs` 需要 Node 22+。可通过 `SOURCE_REPO`、`SITE_URL` 环境变量改用别的上游/站点地址。

## 文件

- `scripts/sync.py`：拉取上游 Release、分配稳定 id、生成页面/清单/待测任务。
- `scripts/health_test.mjs`：按 LX `musicUrl` 协议在沙箱内测试五平台并累计失败天数。
- `scripts/health_fixtures.json`：五平台测试歌曲的 `musicInfo`。
- `scripts/page_template.html`：索引页模板（搜索、实测分、实测徽标、平台筛选、排序与不刷新页面的实测结果刷新）。
- `scripts/changelog_template.html`：更新日志页模板；`changelog.html` 与 `releases.json` 是同步时生成的产物。
- `sync-state.json`：最近一次成功同步的上游版本指纹。
- `health-state.json`：由 Actions 维护的实测状态，按源脚本 SHA-256 绑定。

## 本地验证

```powershell
python -m py_compile scripts/sync.py
node --check scripts/health_test.mjs
python scripts/sync.py
```

## 声明

音源脚本来自第三方仓库，版权归原作者所有，本仓库只做自动转存、链接稳定化和可用性测试，仅供学习交流。
