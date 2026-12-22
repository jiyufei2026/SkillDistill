# 阶段 4：存储一致性改造方案

- 基线：`feature/local-storage` @ `d383097`（本地 SQLite 适配器补齐 insert/order/limit 语义，PR #12 已合并）
- 测试基线：`pytest --collect-only -q` 收集 **82** 个用例；CI `CI Smoke` 必须全绿
- 本文只做设计与切片，不改代码、不改测试；所有行号均按 `d383097` 核对
- 相关文档：`docs/architecture-audit.md`（审计基线，部分行号已漂移，见 §1.3）

---

## 1. 现状与问题清单

### 1.1 当前存储拓扑

| 层 | 位置 | 生命周期 | 是否权威 |
|----|------|----------|----------|
| 进程内任务状态 | `job_store`（`src/job_store.py`） | 进程重启即失 | 运行期权威 |
| 热输出目录 | `/tmp/pdf2skills_outputs/{job_id}/`（`app.py:188`） | 容器/重启可能被清 | 下载最后回退 |
| 热上传目录 | `/tmp/pdf2skills_uploads/{job_id}_{name}`（`app.py:187`） | 同上 | 仅处理期需要 |
| 对象存储（S3） | `skills/{user}/{job}/…`、`uploads/{user}/{job}/…`（`src/storage/s3_storage.py:7-11`） | 长期 | 下载主来源 |
| 本地对象存储 | `LOCAL_DATA_DIR/storage/…`（`s3_storage.py:28-32`，`USE_LOCAL_STORAGE=true` 时） | 长期（本地磁盘） | 本地模式下的“S3” |
| 数据库 | `user_skills`（Supabase / `local_db.py:49-63`） | 长期 | 归属与存储 key 的权威 |

**两个“本地”必须区分**：`/tmp/...` 是热目录（随时可能被清），`LOCAL_DATA_DIR/storage` 是本地模式下的持久对象存储，语义等价于 S3。后文的“本地对象存储”指后者，“热文件”指前者。

### 1.2 问题清单

“已有覆盖”一列指当前 82 个用例或已合并改动是否已经兜住该问题；标注“否”的才是本阶段要解决的净增量。

| ID | 现状（文件:行） | 影响 | 已有覆盖 |
|----|------------------|------|----------|
| S1 | 两套实现散落：`app.py:64-70` 直接导入 5 个函数；`s3_storage.py` 每个函数内部 `if _use_local_storage()` 分支（`:86`、`:169`、`:213`、`:251`、`:288`）；本地根路径重复定义（`s3_storage.py:30` 与 `app.py:1202`） | 新增后端/改 key 规则需改 N 处；两处根路径易漂移；无法为单后端写契约测试 | 部分：动态 `add_url_rule` 已在阶段 2 改为静态路由 `app.py:1193-1220`，但双实现未动 |
| S2 | `upload_job_outputs` 会写 `index_key`（`s3_storage.py:136-146`），但入库只存 3 个 key（`app.py:582-592`），删除只取这 3 个字段（`app.py:992-1006`） | `index.md` 成为永久孤儿对象（两种模式都中） | 否。当前 pipeline 不生成 `index.md`（`_generate_index` 无调用，审计 R20），属**潜在**问题；一旦恢复生成即触发 |
| S3 | 上传原件早于任务创建：`app.py:744-751` 先 `upload_original_file`，`:757-770` 才 `job_store.create` | `create` 失败时返回 500，但本地文件与已上传对象都未清理 → 孤儿 + 占空间 | 否 |
| S4 | 对象上传失败被吞：`app.py:530-538`（non-fatal）→ 入库 key 为 `None`（`:582-592`）→ 下载只剩热文件回退（`:1155-1184`） | `/tmp` 被清后“已完成但 404”，用户无从诊断 | 部分：阶段 3 的取消补偿（`:539-544`、`:552-561`）只覆盖删除竞态，不覆盖上传失败 |
| S5 | 取消/停止回滚只删产物 key：`app.py:552-561`；`original_s3_key`（`:591`、`:767`）不在其中 | `stopped`/`failed` 任务的原始上传对象长期残留；只有用户手删（`app.py:995-996`）才清 | 部分：`test_delete_during_slow_persistence_leaves_no_ghost` 覆盖删除路径，不覆盖停止/失败路径 |
| S6 | 磁盘恢复不写归属：`restore_jobs_from_disk`（`app.py:246-299`），`create` 的字段（`:276-285`）没有 `user_id`；且启动顺序是磁盘先、DB 后（`:354-355`），DB 恢复遇到已存在 id 直接跳过（`:324`） | `/api/jobs` 按内存 `user_id` 过滤（`:1244`），磁盘恢复的任务永远不列出；当 DB 行**缺失**时（S4 的写库失败场景）`_resolve_job_owner`（`:1051-1063`）两处都取不到 owner，`/download`、`/api/metadata`、`/api/skill` 对本人 403。DB 行存在时 `_resolve_job_owner` 会回退查 DB，暂不 403——这也说明“下载能成功”不等于“归属已持久化” | 否。结果类鉴权用例（`test_result_routes_auth.py`）用的都是自带 `user_id` 的内存任务 |
| S7 | `/api/status` 的孤儿恢复同样不写 `user_id`：`app.py:811-820`；`filename` 取 `metadata['source']` 的完整临时路径（`:813`，与 `:278` 同病） | 同 S6；`filename` 带 `/tmp/.../{job_id}_` 前缀，展示与下载文件名脏 | 否 |
| S8 | `metadata.json` 不含归属字段：`src/pdf_to_skills.py:1758-1764` 只有 `source/language/generated_at/total_skills/skills` | 热目录恢复、对象存储 metadata 回读都无法确认归属，只能猜或查 DB | 否 |
| S9 | DB 记录缺失时无法反查对象：`app.py:1137-1153` 只按 DB 的 `zip_storage_key` 出签名 URL，没有 DB 行就直接落到热文件（`:1155-1184`） | 在 owner 仍可解析（内存有 `user_id`、DB 行已丢）的窗口里，热目录一清就 404，明明对象还在；owner 也不可解析时更早退化为 403（S6） | 否（审计 R9 仍开放） |
| S10 | 下载无存在性校验：`app.py:1144` 调 `generate_download_url`，而 `s3_storage.py:230-234` 对任意 key 都能签名成功；全仓没有 `head/list/exists` 能力 | 死链从站内转移到对象存储/本地路由，服务端没有“命中哪一层”的日志 | 否 |
| S11 | `/api/metadata`、`/api/skill` 只读热目录（`app.py:1265-1273`、`:1283-1308`） | 重启/清理后即使对象存在也 404；对比 `/api/user/skills` 已有“DB 空 → 读对象存储 → 回写”（`:1934-1948`）的读修复范式，未推广 | 否 |
| S12 | `/api/featured-skills` 的对象回退是死代码：`app.py:2017-2024` 的 `select` 没有 `metadata_storage_key`，`:2028-2031` 的 `row.get` 恒为 `None` | `skills_data` 为空的老记录在首页静默消失 | 否。`test_featured_skills_returns_rows_in_local_mode` 只覆盖有 `skills_data` 的行 |
| S13 | 删除只按 key 列表、不删前缀：`s3_storage.py:240-274` 逐 key `unlink`/`delete_file`；本地模式不删空目录（`:251-263`），未知对象（S2）也删不到 | 本地 `data/storage` 目录膨胀；S3 计费残留；清理失败只有一条 `safe_log`，无失败清单 | 部分：删除竞态有测试，前缀/未知对象无测试 |
| S14 | DB 清理失败即放弃对象清理：`app.py:1974-1988`，DB 异常只记日志；若任务已不在内存（重启后）且 DB 查询失败，没有 key 可删 | 对象永久孤儿，且无人知晓 | 部分：`test_delete_removes_store_when_s3_cleanup_raises` 只保证 store 记录被移除 |
| S15 | key 由未校验的 `user_id` 拼接：`s3_storage.py:92`、`:116`、`:172`、`:193`；`user_id` 可来自 dev token 后缀（`app.py:1341-1345`，只校验“归一化后是 11 位手机号”，不校验原串字符集） | `user_id` 含 `/` 时 key 段数错位：本人下载被 403（`_path_owner` 解析到错误段），前缀清理与推导 key 全部失效 → 孤儿 | 否。`local_download` 有路径校验（`app.py:1205-1210`），但仅下载读路径，且不覆盖 key 生成 |
| S16 | 启动恢复全表扫描：`app.py:316` `select('*').eq('status','completed')` 无 limit | 启动阻塞在 DB，任务多时内存膨胀（审计 R14） | 否。与一致性间接相关（恢复顺序/归属），本阶段只记录，不处理 |

### 1.3 审计文档漂移说明

`docs/architecture-audit.md` 的行号基于更早的 HEAD，引用时不要直接复用：

| 审计写法 | 当前实际 |
|----------|----------|
| `/download` 在 `app.py:862` | `app.py:1130-1191` |
| `/api/local-download` 在 `app.py:921` | `app.py:1193-1220` |
| `local_db.py:100-108` 链式写语义 | `local_db.py:119-162`（已修复，见 `test_local_db.py`） |
| 本地模式“请求内 `add_url_rule`” | 已改为静态路由（`s3_storage.py:213-228` 注释 + `app.py:1193`） |
| 结果类路由无鉴权（R8） | 已加 `_authorize_job_result` / `_authorize_local_path`（`app.py:1065-1128`） |
| 任务字典无锁（R4） | 已由 `JobStore` 替换（`app.py:84,189-190`、`src/job_store.py`） |

### 1.4 已有测试对存储的覆盖边界

- `tests/test_local_db.py`：适配器 `insert/update/delete/order/limit` 语义（10 个用例），**不涉及文件存储**。
- `tests/test_local_storage_parity.py`：本地模式下配额扣减与 `user_skills` 落库（2 个用例），**不断言对象存储 key**。
- `tests/test_result_routes_auth.py`：四条结果路由的归属鉴权与路径穿越（15 个用例），**不断言回退顺序**。
- `tests/test_job_lifecycle_concurrency.py`：删除竞态、慢上传清理、清理抛错后 store 仍移除（`:234-309`、`:540-565`），**不覆盖重启恢复与 DERIVED key**。
- `tests/stubs/coze_coding_dev_sdk/s3.py:4-8`：S3 替身直接 `raise`，**S3 分支无法离线跑通**。切片中的 S3 相关断言必须通过注入假 backend 完成，不能依赖真实 SDK。

---

## 2. 目标形态：`StoragePort`

### 2.1 接口

`src/storage/port.py`（**已实现**，随阶段 4 切片 3 落地；下面接口与代码一致，包括 `DeleteReport.absent` 计数）：

```python
class StoragePort(Protocol):
    backend: str  # "s3" | "local"

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str: ...
    def get(self, key: str) -> bytes | None: ...
    def exists(self, key: str) -> bool | None: ...   # None = 后端不支持探测，调用方按“存在”处理
    def url(self, key: str, expire: int = 3600) -> str | None: ...
    def delete(self, keys: Sequence[str]) -> DeleteReport: ...
    def delete_prefix(self, prefix: str) -> DeleteReport: ...

@dataclass
class DeleteReport:
    backend: str
    deleted: int
    failed: list[tuple[str, str]]  # (key 或 prefix, 错误摘要)
```

配套：

- `read_json(port, key) -> dict | None`：`get()` + `json.loads`，失败返回 `None` 并记日志；替代现有 `read_metadata_from_s3`。
- `get_storage() -> StoragePort`：唯一工厂，按 `USE_LOCAL_STORAGE` 选择 `LocalStorage` / `S3Storage`；**不在业务代码里判断环境变量**。
- `InvalidStorageKey(ValueError)`：key/prefix 不合规时抛出，调用方 fail closed。

### 2.2 key 规则与不变量

沿用现有布局，不改历史对象：

```
skills/{user_id}/{job_id}/output.zip
skills/{user_id}/{job_id}/metadata.json
skills/{user_id}/{job_id}/index.md        # 当前不生成，布局保留
uploads/{user_id}/{job_id}/{filename}
```

不变量：

1. key 必须完整匹配 `^(skills|uploads)/<segment>/<segment>/<file>$`，`segment` 允许 `[A-Za-z0-9._+@-]{1,128}`，`file` 禁止 `/`、`\`、NUL；`..`、`.`、空段、绝对路径一律 `InvalidStorageKey`。
2. `user_id`/`job_id` 在拼 key 前必须过同一套校验（修 S15）：`job_id` 为 UUID4；`user_id` 来自 DB/token，含 `/` 或 `..` 时拒绝写入并记 `[Storage] invalid_key_segment`。这条同时是 `delete_prefix` 的安全边界。
3. `delete_prefix` 只接受 `skills/{user}/{job}` 或 `uploads/{user}/{job}` 这种**三段**前缀，内部追加 `/`；`""`、`"skills"`、`"skills/{user}"`、含 `..` 的输入直接拒绝，**永不触碰根目录**。
4. `url()` 不代表对象存在；调用方需先 `exists()`。`exists()` 返回 `None` 时按“存在”继续（保持现有行为，避免 S3 探测能力缺失导致误降级）。
5. Port 内部所有日志带 `backend`、`op`、`key/prefix`、`job_id` 字段（job_id 从 key 解析），业务层不再拼存储日志。

### 2.3 两个实现的职责边界

| 关注点 | `S3Storage` | `LocalStorage` |
|--------|-------------|----------------|
| 客户端 | `S3SyncStorage` 单例（沿用 `s3_storage.py:53-65`），懒初始化 | 无客户端；根目录 `Path(LOCAL_DATA_DIR or "data")/"storage"`，构造时 `resolve()` 一次 |
| `put` | `upload_file(file_content=…, file_name=key, content_type=…)` | 写文件，父目录 `mkdir(parents=True)`；先写 `*.tmp` 再 `replace`，避免半文件 |
| `get` | `read_file(key)` | `read_bytes()`；不存在返回 `None` |
| `exists` | 优先用 SDK 的 head/list（**需先对真实 bucket 验证能力**）；无能力时返回 `None` | `is_file()`，精确 |
| `url` | `generate_presigned_url(expire)` | `url_for('local_download', filename=key)`；无请求上下文返回 `None`（现有 `s3_storage.py:213-228` 行为保留） |
| `delete` | 逐个 `delete_file`，聚合失败 | 逐个 `unlink(missing_ok=True)` |
| `delete_prefix` | 已知 key 集合（DB + 快照 + 固定文件名）逐个删；SDK 支持 list 后再改为按前缀列举 | `shutil.rmtree(root/prefix)`，不存在视为成功 |
| 明确不做 | 不碰 `/tmp`；不写 DB；不判断归属 | 不碰 `/tmp`；不写 DB；不做鉴权 |

**兼容策略**：`app.py:64-70` 的 5 个函数名保留为薄包装（内部 `get_storage()`），这样一次性替换调用点也不需要同步改测试的 monkeypatch 目标（`test_job_lifecycle_concurrency.py:260`、`:559` 直接 patch `app_module.upload_job_outputs` / `delete_job_files`）。包装层标注“下一阶段删除”。

### 2.4 本阶段不引入的

- 不做 S3 key 布局迁移（历史对象保持可读）。
- **不新增 `user_skills.storage_state` 列（方案已放弃，列定义与 `ADD COLUMN` 已从 `migrations/001_init.sql` 删除）**。本迁移没有执行 `DROP COLUMN`，此前已建出该列的存量库仍保留该列，只是不再有读写代码。下载走运行时推断（数据库 key → S3 → 本地 → 404），命中层级只记日志，不落状态位；`storage_state` 方案已放弃。`/download` 按 §3.1 的固定顺序逐层探测（DB `zip_storage_key` → 推导 key → 热文件），命中哪一层只写日志、不入库；`storage_state=local_only` 这类持久化标记新建库没有该列、存量库仅残留空列，且没有任何读写代码，不要在接口文档或运维口径里当成已有契约。失败可观测性暂由日志 + 失败清单承担（§5.3）。
- 不做双写（S3 + 本地同时写）：当前 `USE_LOCAL_STORAGE` 是二选一，双写会放大一致性问题。

---

## 3. 下载链固定顺序

### 3.1 顺序

`GET /download/<job_id>` 固定为：

```
鉴权（_authorize_job_result，先于任何存储访问）
  → 状态门
  → ① DB 记录 zip_storage_key
  → ② 推导 key skills/{owner}/{job}/output.zip
  → ③ 热文件 OUTPUT_FOLDER/{job}/skills_output.zip
  → 404
```

| 步 | 判定 | 成功返回 | 失败行为 | 日志（固定前缀，便于 grep） |
|----|------|----------|----------|------------------------------|
| 0 | 任务在 store 且状态 ∈ {queued, processing, failed, stopped} | — | `400 {"error":"Processing not completed"}`，**不触碰存储** | `[Download] not_completed job=<id> status=<s>` |
| 1 | `user_skills` 按 `job_id` 查 `zip_storage_key, pdf_name, user_id` | key 非空且 `exists(key) is not False` 且 `url()` 非空 → `200 {"download_url":…,"filename":…}` | DB 抛错/无行/key 为空 → 继续②；`exists=False` → 记 `db_key_orphan` 后继续②；`url=None` → 记 `url_failed` 后继续② | `[Download] hit=db job=<id> key=<k>`；失败分支 `db_error`/`db_miss`/`db_key_orphan`/`url_failed` |
| 2 | `owner = DB.user_id or _resolve_job_owner(job_id)`；key 与①不同时才试 | 同上 → `200` JSON（响应体不变） | owner 为空或 key 与①相同或不存在 → 继续③ | `[Download] hit=derived job=<id> key=<k>`；`derived_skip reason=no_owner\|same_key\|missing` |
| 3 | `job['output_file']` 存在（任务不在内存时回退 `OUTPUT_FOLDER/{job}/skills_output.zip`，沿用 `app.py:1168`） | `send_file`（ZIP，沿用现有 `filename` 规则） | 不存在 → ④ | `[Download] hit=local_hot job=<id> path=<p>` |
| 4 | 全部未命中 | — | `404 {"error":"Output file not found"}`（响应体不变） | `[Download] hit=none job=<id> owner=<id\|-> tried=db,derived,local_hot` |

补充约束：

- **每步异常都必须被捕获并继续**，不允许 500。异常摘要只进日志，不进响应（沿用 `PUBLIC_ERROR_MESSAGE` 的脱敏原则）。
- **响应契约不变**：命中①/②仍是 `{"download_url","filename"}` JSON；命中③仍是 `send_file`。前端 `templates/index.html:4658-4677` 已经同时处理两种形态，不需要改前端。
- 本地模式的 `download_url` 仍是 `/api/local-download/<key>`，请求必须带 `Authorization`（`API.md:557` 已有说明），本阶段不改。
- `url()` 之前必须 `exists()`；`exists() is None`（S3 探测能力未验证）视为存在，记 `exists_unknown`。这是为了不把“探测未知”误判成“对象丢失”。
- ①② 的命中层级只写日志，不加响应字段，避免 `API.md` 与前端同步改动。

### 3.2 与现状的差异

- 现状：DB 无行 → 直接跳热文件（`app.py:1155`），**永远不尝试对象存储**。新增②解决 S9。
- 现状：DB key 存在但对象已被删 → 签名 URL 照发（S10），用户拿到死链。新增 `exists` 判定（本地模式精确，S3 尽力）。
- 现状：没有任何命中层级日志。新增固定 `hit=` 字段，让“404 到底缺哪一层”可诊断（S4 的可观测性前提）。
- 现状：`job['status'] != 'completed'` 的 400 发生在 S3 查询之后（`app.py:1137` 先查 DB）。改为状态门前置，避免处理中的任务暴露半成品签名 URL。

---

## 4. 归属信息持久化

### 4.1 目标

归属的判定优先级固定为：**DB `user_skills.user_id` > `metadata.json.user_id` > 无归属（legacy）**。不引入第三种来源，不从文件名反推。

**例外已取消（S2-B 之后）**：`/api/status` 已加归属校验，鉴权先于恢复执行，因此不再需要「metadata 优先以免 DB 往返拖住匿名请求」这笔交易——该路由没有匿名请求了。三条恢复路径统一为 **DB 行优先**；`/api/status` 的鉴权解析顺序见 §4.3，DB 不可用时直接 503（fail-closed），不会退化成按 metadata 授权。

### 4.2 写入

1. **metadata.json**：在 `create_zip`（`app.py:519-520`）之后、`upload_job_outputs`（`app.py:533`）之前，由 app 层补写两个可选字段：

   ```json
   { "job_id": "<uuid>", "user_id": "<owner>", ... 既有字段不变 }
   ```

   - 不改 `src/pdf_to_skills.py` 的构造签名：归属是应用层关注点，pipeline 保持无用户概念。
   - **刻意晚于打包**：ZIP 内的 `metadata.json` 保持原样，不含归属字段。`user_id` 在本地登录流程里形如 `user_{phone}_{hex}`（`app.py:1741`，内含手机号），ZIP 可能被用户转发，不应外带；`/tmp` 与对象存储里的 metadata 才写归属，供恢复使用。
   - `/api/metadata`（仅本人/管理员）会返回带 `user_id` 的版本，属可接受范围；如需更严，可后续在该路由出参前剔除。
2. **DB 记录**：`app.py:582-592` 已经写 `user_id`，不变。
3. **失败不阻断**：补写 metadata 失败只记 `[Ownership] metadata_patch_failed job=...`，任务继续（DB 仍是权威）。

### 4.3 读取（三条恢复路径均 DB 优先 + 鉴权用三级回退）

抽出 `_resolve_restore_owner(job_id, metadata, db_row)`，顺序与 §4.1 一致：

1. 查 `user_skills`（`select('user_id').eq('job_id')`），命中且非空 → 用它（DB 权威）；
2. DB 无行/查询失败 → 用 `metadata.get('user_id')`（需通过 key 段校验）；
3. 都没有 → 返回 `None`，由调用方在内存 job 上写 `owner_state='unknown'`。

应用到：

- `restore_jobs_from_disk`（`app.py:246-299`）：`create` 字段补 `user_id`；`filename` 改由 `_restore_filename(job_id, metadata, db_row)` 计算：DB `pdf_name` > `Path(metadata['source']).name` 去掉 `{job_id}_` 前缀 > `unknown.pdf`（顺带修 S7 的脏文件名，`source` 字段本身不改）。**DB 优先**；启动时复用 DB 恢复阶段产出的瘦映射 `{job_id: {'user_id','pdf_name'}}`，不再逐目录查库（DB 故障时启动耗时不被放大成 N 倍）。
- `restore_jobs_from_database`（`app.py:301-351`）：已经写 `user_id`，改为复用同一 helper。**DB 优先**。
- `/api/status` 孤儿恢复（`app.py` 的 `get_status`）：补 `user_id`。**DB 行优先**（§4.1），与另两条路径同口径。
- `/api/status` 鉴权（`_resolve_status_owner`，S2-B 新增）：顺序为**内存 job → DB 行 → 磁盘 metadata**。内存命中即返回（高频轮询不付 DB 往返）；无内存记录时先查 DB，DB 无行才用 metadata 兜底；**DB 查询失败直接 503**（`Storage unavailable`），既不放行也不归成 404——「DB 故障」与「无归属」必须可区分。非管理员拿不到归属或归属不符时统一 404 `Job not found`，与「任务不存在」逐字节一致。

**启动顺序改为 DB 先、磁盘后**（`app.py:354-355` 两行互换）：DB 记录信息更全（含归属与对象 key），磁盘只补 DB 没有的 job。必须保留“已存在则跳过”的语义（`:324`），避免重复创建。

### 4.4 老数据（无归属）策略

- **不回填、不猜测**：不从 `source` 路径、`pdf_name`、`job_id` 推导 owner。
- 行为：非管理员访问 `/download`、`/api/metadata`、`/api/skill` → 403（现状，`_authorize_job_result` 对 owner `None` 已如此）；管理员可读（便于运维导出）；`/api/jobs` 不列出（`app.py:1244` 已隐含）。
- `/api/status` 已鉴权（§4.3）：归属按「内存 → DB 行 → metadata」回退，**DB 行优先于 metadata**，DB 与 metadata 不一致时不会按 metadata 授权；DB 不可用时鉴权直接回 503，不降级为按 metadata 授权（`tests/test_status_auth.py` 的 metadata-优先变异用例钉住这一点）。
- 标记：恢复时日志 `[Restore] owner=unknown job=<id> source=disk|db|status`，并在内存 job 上写 `owner_state='unknown'`（仅内存，不入库）。
- 可选的补救（不在三个切片内）：一次性脚本按 `user_skills` 全表回填 metadata 的 `user_id`（DB 有记录的老任务占多数），无 DB 记录的保持 unknown。
- 兼容性：所有读取方用 `.get()`，缺少字段不报错；`metadata.json` 是附加字段，老版本代码可忽略。

### 4.5 残留风险

删除任务后若 `/tmp` 目录删除失败、且进程重启（墓碑丢失），磁盘恢复会用 metadata 里的 `user_id` 复活该任务。概率低（`delete_job` 已 `shutil.rmtree` 并记录失败），由 §5 的前缀清理 + GC 兜底；本阶段不引入持久化墓碑。

---

## 5. 孤儿对象清理策略

### 5.1 何时扫（触发点）

| 触发点 | 位置 | 范围 |
|--------|------|------|
| 用户删除任务 | `delete_job`（`app.py:929-1035`） | 该 job 的全部前缀 + 快照 key + DB key |
| 取消/停止回滚 | `rollback_persistence`（`app.py:552-561`）与上传后取消（`:539-544`） | 本次已写入的产物 + 原始上传（补 S5） |
| 上传建任务失败 | `app.py:757-770` 返回 500 前 | 刚上传的原始对象 + 本地 `UPLOAD_FOLDER` 文件（补 S3） |
| 离线 GC（人工/定时） | `scripts/storage_gc.py`（切片 3 新增） | 本地对象存储全量；S3 待 SDK list 能力验证后再开 |

**不做**：启动时自动全量清理。DB 不可用时自动扫会误删有效对象，风险不可接受。

### 5.2 删什么

删除集合取并集并去重：

1. DB 行里的 `zip_storage_key`、`metadata_storage_key`、`original_file_storage_key`；
2. 内存快照的 `original_s3_key`（`app.py:995-996`，保留）；
3. 前缀 `skills/{owner}/{job}`（覆盖 S2 的 `index.md`、未来新增产物）；
4. 前缀 `uploads/{owner}/{job}`（覆盖原件）。

规则：

- 前缀删除**仅在 owner 与 job 都通过 key 段校验时执行**；否则退化为只按键删除，并记 `prefix_unresolved`（不猜 owner）。
- DB 查询失败不再阻断前缀删除（修 S14）：owner 可从 `_resolve_job_owner` 或快照 `user_id` 得到。
- 本地后端的前缀删除用 `rmtree`，同时清掉空目录（修 S13 的目录膨胀）。
- 删除顺序：**先对象 → 写失败清单 → 再删 DB 行 → 最后 `job_store.delete`**。现状是先删 DB 行（`app.py:1008`）再删对象（`:1013`），对象删除失败时 key 已随行消失，孤儿无从追溯；新顺序在对象阶段失败时仍保留 DB 行与失败清单，便于排查（重试由 `scripts/storage_gc.py --retry-failures` 消费清单，见 §5.3）。`job_store.delete` 仍然最后执行，保留现有防复活语义（`:1021-1023`）。

### 5.3 失败如何记录

不新增数据库列/表，避免迁移：

1. 日志：`[Storage][delete] backend=local op=prefix prefix=<p> job=<id> failed=<err>`；汇总 `[Storage][delete] job=<id> deleted=<n> failed=<m>`。
2. 失败清单：`LOCAL_DATA_DIR/storage_gc_failures.jsonl` 追加一行 `{"ts","backend","op","target","job_id","error"}`（本地模式）。写失败退化为纯日志，不影响接口返回。
3. 失败不谎报“清理完成”：对象删不净、且 **DB 可达并有该任务的 `user_skills` 行**时，**保留行并置 `stopped`**（`skills_count`/`skills_data` 清零，存储 key 故意保留，供按 key 重试），对外表现因此是：
   - `/download/<job_id>` 返回 **410**——状态门先于任何存储访问（口径见 API.md §4.1），`stopped` 不会再签发下载地址；
   - `/api/user/skills` **仍能列出**该行（`status=stopped`），用户不会以为任务凭空消失；
   - 删除接口在「对象没删净、行已落终态」时返回 200，但 `message` 改为「Job deleted, but some storage objects could not be removed」并带 `objects_remaining`（失败 key 数 + 失败前缀数，前缀只计 1），不再复用「Job deleted successfully」；**行改终态本身失败时返回 500**（内存记录已清、行却仍可下载，不能算成功）。
   - 失败清单由 `scripts/storage_gc.py --retry-failures` 消费：成功即移除、失败保留并累加 `retry_count`、坏行跳过（清单 `target` 已打码，重试按 `job_id` + 布局还原真实 owner）；未运行脚本时清单仍可人工排查。`test_delete_removes_store_when_s3_cleanup_raises` 的「store 记录必移除」约定保持。

> 口径来源：#36（`8579f77`）已把「保留行 + 置 stopped」合入主干，本节描述的就是主干现状。

**已知残余（待后续 PR）**：

- **行改终态失败**：更新 `status=stopped` 本身失败时接口返回 500，但 `user_skills` 行仍停在 `completed`、存储 key 也在，`/download` 仍可能返回 200 并签发地址；
- **DB 查询失败**：DB 不可达或 `select` 抛错时（`app.py:1974-1988`）不做任何行更新，行停在 `completed`；对象也没删净时接口返回 **200 部分成功**（`message` + `objects_remaining`），`/download` 状态门照旧放行并可能签发 `download_url`。

两条并列，同属删除墓碑缺口：进程内删除墓碑（`job_store.mark_deleted`）只挡 `/api/status` 的孤儿恢复，挡不住下载门。彻底封闭需要墓碑持久化或「删除中」中间态，属后续 PR，本阶段不做。

**失败对象的重试已实现（#43）**：对象删除失败、且 DB 可达并有该行时，故意把 `user_skills` 行保留为 `stopped` 终态（行在、对象也在，`/api/user/skills` 一直可见，用户再删一次也能重试），而离线 GC 的孤儿候选是「`job_id` 既不在 `user_skills` 也不在 `job_store`」，这类 job 永远进不了孤儿候选——因此重试走独立入口 `scripts/storage_gc.py --retry-failures`（消费失败清单，见 §5.4），不依赖孤儿扫描。

### 5.4 离线 GC（切片 3）

`scripts/storage_gc.py`：

- 默认 `--dry-run`，只打印候选；`--apply` 才删。
- 候选：本地对象存储中匹配布局的 `skills/*/*`、`uploads/*/*`，其 `job_id` 同时不在 `user_skills` 与 `job_store` 中，且目录 mtime 超过 `--min-age-hours`（默认 24）。
- **fail closed**：DB 查询抛错时直接退出并打印 `[GC] db_unavailable abort`，不做任何删除。
- 不匹配布局的路径一律跳过并记 `unexpected_layout`。
- S3 后端：先验证 `S3SyncStorage` 是否有 list/head；没有则本切片只做“按已知 key 清理”，全量 GC 留待后续。

#### 失败清单重试（`--retry-failures`，#43）

- 用法：`USE_LOCAL_STORAGE=true LOCAL_DATA_DIR=<dir> python3 scripts/storage_gc.py --retry-failures [--apply]`。默认只打印 `retry_candidate`，`--apply` 才真删；不查 DB，也不受 `--min-age-hours` 影响（清单里的对象是应用删除时确实删失败的，不存在「误判孤儿」），但依赖本地目录布局，故与孤儿扫描一样只支持本地后端。
- 还原分三态：**成功**（找到真实 owner 目录）、**确定不存在**（`absent`）、**无法判断**（`stat`/列举失败，如权限不足）。只有「确定不存在」才算清理成功并移除条目；「无法判断」记 `[GC] resolve_unavailable`、计失败、保留条目——不可读目录不得被当成已清理，否则对象变成无痕孤儿。条目不是原子单位：部分目标「无法判断」时，同一条目里可解析的目标本轮仍会被删除；条目保留是因为存在 `unknown`，不是整条被跳过。
- **兜底边界**：`target` 不是 3/4 段布局路径时（批量按键删除失败记的是 `keys=N`，没有 key 名），退回「`skills`/`uploads` 两布局 × 所有同 `job_id` 的 owner 目录」逐个删前缀，**这条路径不做打码比对**，只依赖 `job_id` 是 uuid 与布局固定，属设计上的放宽，不要当成「按归属校验」。
- 成功即移除条目；失败保留并 `retry_count += 1`、写 `last_retry_at`；`retry_count` 被写坏成非数字时按 0 处理并记 `[GC] retry_count_invalid`，不中断整轮；坏行（JSON 解析失败、缺 `job_id`）跳过并原样保留。
- **并发约束**：清单是「读-改-写」（临时文件 + `os.replace`，清单清空后删文件），不要与应用的删除高峰并发运行，否则期间新追加的失败行可能被覆盖。
- **重试成功后 `user_skills` 行仍是 `stopped`**：重试只清对象、不动 DB 行；该行继续以 `stopped` 出现在 `/api/user/skills`，`/download` 仍返回 410。彻底清行需要另一条 DB 清理动作，本脚本不做。
- **布局缺失默认拦停**：`--apply` 真删前做布局体检——从清单条目取引用的布局键（3/4 段 `target` 取首段；`keys=N` 兜底同时算 `skills` 与 `uploads`），用 `_path_kind()` 判定；任一引用布局为 `absent` 时整轮不删对象、不动清单，打印 `[GC] layout_missing` 与 `[GC] layout_missing_abort`，退出码 `4`（`EXIT_LAYOUT_MISSING`），避免把「布局目录配错/数据目录换了路径」当成「已清干净」。`unknown`（stat 失败，如自指软链、权限错误）不算缺失，仍走 `resolve_unavailable` 告警、不拦停。需要旧语义（告警后继续删、按「确定不存在」摘除条目）时显式加 `--allow-missing-layout`。dry-run 不跑还原分支，不做布局体检、行为不变。默认拦停路径的布局告警由 `_missing_layouts()` 按 layout 去重（每个缺失布局各打一条 `[GC] layout_missing`，再打 `layout_missing_abort`）；`--allow-missing-layout` 逃生口不做体检，只有 3/4 段布局的 `target` 会由 `_resolve_targets()` 逐条还原时各打一条 `[GC] layout_missing layout=... job=...`（逐条打印、不去重）；`keys=N` 兜底条目走另一分支，不打印布局告警。

---

## 6. 三个可独立合并的 PR 切片

共同验收门槛：每个切片合入前 `pytest -q` 全绿（82 + 本切片新增），CI `CI Smoke` 通过；只改本切片列出的文件；提交信息用 `fix:`/`test:` 前缀。

### 切片 1：归属持久化与三条恢复路径（P0）

**改动文件**

- `app.py`
  - 新增 `_write_ownership_metadata(output_dir, job_id, user_id)`，在 `:520` 后、`:533` 前调用（打包之后、上传之前）；
  - 新增 `_resolve_restore_owner(job_id, metadata)`；
  - `restore_jobs_from_disk`（`:246-299`）补 `user_id`，`filename` 改由 `_restore_filename()` 计算；
  - `restore_jobs_from_database`（`:301-351`）复用 helper；
  - `/api/status` 孤儿恢复（`get_status`；原 `:811-820` 行号已随重构失效，改用函数名定位）补 `user_id`；
  - 启动顺序（`:354-355`）改为 DB 先、磁盘后。
- 新增 `tests/test_storage_ownership.py`（4 个用例）。

**验收用例（具体断言）**

1. `test_upload_writes_ownership_into_metadata`
   - 上传 `small_pdf` 至 `completed`；
   - 读 `app_module.OUTPUT_FOLDER/{job_id}/metadata.json`：`payload["job_id"] == job_id`、`payload["user_id"] == user["id"]`；
   - 读 `LOCAL_DATA_DIR/storage/skills/{user}/{job}/metadata.json`：两字段一致（证明补写早于上传）；
   - ZIP 内 `metadata.json` **不含** `user_id`/`job_id`（证明补写晚于打包，避免手机号形态的 id 外带）。
2. `test_restore_from_disk_keeps_owner`
   - 用**全新 job_id**，只造输出目录 + 含 `user_id/job_id` 的 metadata + `skills_output.zip`（不经过 `job_store`，避免删除墓碑让 `create` 返回 False）；
   - 调 `app_module.restore_jobs_from_disk()`；
   - `job_store.get(job_id)["user_id"] == user["id"]`；
   - 本人 `GET /download/{job}` → 200（ZIP 从热文件返回）；他人 → 403。
3. `test_restore_legacy_metadata_is_unowned`
   - metadata 无 `user_id`、DB 无记录、全新 job_id；
   - 恢复后 `job.get("user_id") is None` 且 `job.get("owner_state") == "unknown"`；
   - 本人 `GET /download/{job}` → 403；
   - `GET /api/jobs` 的列表不含该 `job_id`。
4. `test_restore_disk_fills_owner_from_db`
   - DB 写入含 `user_id` 的行；输出目录 metadata **不含** `user_id`；
   - 按新启动顺序依次执行 `restore_jobs_from_database()` → `restore_jobs_from_disk()`（当前顺序相反，用例在改前应失败）；
   - 恢复后的 job `user_id` 等于 DB 的 `user_id`，且 `GET /api/jobs` 包含该 `job_id`。
5. `test_status_orphan_restore_keeps_owner_and_respects_tombstone`
   - 只造输出目录（metadata 含安全 `user_id`）、不建内存任务 → `GET /api/status/{job}` → 200 且 `status == "completed"`；
   - 恢复后 `job_store.get(job_id)["user_id"]` 来自 metadata，且该 `job_id` 出现在本人 `/api/jobs`；
   - 先 `job_store.delete(job_id)` 立墓碑，再请求同一 id → **404**，`job_store.contains(job_id) is False`。
   - **预期口径**：本用例钉的是「DB 无行时按 metadata 兜底解析归属」——孤儿任务本人 200、墓碑 404。status 的归属顺序已是「内存 → DB 行 → metadata」且 **DB 行优先**（§4.1 的例外已随 S2-B 取消，§4.3），统一 DB 优先就是当前目标；「DB 行优先于 metadata」由 `tests/test_status_auth.py::test_status_db_owner_overrides_metadata` 单独钉住，两层一起构成回归网。
6. `test_restore_uses_db_row_mapping_without_lookup`
   - 传 `{job_id: {'user_id','pdf_name'}}` 映射、把 `_fetch_skill_row` 改成调用即抛错；
   - 任务仍恢复、`user_id` 来自映射、`filename` 来自映射的 `pdf_name`，且不抛异常（证明磁盘恢复不依赖逐目录查库）。
7. `test_fetch_skill_row_breaker_limits_db_calls`
   - 两个输出目录、`get_supabase_client` 恒抛错；
   - 两任务都恢复为 legacy（`user_id is None`、`owner_state == "unknown"`），且 `get_supabase_client` 只被调用 **1** 次（证明熔断生效）。

所有用例在 `finally` 中删除自建的输出目录并 `job_store.delete(job_id)`（墓碑只影响后续同 id 用例，不影响断言）。

**回滚**：单提交 revert。metadata 新增字段是附加的，老代码忽略；无 DB/对象迁移。

**风险**

- metadata 里的 `user_id` 可能含手机号（`app.py:1741` 的 `user_{phone}_{hex}`）。已通过“晚于打包”把它挡在 ZIP 之外；`/tmp` 与对象存储中的 metadata 仍含，`/api/metadata` 仅本人/管理员可读。评审需确认这个残留可接受。
- 启动顺序互换会让 DB 恢复更早失败（DB 不可用）；现有实现两侧都有 try/except，最坏情况退化为“只从磁盘恢复”，与现状等价。
- 恢复仍是全表扫描（S16），本切片不放大也不解决。

---

### 切片 2：下载链固定顺序 + 命中层级日志（P0/P1）

**改动文件**

- `app.py`：重写 `download_result`（`:1130-1191`），状态门前置，按 §3.1 走四步；新增 `_download_filename(pdf_name)` 与 `_try_storage_download(key)` 两个小 helper。
- `src/storage/s3_storage.py`：新增 `storage_object_exists(key)`（本地精确、S3 返回 `None` 表示未知），供本切片使用；切片 3 收进 Port。
- 新增 `tests/test_download_fallback.py`（5 个用例）。

**验收用例（具体断言）**

1. `test_download_hits_db_record`
   - 建 job（completed、owner）+ DB 行 `zip_storage_key=skills/{u}/{j}/output.zip` + 本地对象文件；
   - `GET /download/{j}` → 200，`resp.get_json()["download_url"]` 以 `/api/local-download/skills/{u}/{j}/output.zip` 结尾；
   - `caplog.at_level(logging.INFO, logger="app")` 后含 `[Download] hit=db`。
2. `test_download_falls_back_to_derived_key`
   - 删除 DB 行，保留对象文件与 job 的 `user_id`；
   - → 200 JSON，`download_url` 指向推导 key；日志含 `hit=derived`。
3. `test_download_falls_back_to_hot_file`
   - 无 DB 行、无对象文件，job（completed、owner）的 `output_file` 指向存在的 `skills_output.zip`；
   - → 200，`Content-Type` 含 `application/zip`，`resp.data.startswith(b"PK")`；日志含 `hit=local_hot`。
4. `test_download_miss_returns_404_and_logs`
   - 三者皆无 → 404，`resp.get_json()["error"] == "Output file not found"`；日志含 `hit=none` 与 `tried=db,derived,local_hot`。
5. `test_download_rejects_unfinished_job_before_storage`
   - job 状态 `processing`；monkeypatch `app_module.generate_download_url` 与 `app_module.storage_object_exists` 为 `raise AssertionError`；
   - → 400，证明状态门在存储访问之前。

**回滚**：单提交 revert，恢复旧 `download_result`。新增 helper 只被该路由使用。

**风险**

- 本地模式每步多一次 `is_file()`，可忽略；S3 模式本切片不发起额外网络探测（`exists` 返回 `None`），因此**不增加延迟，也不解决 S3 死链**——后者依赖切片 3 验证 SDK 能力。
- 推导 key 假设布局稳定；job_id 为 UUID4，复用概率可忽略。
- 状态门前置会把“S3 有对象但任务状态非 completed”的情况从 200 改为 400；属预期收紧，需在 PR 描述里注明。

---

### 切片 3：`StoragePort` 抽取 + 前缀删除 + 清理失败清单（P1）

**改动文件**

- 新增 `src/storage/port.py`：`StoragePort`、`DeleteReport`、`InvalidStorageKey`、`get_storage()`、key/prefix 校验、`read_json`。
- `src/storage/s3_storage.py`：内部拆为 `S3Backend` / `LocalBackend`（同文件即可），5 个公开函数保留为薄包装；`delete_job_files` 改为返回 `DeleteReport` 语义（保持返回 int 的兼容包装）。
- `app.py`：`delete_job`（`:992-1019`）改用 `get_storage().delete_prefix()` + key 并集；`_rollback_user_skill` 调用方补原始对象前缀清理（`:552-561`）；`upload_pdf` 建任务失败分支清理（`:757-770`）。
- 新增 `scripts/storage_gc.py`（dry-run 默认）。
- 新增 `tests/test_storage_port.py`、`tests/test_storage_gc.py`（合计 6 个用例）。

**验收用例（具体断言）**

1. `test_local_port_roundtrip`
   - `put("skills/u1/j1/output.zip", b"PK..")` → `exists is True` → `get() == b"PK.."` → `url()` 以 `/api/local-download/skills/u1/j1/output.zip` 结尾 → `delete_prefix("skills/u1/j1")` 后 `exists is False` 且目录不存在。
2. `test_port_rejects_invalid_keys_and_prefixes`
   - `put("/skills/u/j/f")`、`"skills/u/../v/f"`、`"skills\\u\\j\\f"`、`"skills/u"`、`""` 全部抛 `InvalidStorageKey`；
   - `delete_prefix("")`、`"skills"`、`"skills/u"`、`"skills/u/../v"` 同样抛错；断言根目录下文件数不变。
3. `test_delete_job_removes_unknown_prefix_object`
   - job（completed、owner）与 `skills/{u}/{j}/index.md`（DB 未引用）；
   - `DELETE /api/delete/{j}` → 200；`index.md` 与其父目录都不存在（当前实现会失败，用例即为回归保护）。
4. `test_delete_job_cleans_snapshot_when_db_fails`
   - monkeypatch DB `select` 抛错；job 快照含 `original_s3_key` 且对象存在；
   - → 200；原件对象被删；`job_store.contains(job_id) is False`。
5. `test_delete_failure_is_recorded`
   - monkeypatch backend `delete_prefix` 抛 `RuntimeError("boom")`；
   - → 200；`LOCAL_DATA_DIR/storage_gc_failures.jsonl` 含 `job_id` 与 `boom`；store 记录已移除。
6. `test_gc_dry_run_keeps_orphans`
   - 造一个超过 24h 的孤儿目录（`os.utime`）与一个活跃目录；
   - 运行 `storage_gc.main(["--dry-run"])` → 输出候选 1 个，两个目录都还在；`--apply` 后孤儿被删、活跃保留。

**回滚**：单提交 revert。5 个公开函数包装保持不变，旧调用点无需改；Port 成为死代码可安全移除。

**风险**

- 触及所有存储调用点，行为漂移风险最高：靠包装 + 新增契约测试 + 既有 82 用例兜底；S3 后端用注入的假 SDK 对象测试，不触网。
- 前缀删除是破坏性操作：靠 §2.2 的 key/prefix 校验与“仅三段前缀”硬限制；任何校验失败退化为按键删除。
- S3 无 list 能力时，`delete_prefix` 只能删“已知 key + 固定文件名”，无法清理未知对象；PR 描述必须写明该限制，不宣称“彻底清理”。
- 新增 `scripts/` 目录与 JSONL 文件属于新产物，需要 `.gitignore` 检查（`storage_gc_failures.jsonl` 不应入库；默认写在 `LOCAL_DATA_DIR` 下，不在仓库内）。

---

## 7. 切片依赖与第一优先

```
切片 1（归属）──→ 切片 2（下载链）
                        │
                        └──→ 切片 3（Port + 前缀清理）
```

切片 1 与切片 2 改的是 `app.py` 的不同函数（恢复 vs 下载），无逻辑冲突，但建议按序合并；切片 2 的“推导 key”依赖 owner 在内存之外可得；切片 3 依赖切片 2 引入的 `storage_object_exists` 作为 Port 的 `exists` 雏形。

**第一优先：切片 1（归属持久化与三条恢复路径）**。理由：

1. **用户可见的确定性缺陷**：重启后 `/api/jobs` 不再列出磁盘恢复的任务；一旦 DB 行也缺失（S4 的写库失败），本人下载/预览直接 403。这是“数据还在但用户认为丢了”的最差体验，优先级高于内部结构整理。
2. **改动面最小**：只新增 2 个 helper、改 3 处恢复 + 1 处 metadata 补写 + 2 行顺序互换，一轮可完成，回滚是纯 revert。
3. **它是切片 2 的前置**：没有可靠的 owner 持久化，推导 key 与“无归属”判定都无从谈起。
4. **测试缺口最大**：现有 82 个用例对“恢复路径”零覆盖，补上 4 个用例的边际收益最高。

---

## 8. 明确不做（本阶段边界）

- 配额原子化：本阶段不做，已由阶段 5 单独切片交付（上传预占 / 成功计次 / 失败归还，
  存储层条件更新，见 `tests/test_quota_atomic.py`）。
- `app.py` 拆分与路由分层：阶段 8。
- 前端 `download_url` 处理、鉴权头注入：阶段 7。
- S3 ↔ 本地迁移工具、key 布局升级、历史对象搬迁。
- `user_skills.storage_state` 列（方案已放弃，列已从迁移删除；当前口径是运行时推断，见 §2.4）。
- EPUB 解析、LLM 解析质量、`/api/featured-skills` 的 `select` 字段修复（S12 虽在存储域，但属“读修复”范畴，建议单独一个 `fix:` 小 PR，避免与结构改造混在一起）。
- 全量 S3 GC（需先确认 SDK list/head 能力）。
