# AltStore / SideStore 自动软件源

把任意 GitHub 仓库的 **Releases 里的 `.ipa`** 自动变成一个 AltStore / SideStore 软件源。
只要在配置文件里写下仓库名，GitHub Actions 就会定时扫描、下载、解析 IPA，并更新 `source.json`。

- ✅ **零服务器、零依赖**：纯 GitHub Actions + Python 标准库，不需要任何第三方包
- ✅ **自动识别 IPA**：从 `Info.plist` 读取 `bundleIdentifier`、版本号、build 号、最低系统版本（而不是靠文件名猜）
- ✅ **自动声明权限**：解析 Mach-O 代码签名里的 entitlements 与隐私权限描述，满足 AltStore 的权限校验
- ✅ **自动提取图标**：从 IPA 里抽出 App 图标并托管到本仓库
- ✅ **定时更新**：默认每 6 小时同步一次，也可在 Actions 页面手动触发
- ✅ **省流量**：解析结果按资产缓存，重复文件按 sha256 去重，只下载真正新增的 IPA
- ✅ **国内可用**：可为所有 GitHub 链接统一加加速代理前缀

---

## 一、工作原理

```text
config/repos.json          GitHub API                IPA 解析                 产物
─────────────────    ─────────────────────    ─────────────────    ─────────────────
仓库列表 + 覆盖项  →  列出 Releases 与资产  →  下载 .ipa        →  source.json
                        过滤 .ipa / 预发布       读 Info.plist        icons/*.png
                                                读代码签名权限       cache/assets.json
                                                抽图标 / 算 sha256
```

1. 读取 `config/repos.json` 中配置的仓库列表；
2. 调用 GitHub API 列出每个仓库的 Releases，按发布时间从新到旧排序；
3. 按正则筛选出 `.ipa` 资产（默认排除 simulator / dSYM）；
4. 下载 IPA（命中缓存则跳过），解析出 `bundleIdentifier`、`CFBundleShortVersionString`、`CFBundleVersion`、`MinimumOSVersion`、隐私权限、entitlements、图标；
5. 按 `bundleIdentifier` 分组、同版本去重，生成符合 [AltStore 官方规范](https://faq.altstore.io/developers/make-a-source) 的 `source.json`；
6. GitHub Actions 每 6 小时自动执行一次，把 `source.json`、`icons/`、`cache/` 提交回仓库。

---

## 二、快速开始

### 1. 创建你的源仓库

把本项目文件放到一个**公开** GitHub 仓库（新建仓库或 Fork 后删掉 `source.json` 重新生成均可）：

```text
你的仓库/
├── .github/workflows/update-source.yml
├── config/repos.json
├── scripts/build_source.py
├── scripts/ipa.py
└── README.md
```

> 仓库必须是公开的：AltStore / SideStore 是直接用浏览器下载 `source.json` 和 `.ipa` 的，没有地方填鉴权信息。

### 2. 编辑 `config/repos.json`

```json
{
  "source": {
    "name": "我的软件源",
    "identifier": "com.example.altsource",
    "subtitle": "自动同步 GitHub Releases",
    "description": "由 GitHub Actions 定时生成。",
    "website": "https://github.com/你的用户名/你的仓库",
    "tintColor": "#0A84FF"
  },
  "repos": [
    { "repo": "AsrielXuwu/swift-c001apk" },
    { "repo": "SideStore/SideStore", "name": "SideStore", "category": "utilities" }
  ]
}
```

只填 `"repo": "owner/name"` 就能用，其余字段都是可选覆盖项（详见下文）。

### 3. 启用 Actions 并首次生成

1. 进入仓库 **Actions** 标签页，点击 **I understand my workflows, go ahead and enable them**（Fork 的仓库需要这一步）；
2. 选择左侧 **更新软件源** 工作流 → **Run workflow**（首次可以勾选 *force* 强制重新解析）；
3. 等待运行完成，仓库根目录会出现 `source.json` 和 `icons/`。

### 4. 在 AltStore / SideStore 里添加源

源地址（把用户名、仓库名、分支名换成你自己的）：

```text
https://raw.githubusercontent.com/<owner>/<repo>/<branch>/source.json
```

- **SideStore**：Sources → 右上角 `+` → 粘贴地址
- **AltStore Classic**：Browse → Sources → Add Source → 粘贴地址

添加后即可在源里看到 App，点击安装会下载 IPA 并用你的 Apple ID 签名（未签名 IPA 每 7 天需要续签，这是 AltStore/SideStore 的机制，与本项目无关）。

---

## 三、配置说明

### `source`（源本身的信息）

| 字段 | 说明 |
| --- | --- |
| `name` | 源名称（必填） |
| `identifier` | 源的唯一标识，建议用反域名形式 |
| `subtitle` / `description` | 副标题、详细介绍 |
| `iconURL` / `headerURL` | 源图标、源页头图（可为 GitHub 链接，会自动加代理前缀） |
| `website` | 源主页 |
| `tintColor` | 主题色，`#RRGGBB` |
| `featuredApps` | 精选 App 的 `bundleIdentifier` 数组 |
| `news` | 自定义公告数组，会追加在自动生成的公告之后 |
| `selfRepo` / `selfBranch` | 本仓库 `owner/name` 与分支。**一般不用填**，Actions 会自动注入；本地运行时可手动指定 |

### `defaults`（全局默认值，可被单个仓库覆盖）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `maxVersions` | `5` | 每个 App 保留多少个历史版本 |
| `maxReleases` | `10` | 每次扫描最近多少个 Release |
| `maxDownloads` | `15` | 单个仓库单次运行最多下载多少个 IPA（防止首次运行过慢） |
| `includePrerelease` | `false` | 是否收录预发布版本 |
| `includeDraft` | `false` | 是否收录草稿（需有仓库写权限才会返回） |
| `appPermissions` | `"auto"` | `"auto"` 自动解析；`"omit"` 不输出；也可直接写死 `{"entitlements": [...], "privacy": {...}}` |
| `includeSha256` | `false` | 是否在版本条目里输出 `sha256`（SideStore 支持校验） |
| `useReleaseNotes` | `true` | 版本说明是否带上 Release 正文（会自动清洗 Markdown） |
| `newsFromReleases` | `true` | 是否为每个 App 的最新版本自动生成一条公告 |
| `singleApp` | `true` | 仓库只分发一个 App 时，收满 `maxVersions` 个版本后提前停止扫描 |
| `downloadViaPrefix` | `false` | 下载 IPA 时也走 `urlPrefix`（Actions 环境一般不需要） |
| `maxAssetSizeMB` | `1024` | 单个 IPA 体积上限 |

### `repos[]`（每个仓库一条）

| 字段 | 说明 |
| --- | --- |
| `repo` | **必填**，`"owner/name"` |
| `enabled` | 设为 `false` 可临时停用 |
| `name` / `subtitle` / `description` / `developerName` | 覆盖 IPA / 仓库里的默认信息 |
| `category` | `developer` / `entertainment` / `games` / `lifestyle` / `other` / `photo-video` / `social` / `utilities` |
| `tintColor` / `iconURL` / `screenshots` | 主题色、图标、截图（数组） |
| `bundleIdentifier` | 强制指定 bundle id（指定后可跳过同名版本重复下载） |
| `assetPattern` | 资产名匹配正则，默认 `\.ipa$` |
| `excludePattern` | 排除正则，默认 `(?i)(simulator|\.dSYM)` |
| `preferPattern` | 同一版本有多个 IPA 时优先选择匹配该正则的那个 |
| `minOSVersion` | 覆盖从 IPA 读到的最低系统版本 |
| 其余 `defaults` 字段 | 均可单独覆盖 |

---

## 四、进阶用法

### 国内网络加速

所有 GitHub 链接（下载地址、图标、公告链接）统一加代理前缀：

```json
{ "urlPrefix": "https://gh-proxy.org/", "repos": [ ... ] }
```

注意：代理只是加速，源的可信度取决于代理方；代理失效会导致源整体不可用。

### 一个仓库里有多个 App

把 `singleApp` 关掉，否则收满一个 App 的版本数后就会停止扫描：

```json
{ "repo": "owner/multi-app-repo", "singleApp": false, "maxReleases": 30 }
```

此时 `name` 覆盖项会被忽略（改用 IPA 内的名称），避免所有 App 同名。

### 同一版本有多个 IPA（不同架构 / 签名）

```json
{ "repo": "owner/repo", "preferPattern": "(?i)unsigned" }
```

不写 `preferPattern` 时按「发布时间最新 → 文件最大」挑选。

### 权限声明（AltStore 会校验）

AltStore 要求源声明 App 的 entitlements 与隐私权限，且必须与 IPA 实际内容一致，否则拒绝安装。
本项目直接从 IPA 的代码签名中解析：

- 已签名 IPA → 输出 `appPermissions`；
- **未签名 IPA**（如各类 `-unsigned.ipa`）→ 不输出 `appPermissions`，避免因声明不一致被拒；
- 解析失败或结果可疑时，可在配置里写死：`"appPermissions": { "entitlements": [], "privacy": {} }`，或用 `"omit"` 关闭。

### 只要正式版 / 也要预发布

```json
{ "repo": "owner/repo", "includePrerelease": true }
```

### 输出 sha256 校验值

```json
{ "repo": "owner/repo", "includeSha256": true }
```

下载时会与 GitHub 声明的 `digest` 交叉核对，不一致会打印警告。

---

## 五、自动更新机制

| 触发方式 | 说明 |
| --- | --- |
| 定时 | `cron: "0 */6 * * *"`，每 6 小时一次（GitHub 定时任务可能延迟几分钟，Fork 仓库的定时任务默认关闭） |
| 手动 | Actions → 更新软件源 → Run workflow，可勾选 *force* 忽略缓存 |
| 配置变更 | 修改 `config/repos.json` 或脚本后 push 自动触发 |

省流量的三个设计：

1. **解析缓存**：`cache/assets.json` 按资产 ID 记录解析结果，IPA 未变化就不再下载；
2. **内容去重**：同一 Release 里内容相同的重复文件（sha256 相同）只解析一次；
3. **提前停止**：`singleApp` 仓库收满 `maxVersions` 个版本后不再扫描更旧的 Release。

修改定时频率：编辑 `.github/workflows/update-source.yml` 里的 `cron`（[cron 语法](https://crontab.guru/)）。

---

## 六、本地运行

需要 Python 3.9+，无需安装任何依赖：

```bash
# 直接生成（会写 source.json / icons/ / cache/）
python scripts/build_source.py

# 只处理某个仓库、忽略缓存
python scripts/build_source.py --only AsrielXuwu/swift-c001apk --force

# 只看结果不写文件
python scripts/build_source.py --dry-run

# 调试单个 IPA
python scripts/ipa.py /path/to/app.ipa
```

可选环境变量：

| 变量 | 作用 |
| --- | --- |
| `GITHUB_TOKEN` | 提高 API 额度（匿名 60 次/小时，令牌 5000 次/小时） |
| `GITHUB_REPOSITORY` / `GITHUB_REF_NAME` | 本仓库与分支，用于生成图标与 `sourceURL` 的 raw 地址（Actions 自动注入） |

---

## 七、目录结构

```text
.
├── .github/workflows/update-source.yml   # 定时更新工作流
├── config/repos.json                     # 你唯一需要改的文件
├── scripts/build_source.py               # 生成器主程序
├── scripts/ipa.py                        # IPA 解析（Info.plist / 权限 / 图标）
├── source.json                           # 产物：软件源（自动生成，请勿手改）
├── icons/                                # 产物：提取的 App 图标
├── cache/assets.json                     # 产物：解析缓存
├── LICENSE
└── README.md
```

---

## 八、常见问题

**Q：仓库必须是公开的吗？**
是。AltStore / SideStore 下载源和 IPA 时无法携带鉴权信息，私有仓库的资产链接对它们不可用。

**Q：源地址打不开 / 一直是旧版本？**
确认分支名正确、`source.json` 已提交到该分支。raw 地址形如
`https://raw.githubusercontent.com/<owner>/<repo>/<branch>/source.json`。
GitHub 的 raw 有 CDN 缓存，通常几分钟内生效。

**Q：安装时提示权限不一致 / 被拒绝？**
说明源里声明的 `appPermissions` 与 IPA 实际不符。可在配置里把该仓库的 `appPermissions` 设为 `"omit"` 绕过校验，或按 AltStore 报错提示手动写死。

**Q：图标是仓库头像而不是 App 图标？**
说明图标打包在 `Assets.car` 里（iOS 26 的 Asset Catalog 常见），无法作为独立 PNG 提取。可在仓库配置里手动指定 `"iconURL"`。

**Q：提示 API 限流？**
Actions 里已自动使用 `GITHUB_TOKEN`；本地运行时 `export GITHUB_TOKEN=ghp_xxx` 后重试。

**Q：工作流提示 push 失败？**
分支开启了保护规则时，令牌无法直接推送。请为 `github-actions[bot]` 放行，或改用 PAT / 手动提交。

**Q：Release 里是 zip 包而不是 .ipa？**
本项目只识别 `.ipa` 资产。可以用 `assetPattern` 放宽匹配，但 zip 无法被 AltStore 直接安装，需要仓库提供 `.ipa`。

**Q：为什么版本号和 Release 的 tag 不一样？**
版本号取自 IPA 内的 `CFBundleShortVersionString`（AltStore 靠它判断更新），build 号取自 `CFBundleVersion`，tag 只用于排序。

---

## 九、免责声明

本项目只做「把 GitHub Releases 里的 IPA 整理成软件源」这件事，不分发、不修改、不签名任何应用。
所收录 App 的版权归各自作者所有，请遵守对应仓库的开源协议与所在地法律法规。
