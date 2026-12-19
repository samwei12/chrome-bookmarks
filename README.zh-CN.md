# chrome-bookmarks

[English](README.md) | [中文](README.zh-CN.md)

让人和 AI Agent 共用同一份原生 Chrome 书签的极简工具与 Agent Skill：全平铺存储、标题内嵌受控标签、约 585 行零 Token 确定性脚本直读写主 Chrome。

## 核心思路

- **人、Agent 共用原生书签**：不另建第三方书签库或外挂 Markdown 表，直接复用 Chrome 地址栏原生搜索、云同步，以及支持 `#标签` 的扩展（如 Bookmark Tags）。
- **平铺 + 标题定式替代目录树**：全部书签平铺在「其他书签」（`Other Bookmarks`），标题固定为 `名称 · 要点 #标签 #标签`。书签栏留给人工自由摆放常用入口，脚本不强行移回。
- **确定性归脚本，语义归模型**：拼标题、字数与分隔符校验、受控词表拦截、URL 去跟踪参数查重、写前自动备份与写后落盘回读全在本地脚本完成；校验不通过整批拒绝，不写入脏数据。
- **读写分离**：读直接解析本地 `Bookmarks` JSON（离线可用）；写经 macOS `ScriptingBridge` 按主进程 PID 驱动运行中的主 Chrome 落盘与同步，绝不直接覆写 `Bookmarks` 文件。

## 环境要求

- **操作系统**：macOS（写入链路依赖 `pyobjc-framework-ScriptingBridge`；纯读取命令仅解析 `Bookmarks` JSON）
- **运行环境**：Python 3.11+ 与 [`uv`](https://docs.astral.sh/uv/)（入口脚本优先使用 `/opt/homebrew/bin/python3`，见下文授权说明）
- **写入前提**：主 Google Chrome 正在运行，且运行脚本的终端或 Agent 宿主已授予 macOS「隐私与安全性 → 自动化 → 控制 Google Chrome」权限

## 快速上手

```bash
git clone https://github.com/samwei12/chrome-bookmarks.git
cd chrome-bookmarks

# 1. 查看现有标签词表与体检状态（只读，不依赖 Chrome 启动）
./scripts/bookmarks tags
./scripts/bookmarks lint

# 2. 检索：关键词与 '#标签' 组合（多条件 AND；Shell 下 # 须加引号），或全量输出供 Agent 语义检索
./scripts/bookmarks search 礼品卡 '#苹果'
./scripts/bookmarks list

# 3. 新增 / 修改 / 删除（默认 dry-run 预览，确认无误后加 --apply 写入）
./scripts/bookmarks add \
  --url "https://example.com/docs" \
  --name "Example Docs" \
  --note "官方 API 参数速查" \
  --tag 文档 --tag api --new-tag 文档 --new-tag api

./scripts/bookmarks add \
  --url "https://example.com/docs" \
  --name "Example Docs" \
  --note "官方 API 参数速查" \
  --tag 文档 --tag api --new-tag 文档 --new-tag api --apply

# 4. 批量执行 JSON 计划（默认预览，加 --apply 写入）
./scripts/bookmarks apply plan.json --apply
```

### 指定 Chrome 用户目录

脚本默认从 `~/Library/Application Support/Google/Chrome/Local State` 的 `profile.last_used` 自动识别当前活跃用户目录（若读取失败，则回退到最近修改过 `Bookmarks` 的目录）。需要离线读取指定用户目录时，可设置环境变量：

```bash
CHROME_PROFILE="Profile 1" ./scripts/bookmarks lint
```

注意：macOS Chrome 的 `ScriptingBridge` 只能写入运行中主 Chrome 的**当前活跃用户目录**。`--apply` 写入前脚本会核对 `CHROME_PROFILE` 与 `Local State` 中的活跃目录是否一致，不一致则拒绝写入以防跨目录误写；如需写入其他目录，请先在 Chrome 中切换并激活对应用户。

### 接入 Agent Skill

将本仓库放到你的 Agent Skill 目录（例如 `.agents/skills/chrome-bookmarks/`），并将 `SKILL.md` 中的 `<skill-dir>` 指向实际路径即可。模型只需调用 `./scripts/bookmarks`，按报错提示修正字段，无需手写 AppleScript。

## 标题格式与确定性校验规则

固定格式：`名称 · 要点 #标签 #标签`

| 字段 | 约束 | 说明 |
| --- | --- | --- |
| 名称 | 1～30 字，禁含 `#` 与 `·` | 一眼认出的站名或页面名 |
| 要点 | 0～40 字（新增必填），禁含 `#` 与 `·` | 记录用途与收藏理由，补足搜索关键词 |
| 标签 | 1～5 个，单个 ≤12 字，ASCII 自动转小写 | 必须来自现有词表；新增词表外标签须显式传 `--new-tag` / `new_tags` |
| 网址查重 | 自动忽略 `utm_*`、`spm`、`_tid`、`_k`、`from`、`fromLogin` 及末尾斜杠，保留 `#` 前端路由 | 同批计划中“先 `delete` 再 `add`”放行 |

## 实现细节与踩坑记录

以下是直读写主 Chrome 过程中踩过的工程坑与对应设计，供需要二次开发或排障的同学参考：

1. **绝不直接改写 `Bookmarks` 文件**：Chrome 运行时会把内存状态覆盖回磁盘，开启云同步时云端也会覆盖外部修改。因此本工具读走 JSON 文件、写走 `ScriptingBridge` 让 Chrome 自己落盘和同步；每次写入前自动备份至 `~/.local/state/chrome-bookmarks/backups/`，写入后轮询 `Bookmarks` 文件最长 30 秒，确认每条变更真正落盘才返回 `ok: true`。
2. **按唯一主进程 PID 绑定，防止打到后台自动化 Chrome**：如果本机同时跑着带 `--user-data-dir`、`--headless` 等参数的后台自动化浏览器实例，按应用名调用 AppleScript/ScriptingBridge 可能打到空白实例。`main_chrome_pid()` 会过滤 `--type`、`--headless`、`--user-data-dir` 参数，要求精确匹配到唯一的主 Chrome 进程 PID 后才执行写入。
3. **macOS 上 `uv` 托管 Python 的目录授权问题**：部分环境下 `uv` 自行下载的 Python 在 macOS 上无法读取 Chrome 用户数据目录。9 行入口脚本 `scripts/bookmarks` 会优先调用 `/opt/homebrew/bin/python3` 来运行 `uv run --script`，避开读取失败。首次给终端或宿主授予 macOS「控制 Google Chrome」自动化权限后，需要重启宿主才会生效。
4. **规避 Chrome 脚本接口 `move` 崩溃**：实测调用 Chrome ScriptingBridge 的 `move` 命令会导致 Chrome 直接崩溃。需要变更文件夹位置时，在同一个批量 JSON 计划里先 `delete` 再 `add`（脚本查重会放行同批删后重建），代价是该书签的添加时间会刷新为当天。
5. **新增书签后 `O(1)` 回读 `id` 并增量维护索引**：通过 `ScriptingBridge` 的 `alloc().initWithProperties_()` 创建的代理对象在插入后直接读不到有效 `id`；脚本直接取目标文件夹末尾项 `objectAtIndex_(count - 1)` 读回 `id` 并缓存该代理对象，写后立即 `read()` 回读核对同样保持 `O(1)`，不因新增而触发全量书签 AppleEvent 遍历。
6. **手机书签（`Mobile Bookmarks`）只读限制**：Chrome 脚本接口只能写「书签栏」和「其他书签」，无法修改手机书签。`lint` 会自动豁免 `Mobile Bookmarks`，`build_plan()` 也会在写入前直接拦截对手机书签的修改或删除请求。

## 运行测试

```bash
uv run --with pytest --with pyobjc-framework-ScriptingBridge pytest tests/
```

## 目录结构

```text
.
├── LICENSE
├── README.md
├── SKILL.md
├── scripts/
│   ├── bookmarks          # 入口包装脚本（优先 Homebrew Python）
│   └── bookmarks.py       # 读写、校验、备份与回读主程序（585 行）
└── tests/
    └── test_bookmarks.py  # 13 组单元测试 / 16 条用例（解析、校验、查重、计划与边界）
```

## License

[MIT](./LICENSE)
