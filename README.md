# dota2-updates

Dota 2 客户端更新自动追踪静态站（本地 Agent 驱动，零云端服务器、零 GitHub Actions）。

- 线上地址：https://sunkaiiii.github.io/dota2-updates/
- RSS：https://sunkaiiii.github.io/dota2-updates/rss.xml
- 数据源：`SteamTracking/GameTracking-Dota2`（默认分支 `master`）

## 目录（site 仓库内）

```
scripts/   sync_glossary.py  extract.py  build_publish.py  preflight.py  selftest.py
           common.py  vpk.py  vdf_text.py  icons.py  zh_source.py
templates/ index.html.j2  patch.html.j2  rss.xml.j2  base.html.j2
static/    style.css
data/      state.json  patches/<ClientVersion>.json
docs/      GitHub Pages 产物（index.html、patch/*.html、rss.xml、.nojekyll、assets/）
```

site 仓库之外（不进入 Git）：

- `../upstream/GameTracking-Dota2/`：上游浅克隆镜像（`--depth=50`）
- `../cache/glossary.json`、`../cache/glossary_report.json`：本地术语库（约 44 MB，由 `sync_glossary.py` 生成）
- `../cache/texture_alias.json`：技能 → `AbilityTextureName` 图标别名表（约 35 条，由 `sync_glossary.py` 从 VPK `scripts/npc/**` 提取；缺失时构建自动退化为无别名）
- `../cache/work/`：每轮 extract 生成的队列、bundle、chunk、trivial/模型载荷，以及官方简中载荷（`work/zh/`）
- `../logs/heartbeat.jsonl`：每次脚本运行的起止时间、状态与耗时
- `../.keys/`：SSH Deploy Key（`chmod 700`，私钥 `chmod 600`）

## 运行链路

1. `scripts/extract.py`
   - 先检查 `site/` 是否有未推送本地提交（`git rev-list --count @{u}..HEAD`）；有则先执行 `build_publish.py --push-only` 补推，失败即退出（不向前推进）。
   - `git ls-remote` 预检上游；无新提交直接 `NO_UPDATES`（零模型消耗）。
   - `git fetch` 后按 `rev-list --reverse last..origin/master` 正序分组到 `ClientVersion`；同一运行内连续同版本合并为累积 Diff。
   - 白名单过滤；仅 manifests / 清单 / 引擎诊断字符串变动的版本判为 trivial，由 `extract.py` 生成确定性载荷，不调用模型。
   - 非 trivial 版本写 bundle（含 glossary 命中）；超过 `map_reduce_threshold_chars` 时按行边界无损拆分为多个 chunk 文件（Map-Reduce）。
   - 单次运行最多 `max_nontrivial_per_run`（默认 3）个非 trivial 版本，其余留待下一轮。
   - 跨天同版本号再次出现：`mode=append`，新子更新追加到现有 `patches/<version>.json` 的 `updates[]`，禁止改写旧子更新；非连续版本回退使用 `7044-2.json` 后缀。

2. 模型（WorkBuddy 每日自动化）按 `cache/work/queue.json` 逐项处理：
   - trivial 项：无需模型，直接进入第 3 步；
   - 非 trivial 项：阅读 `cache/work/bundles/<file>`（或 `chunks[].path`）与 `glossary_hits`，将单条 sub-update JSON 写入 `cache/work/payloads/<file>`。

3. `scripts/build_publish.py --accept <index>`
   - 校验载荷 Schema 与队列元数据；对已有 `updates[]` 的追加做防覆写校验。
   - 全量重新编译 `docs/`（in-memory 编译通过后才落盘并推进 `state.json`）。
   - `git add docs data` → commit → `pull --rebase --autostash` → push（`GIT_TERMINAL_PROMPT=0`，SSH Deploy Key）。
   - 推送失败时保留本地提交并返回非零；下一轮 `extract.py` 的未推送检查会自动补推。

4. 官方简体中文本地化来源（`scripts/zh_source.py`，由 `extract.py` 调用，零模型）
   - 数据源：`muk-as/DOTA2_CLIENT`（解包全语言客户端文本的镜像仓库），**仅**跟踪 `*_schinese.txt`：`game/dota/pak01_dir/resource/**` 与 `game/dota_addons/**/resource/**`。
   - 不克隆仓库：GitHub REST API 列出自 `state.zh_source.last_processed_sha` 之后的新提交 → 每个提交只读取改动文件的新旧 raw 文本 → token 级 diff（新增 / 修订 / 移除）。
   - 确定性载荷：`importance=minor`（无译文变更的提交仅推进指针，不发布更新）、`category=zh_localization`（页面标签“官方简中翻译”）、`source=muk-as/DOTA2_CLIENT`；`update_id=<version>-<muk短哈希>`，以追加子更新方式写入同版本 `patches/<version>.json`（不改写旧子更新，RSS 产生新 guid）。
   - 条目组织：编号系列（如 `*_RecentChanges_Notes_2_*` + `_Header`）合并为一条“更新说明（日期）”，超过 12 条时页面折叠展示；其余 token 合并为“译名新增与修订”，逐条标注 `新增 / 修订 / 移除`，HTML 标签已清理。
   - 状态指针独立：`data/state.json` 的 `zh_source.last_processed_sha` 只在该简中项 `--accept` 成功（校验 + 编译 + 落盘）后推进；单轮最多处理 `max_commits_per_run`（默认 3）个提交，其余顺延。
   - 初始基线：启用时设为 7045 对应的 muk-as 提交 `06a1d9e6`，之后 7046（`3ced221b`）及以后的简中翻译更新会被自动捕获并追加到对应版本页。

## 白名单与噪音策略

实质内容（纳入分析）：`scripts/npc/**`、`scripts/**/*.vdata*`、`resource/localization/*_english.txt`（含 addons）、`patchnotes/**`。

明确排除的噪音：`manifests/*`、`game/dota/pak01_dir.txt`、`*readonly_tools_asset_info.txt`、`DumpSource2/*`、以及全部 `*_strings.txt`（`game/bin/win64/engine2_strings.txt`、`networksystem_strings.txt`、`game/dota/bin/win64/server_strings.txt`、`client_strings.txt`：实测为引擎/网络调试串、源码行号或乱码串变化，不纳入白名单）。仅被排除文件 + `steam.inf` 变动的版本直接判定为 `trivial`。

## 展示约定

- 数据与 RSS 全部存 UTC；页面 `<time data-utc>` 由内联 JS 按访客系统时区渲染并附时区标识（如 `ACDT` / `UTC+8`），未启用 JS 时显示 UTC。
- RSS 2.0：绝对链接、RFC 822 `+0000` 时间、`guid isPermaLink="false"`（`dota2-updates:patch:<update_id>`）；追加子更新会产生新 `update_id` → 新 guid。
- 中文术语缺失（`translated=false`）在页面标注“暂无国服译名”（悬停提示保留英文原文）。
- 数值调整高亮（`rich` 过滤器）：`旧值 → 新值` 渲染为“删除线旧值 + 彩色箭头 + 加粗新值色块”；`↑` 红=数值上调、`↓` 蓝=数值下调、`→` 灰=不变或有升有降。颜色只表示数值方向，不等同于增强/削弱；列表值（如 `5/6/7/8`）按逐项比较，长度不同时按均值比较；`改为 50%` 类表述高亮新值。
- 官方简中翻译更新（`category=zh_localization`）：来源徽标“官方简中翻译来源”，提交链接指向 `muk-as/DOTA2_CLIENT/commit/<sha>`；超过 12 条译文变化的条目折叠为“展开全部 N 条官方简中文本”。
- 图标（`icons.py`，模板渲染阶段确定性拼接，构建期零网络请求、仓库零图片）：
  - 技能：`.../dota_react/abilities/<texture>.png`，优先查 `texture_alias.json` 的 `AbilityTextureName` 别名，`data-fallback` 回退到内部名；
  - 物品：去掉 `item_` 前缀 → `.../items/<name>.png`（`recipe_*`、带命名空间路径的自定义物品跳过）；
  - 英雄：去掉 `npc_dota_hero_` 前缀 → `.../heroes/icons/<short>.png`；
  - 天赋占位（`special_bonus_*`）、`npc_*` 容器名与 gameplay/localization 条目不打 `<img>`；其余 CDN 返回 404 的条目（活动遗物、自定义模式物品、未发布图标等）由 `onerror` 静默移除图片，退化为纯文字，无裂图；
  - CDN 基址由 `config.json` 的 `icon_cdn_base` 配置（默认 `cdn.cloudflare.steamstatic.com`；`cdn.fastly.steamstatic.com` 实测同样可用）。

## 常用命令

```bash
cd /Users/kaisun/Documents/GitHub/dota2-updates/site
../.venv/bin/python scripts/preflight.py
../.venv/bin/python scripts/sync_glossary.py      # 客户端版本变化后重跑
../.venv/bin/python scripts/selftest.py
../.venv/bin/python scripts/extract.py            # 输出 cache/work/queue.json
../.venv/bin/python scripts/build_publish.py --accept 0
../.venv/bin/python scripts/build_publish.py --validate
../.venv/bin/python scripts/build_publish.py --rebuild
```
