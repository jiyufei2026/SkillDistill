# SkillDistill 存量代码体检与改造路线图

> 基线：`feature/local-storage` 分支当前快照（单 commit `43935d9`，工作区干净）。
> 范围：`app.py`、`src/**`、`templates/index.html`、依赖与文档；`skills2app/` 未接入主流程，本次不计入。
> 结论口径：只依据仓库实际代码，所有位置均给出文件与行号，可直接复核。

---

## 0. 结论摘要

- **架构形态**：Flask 单文件 + 进程内 `dict` 任务表 + 线程池直跑，业务核心在 `src/pdf_to_skills.py`。无测试、无 CI、无锁、无队列。
- **三处必须先处理的红线**（详见风险表 R1–R3）：
  1. `USE_LOCAL_DB=true` 时，本地 SQLite 适配器的 `update()/delete()` 在链式过滤条件生效前就落库 → **全表被改或全表被删**；
  2. `GET /api/jobs` 无鉴权，且把 `jobs` 里的 `token` 原样返回 → **任意访客可拿到所有登录用户的令牌**；
  3. `dev_token_*` 在非 DEV_MODE 下依然被接受，管理员判定是手机号后缀匹配 → **可伪造管理员，绕过配额**。
- **不适合立刻大拆**：当前没有任何回归测试，`app.py` 的 16 个路由与 `jobs` 全局字典、S3/本地存储、配额读写深度耦合。任何"先拆文件"的动作都无法验证等价性。
- **推荐节奏**：先建防护网（阶段 1）→ 打安全补丁（阶段 2）→ 收任务状态（阶段 3）→ 修存储与配额一致性（阶段 4/5）→ 再谈解析/LLM 质量与 `app.py` 拆分（阶段 6/7）。每个阶段独立可回滚，不与功能改动混在一个 PR。

---

## 1. 现状地图

### 1.1 运行时拓扑与 import 期副作用

```
app.py (1739 行, 16 路由)
├── 模块级副作用（import 即执行）
│   ├─ L101-112  生成/读取 data/.secret_key   ← 依赖 safe_log，但 safe_log 定义在 L119
│   ├─ L157-168  创建 /tmp/pdf2skills_uploads、/tmp/pdf2skills_outputs
│   ├─ L171      jobs = {}                    ← 全部任务状态只存在内存
│   └─ L274-275  restore_jobs_from_disk() + restore_jobs_from_database()
│                 ← 启动时同步扫盘 + 全量拉 Supabase user_skills
├── src/pdf_to_skills.py (1822 行)
│   ├─ PDFExtractor            L193-651
│   ├─ SemanticDensityAnalyzer L658-882   （内部再开 ThreadPoolExecutor）
│   ├─ KnowledgeFuser          L889-973
│   ├─ StandardSkillGenerator  L980-1215
│   ├─ BookSkillBuilder        L1223-1507 （SKILL.md / chapters / glossary / patterns / cheatsheet）
│   └─ PDF2SkillsPipeline      L1514-1780
├── src/storage/s3_storage.py (318 行)   S3 与本地目录双实现，靠 USE_LOCAL_STORAGE 切换
├── src/storage/database/
│   ├─ supabase_client.py (113 行)       按 USE_LOCAL_DB 返回 Supabase 或 SQLite 客户端
│   ├─ local_db.py (165 行)              用 QueryBuilder 模拟 Supabase 链式 API
│   └─ model.py (64 行)                  SQLAlchemy 模型（仅文档/建表参考）
├── src/llm/local_llm.py (100 行)        OpenAI 兼容客户端（外层 3 次循环 × 每次 max_retries=2，最坏 9 次请求）
└── templates/index.html (6868 行, 264KB) 原生 JS SPA，上传/轮询/预览逻辑各存在 2-3 份
```

要点：进程启动即访问磁盘与远端数据库；任务状态不落库（只落 `user_skills` 的完成记录）；**单进程假设贯穿全局**。

### 1.2 主流程调用链

```
POST /api/upload                         app.py:559-648
├─ get_user_from_token(token)            app.py:1027-1108   ← 每次上传查一次 DB
├─ is_admin / remaining_tasks 校验        app.py:576-581
├─ secure_filename + file.save           app.py:599-601
├─ upload_original_file()                s3_storage.py:152-198（同步，阻塞上传响应）
├─ jobs[job_id] = {... 'token': token}   app.py:616-629
└─ threading.Thread(process_pdf)         app.py:632-635（无并发上限、无超时）

process_pdf                              app.py:335-530
├─ 建/清 output_dir                      app.py:368-377
├─ PDF2SkillsPipeline(...).run()          app.py:396-410
│   ├─ Stage1 PDFExtractor.extract()      pdf_to_skills.py:303-446
│   │   ├─ pdfplumber 逐页提取             L325-329
│   │   ├─ CID 判定 → 清洗/OCR 采样 15 页  L333-366, L257-301
│   │   ├─ TOC 标题匹配 / 页码切分          L368-438, L448-576
│   │   └─ 小章节合并                       L578-612
│   ├─ Stage2 SemanticDensityAnalyzer      L1588-1601 → L680-749
│   │   └─ 3 线程 × 5 章/批，调 LLM 打密度分  L725-746, L751-858
│   ├─ Stage3 KnowledgeFuser.fuse()        L1604-1610 → L895-935（Jaccard 相似度分组）
│   └─ Stage4 StandardSkillGenerator       L1613-1633 → L987-1215（逐组调 LLM，sleep 0.5s）
├─ pipeline.save_results()                L426 → pdf_to_skills.py:1641-1704
│   └─ BookSkillBuilder.build()           L1299-1330（再调 1 次 LLM 生成书名/slug）
├─ create_zip()                           app.py:433-434, L532-551
├─ upload_job_outputs()                   app.py:446-454 → s3_storage.py:68-149（同步）
├─ Supabase insert user_skills            app.py:456-488
└─ 扣配额（读-改-写）                      app.py:490-499
```

```
GET /api/status/<job_id>                 app.py:650-724
├─ 内存命中 → 返回
└─ 未命中 → 扫 output_dir/metadata.json 反推 completed（app.py:657-705）

GET /download/<job_id>                   app.py:862-919
├─ 查 user_skills.zip_storage_key → 签名 URL（返回 JSON 而非文件）  L866-881
└─ 回退本地 skills_output.zip（含重启后扫盘）                      L883-919
```

前端对应：上传 `index.html:5561` 与 `6759`（两份）；轮询 `5622 / 5759 / 5879`（三份）；下载 `5300`、`4615`。

### 1.3 认证链路

| 环节 | 位置 | 现状 |
|------|------|------|
| 发码 | `app.py:1185-1267` | DEV_MODE 直接返回固定码 `123456`（L1218）；生产走阿里云 SMS（L1111-1182）；**无发送频控/冷却** |
| 校验登录 | `app.py:1270-1475` | DEV_MODE 收 `123456`（L1310）；生产用内存 `verification_codes`（L92），5 分钟过期、3 次尝试 |
| 建号 | `app.py:1414-1447` | `user_{phone}_{8hex}` + `token_{user_id}_{hex}`，写 `users` 表 |
| 令牌载体 | `app.py:95, 1450` | 仅 `active_tokens` 内存字典；**不过期、无锁、重启即失效** |
| 令牌解析 | `app.py:1027-1108` | 三种格式：`dev_token_*`（L1031，**未判 DEV_MODE**）、内存 token（L1054）、Supabase JWT（L1071） |
| 管理员 | `app.py:1019-1025` | `phone.endswith(ADMIN_PHONE)`，`ADMIN_PHONE` 默认硬编码 `13994239422`（L79） |

### 1.4 配额链路

- 上传时读：`app.py:573-581`，用 `get_user_from_token()` 返回的 `remaining_tasks`（可能是 `active_tokens` 缓存值或 DB 值）。
- 扣减时点：任务**成功完成之后**，`app.py:490-499`；管理员不扣（L491）。
- 语义：`remaining_tasks` 为剩余次数，`total_tasks_used` 累加；`-1` 仅作为响应里"无限"的展示值（L638、L1351、L1453、L1551）。
- 特征：**先执行后扣费**、**读-改-写非原子**、**无下限保护**、失败任务不扣费（这本身合理，但与"预占"语义不一致）。

### 1.5 存储与回退

| 数据 | 主存 | 回退/冗余 | 位置 |
|------|------|-----------|------|
| 上传原件 | `/tmp/pdf2skills_uploads/{job}_{name}` | S3 `uploads/{user}/{job}/...` | `app.py:599-610`、`s3_storage.py:152-198` |
| 生成结果 | `/tmp/pdf2skills_outputs/{job}/` | S3 `skills/{user}/{job}/...` | `app.py:368`、`s3_storage.py:68-149` |
| 任务状态 | 内存 `jobs` | 磁盘 `metadata.json` / DB `user_skills` | `app.py:171-275, 650-705` |
| 下载 | DB 里的 `zip_storage_key` → 签名 URL | `/tmp` 本地 zip | `app.py:866-919` |
| 本地模式下载 | 动态注册路由 `/api/local-download/{key}` | 已有静态路由 `/api/local-download/<path>`（L921） | `s3_storage.py:213-240` |

降级断点：
1. S3 上传失败只记日志，任务仍 `completed`，DB 里 key 为空（`app.py:446-454`）；
2. **DB 记录缺失时无法从 S3 反查下载**，只认 `/tmp`（`app.py:883-919`），而 `/tmp` 随时会被清；
3. 本地模式在请求路径内 `app.add_url_rule()`，每次生成不同 endpoint（`hash(key)%100000`），存在冲突与 `url_map` 膨胀风险；
4. `metadata.json` 里的 `source` 是完整临时路径（`pdf_to_skills.py:1759`），重启恢复出的 `filename` 带 `job_id` 前缀（`app.py:202`）。

### 1.6 16 个路由分组

| 组 | 路由 | 位置 | 鉴权 | 备注 |
|----|------|------|------|------|
| 页面 | `GET /` | 553 | 无 | 直接 `send_file` 模板 |
| 认证（4） | `POST /api/auth/send-code` | 1185 | 无 | 无频控 |
| | `POST /api/auth/verify-code` | 1270 | 无 | DEV_MODE 固定码 |
| | `POST /api/auth/logout` | 1478 | 弱 | 仅删内存 token |
| | `GET /api/user/status` | 1520 | Bearer | |
| 上传与任务（4） | `POST /api/upload` | 559 | Bearer | 同步传 S3 原件 |
| | `GET /api/status/<job_id>` | 650 | **无** | 返回完整 traceback（L722） |
| | `POST /api/stop/<job_id>` | 726 | **无** | L768-778 是不可达死代码 |
| | `DELETE /api/delete/<job_id>` | 780 | **无** | 可删他人任务与 S3 对象 |
| 结果与产物（5） | `GET /download/<job_id>` | 862 | **无** | 有 S3 key 时返回 JSON |
| | `GET /api/local-download/<path>` | 921 | **无** | 本地模式直读 `data/storage` |
| | `GET /api/metadata/<job_id>` | 957 | **无** | |
| | `GET /api/skill/<job_id>/<file>` | 979 | **无** | 有路径校验（L986-990） |
| | `GET /api/featured-skills` | 1665 | 可选 | 匿名可读任意用户成品 |
| 用户数据（1） | `GET /api/user/skills` | 1568 | Bearer | 会回写 `skills_data`（L1617） |
| 内部/调试（2） | `GET /api/jobs` | 946 | **无** | **返回全部 job（含 token）** |

文档漂移：`API.md` 只覆盖 13 个（缺 `/`、`/api/jobs`、`/api/local-download`），且未描述 `/download` 可能返回 JSON 的分支。

---

## 2. 风险清单（按 影响 × 概率 排序）

评分：影响 1–5，概率 1–5，乘积即排序依据。证据列可直接跳到代码。

| # | 风险 | 位置（文件:行 / 函数） | 影响 | 概率 | 分 | 触发条件与后果 |
|---|------|------------------------|------|------|----|----------------|
| R1 | 本地 DB 的 `update()/delete()` 在 `.eq()` 之前执行 | `local_db.py:100-108`（`QueryBuilder.update/delete`），调用点 `app.py:495`、`app.py:846`、`app.py:1617` | 5 | 5 | 25 | `USE_LOCAL_DB=true` 下，扣配额会更新**所有用户**、删任务会**清空 user_skills**；每次调用必现 |
| R2 | `/api/jobs` 无鉴权且回传 `token` | `app.py:946-955`（`list_jobs`，仅过滤 `thread`）+ `app.py:616-629`（写入 `token`） | 5 | 5 | 25 | 任何能访问服务的人一次 GET 即拿到全部用户令牌、手机号、文件名；可直接接管账号、越权删除 |
| R3 | `dev_token_` 在任何模式被信任 + 管理员按手机号后缀判定 | `app.py:1031-1051`、`app.py:1019-1025` | 5 | 4 | 20 | 生产环境构造 `dev_token_dev_user_+8613994239422` 即成为管理员，无限配额、可读任意数据 |
| R4 | `jobs` 全局字典无锁，删除/停止与工作线程竞争 | `app.py:171`、`app.py:335-530`、`app.py:801`、`app.py:951` | 4 | 4 | 16 | 删除任务后线程继续写 `jobs[job_id]` → `KeyError` 落在 except 里再次抛错（L509）；`list_jobs` 迭代中增删 → `RuntimeError`；停止后线程仍可把状态改回 `completed` |
| R5 | EPUB 被允许但解析器只支持 PDF | `app.py:159, 592-593`；`pdf_to_skills.py:325`（`pdfplumber.open`） | 4 | 5 | 20 | 任何 `.epub` 上传都会异常 → 0 章节 → **0 技能却标记 completed**，用户拿到空包 |
| R6 | 首次启动 `safe_log` 未定义 | `app.py:112` 调用，`app.py:119` 才定义 | 5 | 3 | 15 | 无 `SECRET_KEY` 且无 `data/.secret_key` 时 import 抛 `NameError`，服务起不来（全新环境/容器重启必现） |
| R7 | 配额非原子、上传时用缓存值、无下限 | `app.py:573-581`、`app.py:490-499` | 3 | 5 | 15 | 并发上传可超发；并发完成互相覆盖导致少扣；可减到负数 |
| R8 | 结果类路由全部无鉴权（IDOR） | `app.py:862, 921, 957, 979` | 4 | 3 | 12 | 知道/枚举 `job_id` 即可下载、预览、删除他人产物；配合 R2 无门槛 |
| R9 | 存储降级链有缺口 + 动态注册路由 | `app.py:446-454, 883-919`；`s3_storage.py:213-240` | 3 | 4 | 12 | DB 写失败或记录丢失时下载直接 404；本地模式 url_map 随请求增长、endpoint 可能撞名 |
| R10 | LLM 输出解析裸切片、失败静默降级 | `pdf_to_skills.py:872-882, 1185-1195`；降级 `1197-1215` | 3 | 5 | 15 | 代码围栏/截断/多余文本都会解析失败，产出模板化"技能"仍标成功；用户无法察觉质量塌陷 |
| R11 | 生成物 YAML frontmatter 可能非法 | `pdf_to_skills.py:101-108`、`1336-1345` | 3 | 4 | 12 | `description` 未转义、含冒号/引号/换行时 SKILL.md 无法被 Claude Code 解析；`generated` 硬编码 `2026-09-24` |
| R12 | 前端 `innerHTML` 渲染其他用户的 LLM 内容 | `index.html:4279, 4449, 4973`（`renderMarkdownEnhanced`/`highlightSkillCode`） | 4 | 3 | 12 | `/api/featured-skills` 匿名可读，恶意 PDF 可在首页注入脚本（存储型 XSS） |
| R13 | 任务无并发上限、无超时；PDF 无页数上限 | `app.py:632`；`pdf_to_skills.py:325-329` | 3 | 4 | 12 | 若干大 PDF 同时上传即打满内存/CPU；OCR 采样（150dpi × 15 页）同步阻塞数分钟 |
| R14 | 启动同步全量恢复 | `app.py:274-275`、`app.py:223-271` | 3 | 4 | 12 | 启动阻塞在 DB/网络；`user_skills` 全表进内存，无上限 |
| R15 | 乱码/扫描件判定单一，空结果仍成功 | `pdf_to_skills.py:227-239`（CID 比例算法与注释不符）、`303-446` | 3 | 4 | 12 | 扫描版（无文本层）→ 0 章节 → 0 技能仍 `completed`；仅识别 `(cid:n)` 一种乱码 |
| R16 | 前端上传/轮询逻辑重复 2–3 份 | `index.html:5561/6759`、`5622/5759/5879` | 3 | 4 | 12 | 改一处漏两处，行为不一致（超时、鉴权头、错误提示各不相同） |
| R17 | 无测试、无 CI、无依赖锁定完整 | 全仓；`requirements.txt:1-37` | 5 | 5 | 25（过程风险） | 任何重构无法验证等价；`requirements.txt` 缺 `supabase`、`alibabacloud_dysmsapi20170525`、`alibabacloud_tea_openapi`、`sqlalchemy`，`.coze` 构建后运行时才炸 |
| R18 | 令牌只在内存、不过期、多进程失效 | `app.py:95, 1054-1068, 1450` | 3 | 4 | 12 | 重启全员掉线；一旦上多 worker，鉴权随机失败；令牌永不过期 |
| R19 | 发码无频控 | `app.py:1185-1267` | 2 | 4 | 8 | 短信费用被刷；阿里云流控报错对用户表现为 500 |
| R20 | 死代码与重复实现 | `app.py:281-333`（`extract_text_from_pdf` 无调用）、`app.py:768-778`（不可达）；`pdf_to_skills.py:1706-1751`（`_generate_index` 无调用） | 2 | 5 | 10 | 误导后续改造；`index.md` 从未生成但 S3 层仍在处理该键 |
| R21 | 能力开关默认不安全 | `app.py:76`（`DEV_MODE` 默认 true）、`app.py:79`（管理员手机号硬编码） | 4 | 2 | 8 | 忘配环境变量即生产开放固定验证码登录 |

> R17 属于"元风险"：它不直接伤用户，但会让 R1–R16 的修复无法证明有效，因此列为阶段 1 的强制前置。

---

## 3. 分阶段改造路线图

原则：**重构与功能分离**；每阶段一个可独立 revert 的提交序列；每阶段结束必须有可复现的验证脚本；先加"保护"再加"改变"。

### 阶段 0：冻结与基线（0.5 天，无代码行为变更）

- 目标：让"改坏了"可被发现。
- 范围：锁定 `feature/local-storage` 为改造基线；把当前 `main`/分支状态、依赖版本、样例输入落档；确认部署形态（单进程？worker 数？`/tmp` 生命周期）。
- 验证：`git status` 干净；`python3 -m py_compile` 全绿；记录一次真实任务的完整日志与产物（作为 golden 参考）。
- 回滚：无代码变更，无需回滚。

### 阶段 1：防护网（2–3 天，仅新增 `tests/` 与脚本）

- 目标：把"主流程能跑通"变成可重复断言。
- 范围：
  - 新增 `tests/`（pytest），只测**现状行为**，不修 bug；
  - `tests/fixtures/`：3 页文字版 PDF、CID 乱码中文 PDF、扫描版 PDF、一个 EPUB、若干 LLM 响应 JSON（录制/伪造）；
  - LLM 打桩：注入假 client 到 `PDF2SkillsPipeline`，避免真实调用；
  - 冒烟脚本：启动 `DEV_MODE=true USE_LOCAL_DB=true USE_LOCAL_STORAGE=true`，走 登录→上传→轮询→下载。
- 验证：`pytest -q` 全绿；冒烟脚本在 5 分钟内跑完一次完整任务。
- 回滚：纯新增文件，删除即可。

### 阶段 2：安全闸门（2–3 天，小步按路由上线）

- 目标：先堵"未鉴权 + 令牌泄露 + 伪造管理员"三类洞。
- 范围（每条独立提交、独立回滚）：
  1. `/api/jobs` 加登录鉴权 + 字段白名单，只返回当前用户自己的任务（不是管理员视图），响应字段限定为 `job_id/status/filename/progress/current_step/uploaded_at/total_skills/download_url`（不含 `token`/`user_id`/`phone`/`should_stop`）；
  2. `jobs` 不再保存 `token`（`process_pdf` 已不使用该参数）；
  3. `dev_token_*` 仅在 `DEV_MODE` 下接受；管理员判定改为 `ADMIN_PHONES` 环境变量中的完整手机号列表精确匹配（未配置则无管理员），移除默认硬编码手机号；
  4. `/download`、`/api/metadata`、`/api/skill`、`/api/local-download` 加"本人或管理员"校验；
  5. `send-code` 加冷却与单号码/单 IP 频控。
- 验证：新增接口级测试（未登录/无效 token → 401；他人 job → 403；`/api/jobs` 只返回本人任务且响应不含 `token`/`user_id`/`phone`）；手工用两份 token 交叉访问。
- 回滚：按提交 revert；第 4 项若前端未带 token，需先确认前端所有调用都带 `Authorization`（当前 `index.html:4906/4963/5300` 的 `fetch` 部分未带头，**必须同批修改**）。

### 阶段 3：任务状态机与并发（3–4 天）

- 目标：让 `jobs` 可被并发安全读写，终态不可逆。
- 范围：抽出 `JobStore`（锁 + 状态迁移表 + 终态冻结）；`delete` 改为协作式取消（置标记 → 等线程退出 → 清文件）；`stop` 后禁止回写 `completed`；`/api/status` 错误信息脱敏；`process_pdf` 所有 `jobs[job_id]` 访问走 store。
- 验证：并发测试（同时 5 上传 + 2 删除 + 轮询）；断言无异常日志、无 `KeyError`、状态不回退。
- 回滚：仓库内没有保留旧实现（原 `jobs` 字典访问已在 #10 `5fbd486` 被 `JobStore` 整体替换，没有平行分支或开关），回滚只能按提交 `git revert <sha>`，不能靠换回字典访问层。

### 阶段 4：存储一致性（3 天）

- 目标：下载永远有确定的回退顺序，本地模式不再动态注册路由。
- 范围：定义 `StoragePort`（`put/get_url/delete/read_json`）；下载链改为 `DB key → S3 → 本地 → 404` 并记录命中层级；本地模式统一走静态 `/api/local-download/<path>`；S3 失败时在 `user_skills` 标记 `storage_state=local_only`（**状态：未实现，属未来设计**——表里没有该列，也没有任何读写代码；当前口径是下载时运行时推断，命中层级只写日志不落库，落地需要 Supabase schema 迁移，详见 `docs/storage-consistency.md` §2.4）。
- 验证：三组用例（S3 正常 / S3 失败 / `/tmp` 被清）下载均成功或给出明确可诊断错误。
- 回滚：`StoragePort` 默认实现即旧逻辑，切开关即回退。

### 阶段 5：配额原子化（2 天）

- 目标：不超发、不少扣、不为负。
- 范围：上传时"预占"（条件更新 `remaining_tasks > 0` 再 `-1`），失败/停止时释放；完成后只累加 `total_tasks_used`；DB 层提供原子方法（Supabase RPC 或本地 SQLite 事务），修正 `local_db.py` 链式语义（见第一批）。
- 验证：并发 10 个上传 with `remaining_tasks=1` → 仅 1 个成功；失败任务不净扣；管理员不受限。
- 回滚：预占逻辑开关化，关闭即回到"完成后扣减"。

### 阶段 6：解析与 LLM 质量（4–5 天）

- 目标：让"失败"和"低质"可见，而不是伪装成成功。
- 范围：EPUB 明确支持或明确 400 拒绝；乱码判定改为可解释指标并补扫描件检测（0 文本层 → 明确失败）；LLM 解析抽公共 `parse_json_block()`（去围栏、截断修复、schema 校验），解析失败一次即写 `degraded=true` 继续（解析层不重试；重试只在 `src/llm/local_llm.py` 的传输层：`LocalLLMClient.invoke()` 外层循环 `max_attempts=3`（L82-96），每次调用底层 `ChatOpenAI(max_retries=2)`（L50，1 次初始 + 2 次重试），最坏 3×3=9 次请求，本次不改该行为）；`Skill.to_markdown` 改用 YAML 序列化；去掉硬编码日期与模型名（走环境变量）。
- 验证：golden 样例集对比（章节数、技能数、frontmatter 可被 YAML 解析、降级标记正确）。
- 回滚：解析器与生成器均为纯函数级替换，按函数 revert。

### 阶段 7：前端收敛（3 天）

- 目标：一份上传、一份轮询、一份渲染。
- 范围：抽出 `handleFileUpload()`/`pollJob()` 单例（早期草稿写作 `uploadBook()`，该名字全仓从未存在过，实际实现是 `templates/index.html` 里的 `handleFileUpload`）；LLM 内容渲染前统一转义或接 sanitizer；`fetch` 统一注入鉴权头。
- 验证：浏览器回归（Playwright 驱动的真实 Chrome）下列清单（5 条主路径 + 在途守卫），并跑 XSS 样例（含 `<img onerror>` 的解析内容不执行）；2026-12-20 已全部勾上，见下条验收记录：
  - [x] 登录
  - [x] 上传 PDF
  - [x] 轮询进度
  - [x] 预览技能
  - [x] 下载 ZIP
  - [x] 上传途中重复触发应被在途守卫拒绝
- 回滚：按 commit 回退，不设页面开关。收敛目标就是「一份实现」，新旧函数并存与这个目标天然冲突——并存期一旦开开关，两份实现都留活口，回退时也无法证明线上只跑了一份。精度要求：阶段 7 是多个 PR 合进来的，回退须按本阶段的合并提交列表逐个 revert（`git revert <sha1> <sha2> …`），只退最后一个会留下半套实现。
- 阶段 7 相关合并提交清单（按 `git log --first-parent feature/local-storage` 核对）：

  | PR | 提交 | 内容 | 回退归属 |
  |----|------|------|----------|
  | #40 | `91d742e` | 前端预览/卡片统一转义，事件改 data-* 委托（阶段 7 XSS） | 功能提交 |
  | #45 | `d5df538` | 抽出 pollJob 单例（阶段7 轮询收敛 1/4） | 功能提交 |
  | #50 | `745cdf5` | 首屏轮询迁移到 pollJob(silent)（阶段7 2/4） | 功能提交 |
  | #52 | `35098fc` | 上传轮询迁移到 pollJob(notify)，轮询收敛完成（阶段7 3/4） | 功能提交 |
  | #59 | `83baa6c` | 统一前端请求鉴权头（阶段7 4/4） | 功能提交 |
  | #69 | `706f1c7` | 上传补在途单例守卫并新增契约测试（验收清单「在途守卫」） | 功能提交 |
  | #70 | `d15311d` | 弹窗 helper 改 textContent，堵住上传/状态文案 XSS（功能提交；验收复测见下） | 功能提交 |
  | #74 | `1baa111` | 提示弹窗层级提到登录弹窗之上，登录时「验证码已发送」按钮可点 | 前端修复（PR 标题未标阶段 7） |
  | #72 | `5d02a5c` | 阶段 7 收尾补验收记录与补丁代推入口 | 纯文档；其中 AGENTS.md 改动与阶段 7 无关，不要随功能一起 revert |

  回退功能时按清单逐个 `git revert <sha>`（#40、#45、#50、#52、#59、#69、#70；#74 为登录弹窗层级修复，可视需要一并回退）；#72 仅文档，不参与功能回退。
- 验收记录（2026-12-20，Playwright 驱动的真实 Chrome）：
  - 上述 5 条主路径 + 在途守卫全部通过；
  - 环境说明：当次没有真实 LLM Key，走离线降级（dummy Key + 不可达 endpoint），产物 `degraded=true`；阶段 7 验的是前端链路（上传、轮询、渲染、下载），降级产物不影响本阶段结论；
  - 弹窗注入时间线：当次回归实测**会执行**——三个 helper 各触发一次 `onerror`；#70 修复后已在 PR head 复测，0 次 `onerror`、0 个 `img` 元素、0 次 `/x` 请求；
  - 内容渲染路径的 `<img onerror>` 不执行；三个 helper（`showSuccessModal`/`showErrorModal`/`showConfirmModal`）的 `textContent` 写法由契约测试 `tests/test_frontend_xss_contract.py` 守着；
  - 证据截图与日志不在仓库内，见当次任务产物。

### 阶段 8：`app.py` 拆分（最后，5–7 天）

- 目标：按边界拆 blueprint：`auth` / `upload` / `jobs` / `quota` / `storage` / `download`，`app.py` 只保留装配与配置。
- 前提：阶段 1–6 完成，接口级测试覆盖所有 16 路由。
- 验证：拆分前后同一组接口测试全绿、响应体逐字段一致。
- 回滚：blueprint 注册开关；拆分不改变函数体，先"搬家"后"改逻辑"。

---

## 4. 第一批 1–3 个具体改造项

> 选择标准：影响最大、改动最小、验证最直接、与后续阶段无耦合。

### 项 1：修复本地 SQLite 链式 `update/delete` 语义（对应 R1）

- 涉及文件：`src/storage/database/local_db.py`（`QueryBuilder`，L71-116）。
- 预期改动：`update()`/`delete()` 不再立即执行，改为记录"待执行操作"，在 `execute()` 时对当时已带过滤条件的 `_query` 执行；`insert()` 保持即时。保持与 Supabase 语义一致（`table().update({}).eq().execute()`）。
- 影响面：`app.py:495`（配额）、`app.py:846`（删记录）、`app.py:1617`（回写 `skills_data`）三处行为从"全表"变为"单行"——这是**修复**，需要在 PR 描述中显式标注。
- 测试：新增 `tests/test_local_db.py`
  - 用例 A：3 个用户，只更新其中 1 个的 `remaining_tasks`，断言其余不变；
  - 用例 B：3 条 `user_skills`，按 `job_id` 删除，断言只少 1 条；
  - 用例 C：`update` 后 `execute()` 返回受影响行（保持调用方不依赖返回值）。
- 样例数据：临时 SQLite（`tmp_path`），无需真实 PDF。
- 回滚：单文件 revert；无迁移、无数据格式变化。

### 项 2：`/api/jobs` 收口 + 任务表不再存令牌（对应 R2、部分 R3/R8）

- 涉及文件：`app.py:616-629`（写入）、`app.py:335-530`（`process_pdf` 不再需要 `token`）、`app.py:946-955`（读取）。
- 预期改动：`jobs[job_id]` 删除 `token` 字段；`/api/jobs` 要求登录身份并只返回当前用户自己的任务（不做管理员视图），字段走白名单（`job_id/status/filename/progress/current_step/uploaded_at/total_skills/download_url`），不含 `token`/`user_id`/`phone`/`should_stop`。
- 测试：`tests/test_jobs_endpoint.py`
  - 无 token / 无效 token → 401；登录用户 → 200 且只能看到本人任务（他人任务不可见）；响应 JSON 中不含 `token`/`phone`/`user_id`/`should_stop`；
  - 上传后 `jobs[job_id]` 断言无 `token` 键。
- 样例数据：`DEV_MODE=true` 下用固定码登录两个用户；管理员身份由 `ADMIN_PHONES` 配置的完整手机号决定（未配置则无管理员）。
- 回滚：单 commit revert；若前端有依赖 `/api/jobs` 的调试逻辑（当前仅内部使用），回退无副作用。

### 项 3：修掉 import 期 `NameError` 并把启动自检前置（对应 R6、R21）

- 涉及文件：`app.py:99-154`。
- 预期改动：把 `safe_log` 定义（或改用 `logging.getLogger(__name__)`）移到密钥初始化之前；`DEV_MODE` 默认值改为 `false` 并在启动日志显式打印当前模式与关键开关（`DEV_MODE/USE_LOCAL_DB/USE_LOCAL_STORAGE`），缺失 `SECRET_KEY` 时生成并告警（保留现逻辑）。
- 测试：`tests/test_startup.py`
  - 子进程 `env -u SECRET_KEY` + 空 `data/` 启动，断言进程不因 `NameError` 退出；
  - 断言启动日志包含三个开关的取值；
  - `curl /` 返回 200。
- 样例数据：无（需先有依赖环境；若 CI 无 `coze_coding_dev_sdk`，用 `pytest.importorskip` 或 stub 模块）。
- 回滚：单 commit revert；行为变化仅"默认模式"一项，需在发布说明标注。

> 三项之间无依赖，可并行；建议顺序 1 → 2 → 3（1 是本地模式的正确性基础，2 是泄露面最大，3 是环境门槛）。

---

## 5. 附：技术债与文档漂移清单

| 类别 | 项 | 位置 |
|------|----|------|
| 死代码 | `extract_text_from_pdf()` 无调用、`PyPDF2` 未用、`render_template_string` 未用 | `app.py:15, 36, 281-333` |
| 死代码 | `stop_job` 中 `return` 之后还写了一段停止逻辑 | `app.py:768-778` |
| 死代码 | `_generate_index()` 无调用，`index.md` 从未产出（但 S3 层仍在处理该键） | `pdf_to_skills.py:1706-1751`；`s3_storage.py:136-146` |
| 重复 | `_extract_text_from_response` / `_parse_json_response` 两个类各一份 | `pdf_to_skills.py:860-882, 1173-1195` |
| 重复 | `_use_local_llm` / `_get_llm_client` 在 `app.py` 定义但无人调用 | `app.py:44-54` |
| 硬编码 | 模型名 `doubao-seed-2-0-lite-260215` 写死两处 | `pdf_to_skills.py:819, 1138` |
| 硬编码 | SKILL.md 中 `generated: 2026-09-24` | `pdf_to_skills.py:1344` |
| 硬编码 | 管理员手机号默认值 | `app.py:79` |
| 阻塞 | 后台线程里仍用 `traceback.print_exc()`（与 `safe_log` 策略矛盾） | `pdf_to_skills.py:443, 850, 1170` |
| 依赖 | `requirements.txt` 缺 `supabase`、`alibabacloud_dysmsapi20170525`、`alibabacloud_tea_openapi`、`sqlalchemy` | `requirements.txt` |
| 文档 | `API.md` 缺 3 个路由，`/download` 双形态未说明；`README.md` 仍描述已移除的 MinerU/SiliconFlow 管线 | `API.md`、`README.md` |
| 配置 | `.gitignore` 忽略 `_*.py`，工具脚本可能被静默忽略 | `.gitignore:67` |

### 测试缺口（按优先级）

1. 无任何接口级测试 → 阶段 1 必须补齐 16 路由的契约测试（含 401/403/404 分支）。
2. 无 PDF 解析快照测试 → CID/扫描/正常三类样本缺一不可。
3. 无 LLM 打桩 → 当前任何测试都会真实调用模型，不可在 CI 运行。
4. 无本地模式端到端测试 → R1 这类"只在本地模式出现"的缺陷无法被提前发现。

---

## 6. 模块边界规则（供后续评审使用）

1. **路由层不碰文件系统与 LLM**：路由只做参数校验、鉴权、调用服务、序列化响应。
2. **任务状态只经 `JobStore` 修改**，禁止在业务代码里直接写 `jobs[...]`。
3. **存储只经 `StoragePort`**，禁止在业务代码里直接拼 S3 key 或 `shutil.copy`。
4. **配额只经 `QuotaService`**，且必须原子；任何读-改-写视为评审阻塞项。
5. **LLM 输出必须先过 schema 校验**才能进入生成物；降级必须显式标记。
6. **每个 PR 只做一件事**：安全修复、行为变更、结构搬迁不得混提；结构搬迁类 PR 要求"函数体不变"。
