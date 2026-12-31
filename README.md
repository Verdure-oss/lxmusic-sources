# 洛雪 / 澜音 音源固定链接

把 [guoyue2010/lxmusic-](https://github.com/guoyue2010/lxmusic-) 最新 Release 里的 `.js` 音源自动同步成固定链接，通过 GitHub Pages 发布。

**索引页：<https://verdure-oss.github.io/lxmusic-sources/>**

## 使用

1. 打开索引页，找到想要的音源，点「复制固定链接」。
2. 洛雪：设置 → 自定义源管理 → 在线导入，粘贴链接。
3. 澜音：先装好 LX 兼容插件；再在 插件管理 → 添加插件 → 插件格式选「洛雪插件 (LX)」→ 在线导入，粘贴链接。

固定链接形如 `https://verdure-oss.github.io/lxmusic-sources/s/<音源id>.js`。音源 id 由 `@name` 去掉版本号后哈希生成，**不含版本号**；上游发新 Release 后，同一 URL 的内容自动替换为最新版。如果播放器没有刷新已导入的脚本，重新在线导入同一条链接即可。

## 自动更新

- `.github/workflows/sync.yml` 每天运行一次（UTC `17 0 * * *`，即北京时间 08:17），也支持在 Actions 页面手动 `workflow_dispatch`。
- 取上游最新的非草稿 Release → 下载 zip → 解压全部 `.js` → 生成 `site/`：
  - `site/s/<id>.js`：原样字节，不改脚本；
  - `site/sources.json`：机器可读清单；
  - `site/index.html`：索引页（搜索、复制链接）；
- 上游 zip 里的中文文件名按 GBK 解码（zip 未标 UTF-8 的旧式打包）。
- 当 Release tag 或内容指纹变化时，工作流提交仓库根目录的 `sync-state.json`；上游没变化时不会产生多余提交。若上游连续 60 天没有更新、仓库也因此没有提交，GitHub 可能停用 schedule，此时在 Actions 页面手动运行或重新启用工作流即可。

## 本地运行

```powershell
$env:GITHUB_TOKEN = gh auth token
python scripts/sync.py
# 指定某个 tag 做验证
python scripts/sync.py --tag V261227
```

只依赖 Python 3.11+ 标准库（工作流使用 3.12）。也可以传入 `SOURCE_REPO`、`SITE_URL` 环境变量改用别的上游/站点地址。

## 声明

音源脚本来自第三方仓库，版权归原作者所有，本仓库只做自动转存和链接稳定化，仅供学习交流。
