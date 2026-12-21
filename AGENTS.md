# PDF2Skills - 项目说明

## 项目概览
PDF 转 Skills 的 Web 应用，支持文件上传、AI 处理生成知识技能单元、在线预览和下载。上传入口仅接受 PDF；EPUB 会被明确拒绝（400），解析器未支持。

## 技术栈
- **后端**: Python 3.12 + Flask
- **PDF 解析**: pdfplumber, PyPDF2
- **LLM 集成**: coze-coding-dev-sdk
- **短信服务**: 阿里云 SMS (alibabacloud_dysmsapi20170525)
- **数据库**: Supabase (Auth + Database)
- **对象存储**: S3 兼容存储 (coze-coding-dev-sdk S3SyncStorage)
- **前端**: 原生 HTML/CSS/JavaScript (SPA)

## 构建和运行命令
```bash
# 安装依赖
pip install -r requirements.txt

# DEV_MODE 默认 false（未设置即生产模式），开发调试需显式开启

# 开发模式启动 (固定验证码 123456)
DEV_MODE=true python3 app.py

# 生产模式启动 (阿里云短信)
DEV_MODE=false python3 app.py
```
应用监听 5000 端口。

## 环境准备（每个新沙箱第一条命令）
- 执行 `git config --global fetch.prune true`。
- 作用：fetch/pull 时自动清掉远端已删分支的本地引用，避免平台按本地 ref 把已删分支恢复。
- 与既有规范的关系：仍需「先删本地、再删远端、最后 prune」，prune 只是兜底。
- **补 refspec（新沙箱默认只抓默认分支）**：新沙箱/浅克隆的 `remote.origin.fetch` 往往只映射默认分支，`git fetch --prune` 覆盖不到其它分支，查源分支是否已删、比对远端分支都会看不全。先把 refspec 补全再抓：`git config --replace-all remote.origin.fetch '+refs/heads/*:refs/remotes/origin/*'`，然后 `git fetch`。`--replace-all` 不能省：直接 `git config key value` 有值不改，命令不幂等，重跑一次仍是旧的单分支映射。
- **合并收尾后复查源分支（硬性）**：上面「先删本地 → 删远端 → prune」三步完成后等 180 秒，再复查一次远端。自动删源分支实测有滞后（最短 2 分钟，最长 21.6 小时），60 秒几乎必然落到手工补删，所以等 180 秒。
  - 复查命令 `git ls-remote --heads origin <源分支名>`；`<源分支名>` 是 PR 的源分支名（如 `docs/merge-head-branch-recheck`），不要传 SHA——传 SHA 会返回空且退出码 0，会被误读成「已删」。
  - 输出为空：视为远端已删。输出非空：先确认本地分支已删（`git branch --list <源分支名>` 无输出），再执行 `git push origin --delete <源分支名>`；本地还在就先删本地，否则会重演「删后按本地 ref 重建」。
  - 本条只处理「滞后未删」；「删后重建」仍归原有的本地 ref 清理，prune 只是兜底，不替代复查。
  - 汇报固定一行：`头分支复查：已删` 或 `头分支复查：手工补删 YYYY-MM-DD HH:MM <源分支名>`。

## 核心文件结构
- `app.py` - Flask 主应用 (路由、认证、任务管理、S3 持久化、日志安全输出)
- `src/pdf_to_skills.py` - PDF 提取、语义密度分析、知识融合、Skill 生成
- `src/storage/database/supabase_client.py` - Supabase 客户端封装
- `src/storage/database/model.py` - 数据库模型定义
- `src/storage/s3_storage.py` - S3 对象存储服务层 (上传、下载、签名 URL)
- `templates/index.html` - 前端 SPA 页面
- `.env` - 环境变量配置 (阿里云 SMS 凭证等)

## API 接口
| 路由 | 方法 | 说明 |
|------|------|------|
| `/api/auth/send-code` | POST | 发送短信验证码 |
| `/api/auth/verify-code` | POST | 验证码登录/注册 |
| `/api/auth/logout` | POST | 退出登录 |
| `/api/user/status` | GET | 获取用户状态 |
| `/api/user/skills` | GET | 获取用户技能列表 |
| `/api/upload` | POST | 上传 PDF (需认证；EPUB 返回 400) |
| `/api/status/<job_id>` | GET | 查询任务进度 |
| `/api/stop/<job_id>` | POST | 停止任务 |
| `/api/delete/<job_id>` | POST | 删除任务 |
| `/download/<job_id>` | GET | 下载生成的 Skills ZIP |

## 关键逻辑
- **PDF 提取**: 先用 pdfplumber 提取文本并度量文本层质量，命中乱码规则（CID / U+FFFD / 可打印占比 / 单字符行）先清洗乱码 token 再重新度量；清洗后仍可读则继续标题检测，不可读才归因 `garbled_text` 返回 0 章节，不再自动切页、不再启用 OCR 采样
- **Skill 生成**: 章节检测 → 语义密度分析 → LLM 生成结构化 Skill
- **认证流程**: 开发模式用固定验证码，生产模式用阿里云短信
- **验证码频控**: `/api/auth/send-code` 在发短信前经 `src/rate_limit.py` 单进程内存限流器校验（同号 60 秒冷却 + 单号/单 IP 小时上限，阈值由 `SEND_CODE_*` 环境变量配置），超限返回 429 与 `Retry-After`；计数进程重启即清零
- **任务配额**: 新用户默认 10 个免费任务
- **管理员**: 由环境变量 `ADMIN_PHONES`（逗号分隔的完整手机号）显式配置；未配置时没有管理员
- **日志安全**: 使用 `safe_log()` 替代 `print()`，防止后台进程 BrokenPipeError
- **持久化存储**: 处理结果双写——本地 /tmp + S3 对象存储，数据库存储 S3 key
  - 本地文件用于即时访问和热数据处理
  - S3 用于长期持久化，即使 /tmp 被清理也能恢复
  - 数据库 user_skills 表存储 zip_storage_key、metadata_storage_key、original_file_storage_key
  - 下载接口优先从 S3 生成签名 URL，本地文件作为兼容回退
  - 启动时先从磁盘恢复 jobs，再从数据库补充恢复（S3 数据不受 /tmp 清理影响）

## 配置文件
- `.env` - 环境变量 (不提交到 Git)
- 如需本地覆盖可自建 `.env`

## 无凭据沙箱如何交付（补丁代推）
没有 GitHub 凭据的沙箱不必等人代劳：把自己的改动导出成 `git diff` 文本，交给 `.github/workflows/push-patch.yml` 代推分支并开 PR。私钥与安装令牌全程只在 CI 里，不回显、不落盘。

1. **导出补丁**：基于 `feature/local-storage` 当前 head 生成
   ```bash
   git diff > /tmp/change.patch          # 只含工作区改动；新建文件先 git add -N
   git rev-parse --short HEAD            # 记下基线提交，失败了要按它重生成
   ```
2. **投递流水线**（两个入口共用同一套 job 主体，载荷字段同名；沙箱走 `repository_dispatch`）
   - 沙箱入口：`repository_dispatch`，`event_type=deliver-patch`，只需要 `contents: write` 的令牌即可直接投递，不再需要 `actions: write`。载荷字段：`branch`、`base_ref`、`pr_title`、`pr_body`、`patch` 必填，`commit_message` 可选（留空则用 PR 标题）。
     ```bash
     jq -n --arg branch docs/my-change --arg base_ref feature/local-storage \
       --arg pr_title "docs: 一句话说明" \
       --rawfile pr_body /tmp/pr-body.md --rawfile patch /tmp/change.patch \
       '{event_type:"deliver-patch",
         client_payload:{branch:$branch, base_ref:$base_ref, pr_title:$pr_title,
                         pr_body:$pr_body, patch:$patch}}' \
       | gh api -X POST repos/jiyufei2026/SkillDistill/dispatches --input -
     # commit_message 可选：要自定义就往 client_payload 里加 --arg commit_message "docs: …" 再补一个同名字段
     ```
   - 人工入口：`workflow_dispatch` 保留，人登录后在 Actions 页面点 Run workflow（或用带 `actions: write` 的令牌调 API）。
     ```bash
     gh workflow run push-patch.yml --ref feature/local-storage \
       -f branch=fix/my-change \
       -f base_ref=feature/local-storage \
       -f pr_title="fix: 一句话说明" \
       -f pr_body="$(cat /tmp/pr-body.md)" \
       -f patch="$(cat /tmp/change.patch)"
     ```
3. **拿 PR 链接**：`gh run watch` 跟本次运行（dispatch 起的运行同样适用），运行摘要（Summary）里直接给 PR 地址；成功后直接用那个链接评审。

完全没有推送凭据的沙箱：把补丁与 PR 正文写成两个文件放进共享目录，把绝对路径报给有凭据的会话，由后者走上面的代推通道投递。

约束与失败原因对照：
- **两个入口的权限不同**：`repository_dispatch` 只需 `contents: write`；`workflow_dispatch` 要 `actions: write`（本仓库 App 只有 Contents 写、Pull requests 写、Actions 读，用 App 令牌调 workflow dispatch 会被拒 `403 Resource not accessible by integration`；没登录 GitHub 的浏览器也点不了页面上的 Run workflow）。沙箱能用的是前者，后者留作人工入口。
- 工作流文件必须先落在默认分支 `feature/local-storage` 上才能被 dispatch；只在功能分支上时 API 返回 404。
- 守卫是「只创建新分支」：分支名须匹配 `^(refactor|fix|test|docs|ci)/[a-z0-9._-]+$`；基线只允许 `feature/local-storage`；远端同名分支一律拒绝，不覆盖、不 force push。想改就换个分支名重提。
- 补丁上限 60000 字节，超限直接失败、不截断；超了拆成多个补丁分多次触发。补丁应用失败时会打出基线提交号，按它重新生成即可。
- **`client_payload` 有 64 KB 平台上限**：60000 字节补丁之上再加大段 PR 正文，余量极小，容易整条 dispatch 被平台拒掉或截断（截断后补丁尾部丢失，`git apply` 会失败）。正文写简短一些，或把补丁拆小。
- **不能改 `.github/workflows/`**：App 只有 Contents 写、Pull requests 写，没有 Workflows 写权限，流水线会主动拦截这类补丁。改工作流仍需有凭据的人推。
- 提交信息默认用 PR 标题，须以 `fix:` / `test:` / `docs:` / `ci:` / `refactor:` 开头。

## 工程踩坑（照做即可规避）
- **`gh pr edit` 在本仓库静默失效**：用它改 PR 标题或正文，退出码正常但内容不变。改用 REST `PATCH` 更新，再回读复核——这条链路上退出码同样不可信：
  ```bash
  gh api -X PATCH repos/jiyufei2026/SkillDistill/pulls/<n> \
    -f title="docs: …" -F body=@/tmp/pr-body.md
  # 复核，别信退出码
  gh api repos/jiyufei2026/SkillDistill/pulls/<n> --jq '.title, .body'
  ```
- **refspec 被收窄成只抓默认分支**：窄 refspec 下其它分支的跟踪引用根本不会出现，此前抓到过的旧引用也不会被 `git fetch --prune` 清掉，于是「源分支是否已删」「与远端分支比对」都会看漏。判据：`git branch -r` 只剩默认分支。修法照「环境准备」里「补 refspec（新沙箱默认只抓默认分支）」那条执行。
- **浅克隆下 `git show <sha>` 伪报超大 diff**：缺父提交时按空树对比，整棵树都算改动，动辄「上百文件 / 上万行」。判断真实改动应看 `git diff --stat <base>..<head>`；但 base 不在本地时会报「未知的版本」，先 `git fetch origin <base>`（或 `git fetch --deepen=<n>`）把 base 抓到本地再 diff，两者都不行才 `git fetch --unshallow`。diffstat 数量级离谱时先怀疑这条，别据此判定 PR 超限。
- **代推投递前先探测分支**：投递前执行 `git ls-remote --heads origin <branch>`，输出为空再投；非空说明分支已在，只读核对内容后直接开 PR，不要覆盖重提。其余守卫（分支名格式、允许的基线、同名一律拒绝）见上文「约束与失败原因对照」中「守卫是只创建新分支」那条，不再重复。
- **`deliver-patch` 的文本补丁对非 UTF-8 字节不是无损的**：`repository_dispatch` 投递走 `jq --rawfile`，含非法字节序列的文本 diff 会被替换成 U+FFFD，PDF 头部字节会坏。规避要「`.gitattributes` 标 `*.pdf binary` / `*.epub binary`」与 `git diff --binary` 两者同时用，不是二选一：只加 `--binary` 时，仍被判为文本的文件照样输出含原始非法字节的文本 diff，经 `jq --rawfile` 后 `git apply --check` 失败；只标 `binary` 不加 `--binary`，`git diff` 只输出 `Binary files ... differ`，`push-patch.yml:131` 的 `git apply --check` 会直接拒绝。

## 常见问题
- **BrokenPipeError**: 已通过 `safe_log()` 修复，不要在后台进程中使用 `print()`
- **PDF 中文乱码**: 自动检测 CID 编码，命中后先清洗乱码 token 再重新度量，清洗后可读继续标题检测、不可读才按 `garbled_text` 失败，OCR 采样不再参与
- **阿里云短信流控**: 新账号默认每小时 5 条，可在控制台申请提升
