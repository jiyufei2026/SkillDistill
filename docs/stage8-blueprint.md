# 阶段 8：`app.py` 拆分蓝图与切片顺序

> 基线：`feature/local-storage @ 2dfcba8`；`app.py` 共 3579 行，16 个业务路由。
> 本文只做测量与改造方案，不改 `app.py`、`templates/index.html` 或任何运行时逻辑。
> 术语约定：PR（合并请求）、CI（持续集成：提交后自动跑测试的流水线）、diffstat（改动统计）、factory（应用工厂）、DI（依赖注入）、端到端回归（从 HTTP 入口到存储的完整链路验证）。路径统一写作 `src/web/...`。

## 0. 测量口径

- 行号来自基线 `2dfcba8` 的真实文件，用 AST 取“装饰器起始行至函数结束行”，与 `grep -n '^@app.route'` 交叉核对。
- 路由总数与 `tests/test_route_table.py::EXPECTED_BUSINESS_ROUTE_COUNT` 一致：16 条业务路由 + Flask 内置 `static`。
- 辅助函数行号采用同一份 AST 输出；下表只列路由直接调用或直接读写的辅助函数，间接调用链在“全局状态”列用 `→` 标出。
- 测试名称来自 `tests/test_*.py` 源码中的实际函数名，不按印象补写。

### 0.1 模块级全局状态分组

| 记号 | 实际对象（行号） |
|---|---|
| 配置 | `DEV_MODE`(98)、`ADMIN_PHONES`(132–137)、`ALIYUN_*`(139–143)、`VERIFICATION_CODE_*`(145–147)、`UPLOAD_FOLDER`/`OUTPUT_FOLDER`(240–241)、`ALLOWED_EXTENSIONS`(242)、`MAX_FILE_SIZE`(243)、`JOB_CANCEL_TIMEOUT`(256–262)、`PUBLIC_ERROR_MESSAGE`(265)、`EMPTY_SKILLS_*`(267–302)、`_STORAGE_FAILURES_FILE`(809) |
| 鉴权状态 | `verification_codes`(150)、`active_tokens`(153)、`MAX_REVOKED_TOKENS`(157)、`revoked_tokens`/`_revoked_tokens_order`/`_revoked_tokens_lock`(158–162) |
| job store | `job_store = JobStore()`(254) |
| 配额台账 | `_QUOTA_LOCK`(316)、`_QUOTA_COMMIT_LOCKS`(319)、`_quota_reservations`(321)、`_quota_committed`(323)、`_QUOTA_*`(324–329)、`_QUOTA_LEDGER_FILE`(336–338) |
| 存储客户端 | 无模块级缓存客户端；`app.py` 内 `get_supabase_client` 共 1 处导入（62）+ 21 处调用，每次调用新建/取回客户端；另有 `get_storage()`、`storage.port`/`s3_storage` 薄封装（导入 65–81） |
| LLM 客户端 | 路由不直接读写；`_use_local_llm`/`_get_llm_client`(46–56) 在 `app.py` 内无调用方，实际客户端在 `src/pdf_to_skills.py:1863` 创建 |
| 日志 | `safe_log`(168–175) → `app.logger`；部分鉴权路由直接用 `app.logger` |
| 其他 | `_DB_DOWN_UNTIL`/`_DB_DOWN_COOLDOWN`(960)、`_STORAGE_PATH_PREFIXES`(2393)、`_KEY_SEGMENT_RE`(751) |

### 0.2 `app.py` 顶层导入期副作用（所有路由共同承受）

- G1 `load_dotenv(.env)`：24–31；`sys.path.insert(src)`：34。
- G2 `app = Flask(__name__)` 与 `ProxyFix`：164–165；16 个 `@app.route` 在导入时注册。
- G3 密钥：读 `SECRET_KEY`，否则读写 `data/.secret_key`（192–205，可能落盘）。
- G4 日志：设置 werkzeug/root 级别，创建 `LOGS_DIR=/tmp/pdf2skills_logs` 并挂 `RotatingFileHandler`（208–237）。
- G5 目录与常量：创建 `/tmp/pdf2skills_uploads`、`/tmp/pdf2skills_outputs` 并写 `app.config`（240–251）；初始化 `job_store`（254）。
- G6 启动恢复：`restore_jobs_from_database()` → `_restore_on_startup()`（1204–1209）搬入 0c；`restore_quota_reservations()`（1213）在片 4 之前仍留在 `app.py`，片 4 搬配额实现时再一并迁入 factory。

> 下表的“导入时副作用”列只写路由自身的额外副作用；G1–G6 是 `app.py` 顶层的公共副作用，0a/0b/0c 后由 factory 承接（G6 配额归还调用按上条延后到片 4）。

## 1. 接缝清单（16 个 `@app.route`）

辅助函数索引（均为 `app.py` 内定义）：`_normalize_phone` 101–106、`_is_valid_mobile` 109–111、`_parse_login_phone` 117–129、`safe_log` 168–175、`_revoke_token` 178–190、`QuotaContentionError` 341–345、`_reserve_quota` 573–596、`_commit_quota` 599–646、`_refund_quota` 649–672、`_rollback_user_skill` 719–729、`_rollback_after_cancel` 732–743、`_is_safe_key_segment` 754–766、`_owner_from_db_row` 769–774、`_owner_from_metadata` 777–782、`_mask_uid` 785–792、`_mask_storage_key` 795–800、`_record_storage_failure` 832–854、`_delete_job_objects` 857–926、`_fetch_skill_row` 930–957、`_restore_filename` 980–991、`_write_ownership_metadata` 994–1027、`allowed_file` 1215–1217、`_empty_skills_failure` 1273–1288、`_persist_failed_skill` 1291–1345、`_fail_job_on_empty_skills` 1348–1386、`process_pdf` 1389–1663、`create_zip` 1665–1684、`_persist_stopped_skill` 1942–1989、`_request_user` 2240–2261、`_resolve_job_owner` 2263–2279、`_job_exists` 2281–2295、`_authorize_job_result` 2297–2320、`_authorize_job_control` 2322–2337、`_resolve_status_owner` 2339–2367、`_authorize_job_status` 2369–2390、`_path_owner` 2395–2412、`_authorize_local_path` 2414–2428、`_download_filename` 2439–2442、`_download_effective_status` 2445–2456、`_derived_zip_key` 2459–2463、`_try_storage_download` 2466–2483、`is_admin` 2786–2794、`get_user_from_token` 2796–2809、`_lookup_user_from_token` 2812–2910、`send_aliyun_sms` 2913–2984。

| # | 路由 / 方法 | endpoint → 函数 | 行号区间 | 读写模块级全局状态 | 依赖仅在 `app.py` 定义的辅助函数 | 导入时副作用 |
|---|---|---|---|---|---|---|
| 1 | `GET /` | `index` | 1686–1690 | 无；按请求读 `templates/index.html`（当前用 `Path(__file__)` 定位，搬迁改由 factory 注入绝对路径） | 无 | 无（仅装饰器注册） |
| 2 | `POST /api/upload` | `upload_pdf` | 1692–1812 | 配置：`ALLOWED_EXTENSIONS`、`UPLOAD_FOLDER`；job store：`job_store`；配额：`_reserve_quota`/`_refund_quota` 写 `_quota_reservations` 与台账；存储：`upload_original_file`、`delete_job_files`、`get_storage`；日志：`safe_log`；间接经 `process_pdf` 使用 S3/DB/配额/LLM | `allowed_file`、`get_user_from_token`、`is_admin`(→`_reserve_quota`)、`_reserve_quota`、`_refund_quota`、`QuotaContentionError`、`process_pdf`、`safe_log` | 无（仅装饰器；后台线程在请求期创建） |
| 3 | `GET /api/status/<job_id>` | `get_status` | 1814–1939 | 配置：`OUTPUT_FOLDER`、`PUBLIC_ERROR_MESSAGE`；job store：`job_store`（读，孤儿恢复时 `create`）；其他：`_DB_DOWN_UNTIL` 读+写、`_DB_DOWN_COOLDOWN`；存储：DB 只读（`_fetch_skill_row`）；日志：`safe_log`；不写配额/S3 | `_authorize_job_status`、`_resolve_status_owner`、`_fetch_skill_row`、`_owner_from_db_row`、`_owner_from_metadata`、`_restore_filename`、`_mask_uid`、`safe_log` | 无（仅装饰器；读 `_DB_DOWN_UNTIL`） |
| 4 | `POST /api/stop/<job_id>` | `stop_job` | 1992–2054 | 配置：`OUTPUT_FOLDER`、`JOB_CANCEL_TIMEOUT`；job store：`job_store`（读/`create`/`request_stop`/`wait_for_exit`）；配额：`_refund_quota` 写台账与 `users.remaining_tasks`；存储：DB 写 `user_skills`（`_persist_stopped_skill`）；日志：`safe_log` | `_authorize_job_control`、`_resolve_job_owner`、`_refund_quota`、`_persist_stopped_skill`、`_mask_uid`、`_is_safe_key_segment`、`safe_log` | 无（仅装饰器） |
| 5 | `DELETE /api/delete/<job_id>` | `delete_job` | 2056–2234 | 配置：`OUTPUT_FOLDER`、`UPLOAD_FOLDER`、`JOB_CANCEL_TIMEOUT`；job store：`job_store`（`mark_deleted`/`request_stop`/`request_cancel`/`wait_for_exit`/`delete`）；配额：`_refund_quota`；存储：`get_supabase_client` 读写/删 `user_skills`、`_delete_job_objects` → `get_storage()`/`job_prefixes`/失败清单文件；日志：`safe_log` | `_authorize_job_control`、`_resolve_job_owner`、`_refund_quota`、`_delete_job_objects`、`_owner_from_db_row`、`_record_storage_failure`、`_storage_failures_path`、`_mask_error_text`、`safe_log` | 无（仅装饰器） |
| 6 | `GET /download/<job_id>` | `download_result` | 2486–2657 | 配置：`OUTPUT_FOLDER`；job store：`job_store`（只读）；存储：`get_supabase_client` 读 `user_skills`、`storage_object_exists`、`generate_download_url`；鉴权：`_authorize_job_result`/`_request_user`/`is_admin`；日志：`safe_log`；无写入 | `_authorize_job_result`、`_request_user`、`is_admin`、`_resolve_job_owner`、`_download_effective_status`、`_path_owner`、`_derived_zip_key`、`_try_storage_download`、`_download_filename`、`_is_safe_key_segment`、`_mask_uid`、`_mask_storage_key`、`safe_log` | 无（仅装饰器） |
| 7 | `GET /api/local-download/<path:filename>` | `local_download` | 2659–2685 | 配置：经 `local_storage_root()` 读 `LOCAL_DATA_DIR`；存储：`local_storage_root`；鉴权：`_authorize_local_path`；日志：`safe_log`；不碰 job store/配额/DB | `_authorize_local_path`、`_path_owner`、`_mask_storage_key`、`_mask_uid`、`safe_log` | 无（仅装饰器） |
| 8 | `GET /api/jobs` | `list_jobs` | 2688–2715 | job store：`job_store.list_jobs()`（快照读）；鉴权：`get_user_from_token`（读 `DEV_MODE`/`active_tokens`/`revoked_tokens`，查 DB）；无写入、无配额、无 S3 | `get_user_from_token`、`_lookup_user_from_token` | 无（仅装饰器） |
| 9 | `GET /api/metadata/<job_id>` | `get_metadata` | 2717–2740 | 配置：`OUTPUT_FOLDER`；job store：`job_store.get`；鉴权：`_authorize_job_result`（读 job store/DB/产出目录）；日志：经鉴权的 `safe_log`；无写入 | `_authorize_job_result` | 无（仅装饰器） |
| 10 | `GET /api/skill/<job_id>/<skill_file>` | `get_skill_file` | 2742–2779 | 配置：`OUTPUT_FOLDER`；鉴权：`_authorize_job_result`；读输出目录/`chapters/`；无 job store 直接读、无写入、无配额/S3 | `_authorize_job_result` | 无（仅装饰器） |
| 11 | `POST /api/auth/send-code` | `send_verification_code` | 2987–3079 | 配置：`DEV_MODE`、`VERIFICATION_CODE_LENGTH`、`VERIFICATION_CODE_EXPIRY`、`ALIYUN_*`；鉴权状态：`verification_codes` 写；日志：`app.logger`；频控模块全局计数（`src/rate_limit.py`）；不碰 job store/配额/S3 | `_parse_login_phone`、`send_aliyun_sms` | 无（仅装饰器；阿里云 SDK 在 `send_aliyun_sms` 调用内延迟导入） |
| 12 | `POST /api/auth/verify-code` | `verify_code_and_login` | 3082–3286 | 配置：`DEV_MODE`；鉴权状态：`verification_codes` 读/改/删、`active_tokens` 写；存储：`get_supabase_client(use_service_role=True)` 读写 `users`；日志：`safe_log`、`app.logger`；不碰 job store/配额/S3 | `_parse_login_phone`、`is_admin`、`_mask_uid`、`safe_log` | 无（仅装饰器） |
| 13 | `POST /api/auth/logout` | `logout` | 3289–3330 | 鉴权状态：`active_tokens.pop`、经 `_revoke_token` 写 `revoked_tokens`/`_revoked_tokens_order`/`_revoked_tokens_lock`、读 `MAX_REVOKED_TOKENS`；存储：`get_supabase_client(token).auth.sign_out()`；日志：`app.logger`；不碰 job store/配额/S3 | `get_user_from_token`、`_lookup_user_from_token`、`_revoke_token`、`_mask_uid`(间接) | 无（仅装饰器） |
| 14 | `GET /api/user/status` | `get_user_status` | 3333–3378 | 鉴权状态：`get_user_from_token`（`DEV_MODE`/`active_tokens`/`revoked_tokens`）、`is_admin`（`ADMIN_PHONES`）；日志：`app.logger`；无写入、无 job store/配额/S3 | `get_user_from_token`、`is_admin` | 无（仅装饰器） |
| 15 | `GET /api/user/skills` | `get_user_skills` | 3381–3496 | 鉴权：`get_user_from_token`；存储：`get_supabase_client` 读 `user_skills`、回填时 update；`read_metadata_from_s3`；job store：`job_store.list_jobs()` 合并内存任务；日志：`safe_log`、`app.logger`；不碰配额 | `get_user_from_token`、`safe_log` | 无（仅装饰器） |
| 16 | `GET /api/featured-skills` | `get_featured_skills` | 3499–3561 | 鉴权（可选）：`get_user_from_token`；存储：`get_supabase_client` 读 `user_skills`、`read_metadata_from_s3`；日志：`safe_log`；不碰 job store/配额 | `get_user_from_token`、`safe_log` | 无（仅装饰器） |

补充接缝事实：

- `LLM 客户端` 不是路由接缝：16 条路由均不直接读写 LLM 客户端；`_get_llm_client`（51–56）在 `app.py` 内无调用方，真正实例化在 `src/pdf_to_skills.py:1863`，由 `POST /api/upload` 启动的 `process_pdf` 间接进入。
- `_DB_DOWN_UNTIL` 只在路由 3（`get_status`）里写入；`_DB_DOWN_COOLDOWN` 只读。搬迁时二者必须成对进入同一归属模块，否则 503 冷却会失效。
- 配额台账与所有配额全局只在 2/4/5 三条路由和 `process_pdf` 的调用链里出现；它们是纵向切片“配额”的边界。
- `POST /api/upload` 的 `file.save` 受 `app.config['MAX_CONTENT_LENGTH']`（251）约束；这是工厂配置，不应下沉到路由模块。
- `GET /api/featured-skills` 的查询只 select 了 5 列（3525–3532），未 select `metadata_storage_key`，因此 3538–3539 的 S3 回填分支在当前查询下不可达；本阶段只记录，不在搬迁 PR 顺手修。

## 2. 契约测试缺口表

判定口径：只要存在通过 Flask `test_client` 调用该路由、断言状态码/响应体/头部的用例，就记「有契约测试」；否则记「只测了内部函数」或「无」。基线实测 16 条路由都已有 HTTP 层契约测试（主要在 `tests/test_route_contracts.py`），因此没有「只测了内部函数 / 无」的路由；真正的缺口是分支级契约与测试对 `app_module` 内部属性的绑定。

| 路由 | 现有测试文件与用例名 | 判定 | 开工前必须先补的契约用例 |
|---|---|---|---|
| `/` | `test_route_contracts.py::test_root_serves_spa_without_auth`；`test_route_table.py::test_route_table_matches_snapshot` | 有契约测试 | 无；搬迁后需复核 `index()` 仍返回 `templates/index.html`（200 + `<!DOCTYPE html`），且 `url_map` 中 static 规则仍为 `/static/<path:filename>` |
| `/api/upload` | `test_route_contracts.py::test_upload_success_contract`、`test_upload_error_branches`、`test_upload_rejects_epub_without_side_effects`；`test_pipeline.py::test_upload_status_download_roundtrip`；`test_quota_atomic.py::test_upload_returns_503_on_quota_contention`、`test_admin_upload_keeps_unlimited_semantics`、`test_upload_rejects_when_db_balance_exhausted`、`test_concurrent_uploads_admit_exactly_balance`、`test_stale_cached_balance_cannot_block`；`test_local_storage_parity.py::test_upload_persists_skill_usage_and_quota`；`test_storage_ownership.py::test_upload_writes_ownership_into_metadata`；`test_job_lifecycle_concurrency.py::test_concurrent_uploads_deletes_and_polling` | 有契约测试 | ① `job_store.create` 失败 → 500 + 配额归还 + 原件/热文件/S3 前缀清理（1763–1792）；② `upload_original_file` 抛错仍放行（1751–1757）；③ `thread.start`/`register_thread` 抛错 → 归还预占并 500（1794–1802）；④ `file.save` 抛错 → 归还预占（1799–1802）；⑤ 未传 `language` 时默认 `en`（1760） |
| `/api/status/<job_id>` | `test_route_contracts.py::test_status_contract`；`test_status_auth.py::test_status_requires_token`、`test_status_rejects_other_user`、`test_status_other_job_matches_unknown_job`、`test_status_unknown_job_returns_404`、`test_status_allows_owner`、`test_status_allows_admin`、`test_status_admin_can_read_orphan_without_owner`、`test_status_db_owner_overrides_metadata`；`test_stop_tail_race.py::test_orphan_recovery_respects_stopped_row`、`test_orphan_recovery_fails_closed_when_db_unavailable`；`test_job_lifecycle_concurrency.py::test_status_error_message_is_sanitized`；`test_storage_ownership.py::test_status_orphan_restore_keeps_owner_and_respects_tombstone` | 有契约测试 | ① 输出目录存在但无 `metadata.json` → 200 且 `status=failed`、文案 `Processing interrupted (server restarted)`（1905–1915）；② DB 冷却窗口内第二次请求直接 503，不再次查库（1839–1840、1846–1848） |
| `/api/stop/<job_id>` | `test_route_contracts.py::test_stop_contract`；`test_job_control_auth.py::test_stop_requires_token`、`test_stop_unknown_job_returns_404`、`test_stop_rejects_other_user`、`test_stop_allows_owner`、`test_admin_can_control_other_users_job`、`test_cross_user_control_leaves_owner_job_untouched`；`test_quota_atomic.py::test_stop_refunds_reservation`、`test_stop_settles_quota_before_waiting_for_worker`；`test_stopped_visibility.py::test_stopped_row_survives_memory_loss`、`test_stopped_job_does_not_consume_quota`；`test_stop_tail_race.py::test_stop_timeout_keeps_stopped_row_after_late_rollback`；`test_job_lifecycle_concurrency.py::test_stop_keeps_stopped_status_after_late_worker_write`、`test_stop_and_complete_race_has_single_terminal`、`test_queued_stop_and_delete_leave_no_dirs_or_noise` | 有契约测试 | ① 孤儿输出目录停止 → 200 且 `current_step=Stopped (server restarted)`（2007–2022）；② `wait_for_exit` 返回 False 的超时分支仍返回 200 并落 stopped（2044–2050） |
| `/api/delete/<job_id>` | `test_route_contracts.py::test_delete_contract`；`test_job_control_auth.py::test_delete_requires_token`、`test_delete_unknown_job_returns_404`、`test_delete_rejects_other_user`、`test_delete_allows_owner`、`test_admin_can_control_other_users_job`、`test_cross_user_control_leaves_owner_job_untouched`；`test_quota_atomic.py::test_delete_refunds_unsettled_job_only`；`test_storage_port.py::test_delete_job_removes_unknown_prefix_object`、`test_delete_job_cleans_snapshot_when_db_fails`、`test_delete_failure_is_recorded`、`test_delete_object_failure_leaves_row_not_downloadable`、`test_delete_row_update_failure_returns_5xx`；`test_job_lifecycle_concurrency.py::test_delete_cancels_worker_waits_and_removes_job`、`test_delete_during_slow_persistence_leaves_no_ghost`、`test_delete_window_does_not_resurrect_job`、`test_delete_removes_job_restored_after_snapshot`、`test_unknown_delete_ids_do_not_grow_tombstones`、`test_delete_removes_store_when_s3_cleanup_raises` | 有契约测试 | ① 已上传热文件的删除分支（2112–2120）；② `wait_for_exit` 超时后仍继续清文件与 DB 行（2089–2090）；③ 删除后 store 记录无条件移除（2198） |
| `/download/<job_id>` | `test_route_contracts.py::test_download_contract`、`test_result_routes_unknown_job_returns_404`；`test_result_routes_auth.py::test_download_requires_token`、`test_download_rejects_other_user`、`test_download_allows_owner`、`test_cross_user_cannot_access_uploaded_job`；`test_status_auth.py::test_download_allows_admin`；`test_download_fallback.py` 的 14 个 `test_download_*`/`test_job_exists_*` 用例；`test_download_terminal_state.py` 的 5 个用例 | 有契约测试 | ① job 不在内存时从 `metadata.json.source` 生成下载文件名（2627–2633） |
| `/api/local-download/<path:filename>` | `test_route_contracts.py::test_local_download_contract`；`test_result_routes_auth.py::test_local_download_requires_token`、`test_local_download_rejects_other_user_and_unknown_owner`、`test_local_download_allows_owner`、`test_path_owner_rejects_non_normalized_paths`、`test_local_download_rejects_path_traversal`；`test_status_auth.py::test_local_download_allows_admin` | 有契约测试 | 无 |
| `/api/jobs` | `test_route_contracts.py::test_jobs_contract`；`test_jobs_endpoint.py` 的 5 个用例；`test_status_auth.py::test_jobs_endpoint_hides_legacy_job_without_owner`、`test_jobs_endpoint_admin_sees_only_own_jobs`；`test_redlines.py::test_jobs_endpoint_must_not_expose_tokens` | 有契约测试 | 无 |
| `/api/metadata/<job_id>` | `test_route_contracts.py::test_metadata_contract`、`test_result_routes_unknown_job_returns_404`；`test_result_routes_auth.py::test_metadata_requires_token`、`test_metadata_rejects_other_user`、`test_metadata_allows_owner`；`test_status_auth.py::test_metadata_allows_admin` | 有契约测试 | 无 |
| `/api/skill/<job_id>/<skill_file>` | `test_route_contracts.py::test_skill_contract`；`test_result_routes_auth.py::test_skill_file_requires_token`、`test_skill_file_rejects_other_user`、`test_skill_file_allows_owner`；`test_status_auth.py::test_skill_file_allows_admin` | 有契约测试 | ① `chapters/*.md` 模糊匹配回退（2760–2767）；② 目录内 `SKILL.md` 与直接文件两条读取分支均已覆盖，只需补章节回退一条 |
| `/api/auth/send-code` | `test_route_contracts.py::test_send_code_contract`、`test_send_code_without_json_body_returns_400`、`test_send_code_rejects_invalid_phone`、`test_send_code_accepts_plus_86_prefixed_phone`；`test_send_code_rate_limit.py` 的 6 个用例；`test_auth.py::test_send_code_requires_phone` | 有契约测试 | ① 生产模式短信凭证缺失 → 500 固定文案（3053–3059）；② `send_aliyun_sms` 返回 `success=False` → 500（3062–3072） |
| `/api/auth/verify-code` | `test_route_contracts.py::test_verify_code_contract`、`test_verify_code_without_json_body_returns_400`、`test_verify_code_rejects_invalid_phone_without_creating_user`；`test_status_auth.py::test_verify_code_expired_rejected`、`test_verify_code_locks_after_three_failures`、`test_verify_code_is_single_use`；`test_auth.py::test_wrong_verification_code_rejected` | 有契约测试 | ① DEV 分支 DB 建号失败回退 mock user（3147–3155）；② 生产分支建号/登录 DB 异常回退 mock user（3249–3257）；③ 管理员登录响应 `remaining_tasks == -1`（3161、3263） |
| `/api/auth/logout` | `test_route_contracts.py::test_logout_contract`、`test_logout_invalidates_token`、`test_logout_without_json_body_does_not_500`、`test_logout_forged_tokens_not_remembered`、`test_revoked_tokens_evict_oldest_when_over_limit` | 有契约测试 | ① `eyJ` 开头 JWT 分支调用 `auth.sign_out()` 且异常不阻断（3316–3321） |
| `/api/user/status` | `test_route_contracts.py::test_user_status_contract`；`test_auth.py::test_dev_login_creates_user_with_initial_quota`、`test_user_status_requires_token`、`test_dev_token_accepted_in_dev_mode`、`test_dev_token_with_empty_suffix_rejected`、`test_dev_token_with_invalid_phone_suffix_rejected`、`test_dev_token_rejected_when_not_dev_mode`；`test_redlines.py::test_dev_token_must_be_rejected_when_not_dev_mode` | 有契约测试 | ① 管理员走该路由返回 `remaining_tasks == -1`（3364）；② 数据库异常时 500 固定文案不回显内部异常（3376–3378） |
| `/api/user/skills` | `test_route_contracts.py::test_user_skills_contract`、`test_user_skills_lists_stopped_job`；`test_stopped_visibility.py::test_stopped_row_survives_memory_loss`；`test_failed_job_persistence.py::test_empty_skills_failure_persists_failed_row`；`test_storage_port.py::test_delete_object_failure_leaves_row_not_downloadable` | 有契约测试 | ① S3 metadata 成功回填 `skills_data` 并 update 行（3430–3443）；② 旧记录 `pdf_name` 为 `pdf`/空时从 `skills_data.skills[0].name` 恢复（3446–3458）；③ 内存中 `processing/queued` 任务合并进列表（3464–3476） |
| `/api/featured-skills` | `test_route_contracts.py::test_featured_skills_contract`、`test_featured_skills_invalid_limit_degrades`；`test_local_storage_parity.py::test_featured_skills_returns_rows_in_local_mode` | 有契约测试 | ① 固化当前 S3 回填分支行为：查询未 select `metadata_storage_key`，`skills_data` 为空时返回空列表（3525–3539）；该缺口只补测试，不修行为 |

开工前测试解耦（与上表同等优先，不改运行时逻辑）：

- 现有测试与 `app.py` 模块属性强绑定：直接访问 `app_module` 的 **54 个属性、共 411 次**；高频项为 `job_store` 139、`OUTPUT_FOLDER` 34、`_quota_reservations` 23、`_reserve_quota` 19、`_QUOTA_LEDGER_FILE` 17、`get_supabase_client` 14、`_QUOTA_LOCK` 14、`_quota_committed` 13、`_commit_quota` 13、`_consume_quota` 9、`restore_jobs_from_disk` 8、`restore_quota_reservations` 8、`is_admin` 8、`_refund_quota` 7 等；另有 `monkeypatch.setattr(app_module, ...)` 场景，其中 `get_supabase_client` 为 **8 处**（`test_download_terminal_state.py` 1、`test_failed_job_persistence.py` 1、`test_review30_gaps.py` 1、`test_stop_tail_race.py` 2、`test_storage_port.py` 2、`test_storage_ownership.py` 1），此前的“5 处”只统计了 `monkeypatch.setattr` 的其中一部分请求写法，已更正。`app.py` 生产侧调用 `get_supabase_client` 共 **21 处**（另有 62 行导入），搬迁后这些调用会分散到 `src/web/*`，测试不能只 patch `app_module`。
- 0c 搬走 `restore_jobs_from_database`/`restore_jobs_from_disk`/`_restore_on_startup` 与归属辅助后，直接访问 `app_module.restore_jobs_from_disk`（8 次）、`_restore_on_startup`（2 次）、`restore_jobs_from_database`（2 次）、`_fetch_skill_row`（1 次）、`_is_safe_key_segment`（2 次）的用例会 `AttributeError`；片 4 搬走配额实现后，访问 `_quota_reservations`（23）、`_QUOTA_LEDGER_FILE`（17）、`_QUOTA_LOCK`（14）、`_quota_committed`（13）、`_QUOTA_COMMIT_ATTEMPTS`（6）以及 patch `_record_task_used`/`_release_quota` 等的用例同样会红，或者更危险地“patch 了旧模块属性、测试仍绿但新模块未生效”。这些必须在 0c 与片 4 开工前迁到 `flask_app.extensions["skilldistill"]` / `deps` 的统一替换入口，属于纯测试改造 PR（≤600 行、≤5 文件）。
- 所有搬运 PR 必须保持 `test_route_table.py` 中 `EXPECTED_ENDPOINTS` 的裸 endpoint 名（`index`、`upload_pdf`、`logout` 等，52–72 行）不变；不得用全局统一测试放宽来掩盖搬迁差异。

## 3. 切片顺序

规则：逻辑上共 **14 片**（`0a/0b/0c/1a/1b/2a/2b/3a/3b/3c/4/5/6a/6b`，与下表逐行对应）。每片可含 1–4 个按序合入的 **PR 步**；每个 PR 步必须同时满足：**原始 diff（GitHub 原始 additions+deletions）≤400 行、文件数 ≤5**，并且净改动估算 ≤320 行、文件数 ≤5（第 5 节计法待定，待定期间两种口径都按上限执行）。若某步原始 diff 超 400，优先继续拆步，而不是放宽上限。

大段搬运的通用做法：若一步需要搬运 N 行且约 `2N + 接线 > 400`，拆成两步：① **复制并切换**——把代码复制到新模块、切换调用方/路由注册，旧定义暂留为未被调用的死代码（不加装饰器、不进 `url_map`），原始 diff 约 `N + 接线`；② **删除旧定义**——删掉旧代码，原始 diff 约 `N + 接线`。两步之间 `test_route_table.py` 与全部契约测试必须保持全绿；第二步合入后不留重复实现。单函数超过约 180 行的（`verify_code_and_login` 204 行、`process_pdf` 275 行）必须走这个两步法。

| 片 | 名称 | 涉及路由 | PR 步（每步原始 diff 预计） | 预计净改动 | 依赖前置片 | 可独立合并的理由 |
|---|---|---|---:|---|---|---|
| 0a | 环境配置/路径/失败文案常量外移 | 无 | S1：纯配置常量外移（~190；3 文件） | ~30 | 无 | 只改 import；搬 `98`、`101–106`、`132–137`、`139–143`、`145–147`、`240–243`、`256–265`、`267–302`、`809`。选“`_normalize_phone` 随 `ADMIN_PHONES` 一并进 0a”：它只依赖 `re`、是 6 行纯函数，放 `src/web/config.py` 可让 `ADMIN_PHONES` 导入期一次求值完成，避免 `config.py` 反向 import `app.py`，也避免 env 解析拆到 1a 后二次求值；**不含** `verification_codes`/`active_tokens`/`revoked_tokens`（149–162）与 `_is_valid_mobile`/`_PHONE_INPUT_RE`/`_parse_login_phone`（109–129，留 1a/1b） |
| 0b | 应用工厂 + DI 骨架 | 无 | S1：`create_app`/deps/QuotaPort/显式 endpoint 注册器与路径配置（~300；4 文件） | ~120 | 0a | `app = create_app()` 保持 `app_module.app`；把 `app.py:164–165` 的 Flask/`ProxyFix` 一并搬入；在 factory 固定 `root_path`、`templates`、`static` 与 `INDEX_HTML_PATH`；路由模块用 `app.add_url_rule(..., endpoint='裸名')` 注册，不用 Blueprint 前缀 |
| 0c | 启动恢复编排入工厂 | 无 | S1：归属/脱敏/DB 行辅助 → `src/web/ownership.py`（~230）；S2：任务恢复编排 → `src/web/startup.py`（~380） | ~60 | 0b（片内 S1→S2） | S1 先搬 `754–766`、`769–800`、`930–957`、`963–991`（`_is_safe_key_segment`/`_owner_*`/`_mask_*`/`_fetch_skill_row`/`_restore_db_row`/`_resolve_restore_owner`/`_restore_filename`）；第 960 行的 `_DB_DOWN_UNTIL`/`_DB_DOWN_COOLDOWN` 排除在外，留给 3a-S2 与 `/api/status` 同模块；S2 搬 `1030–1199` 与调用 `1204–1209`。`restore_quota_reservations()`（675）及调用（1213）留给片 4，因此 0c 不依赖 3a/片 4 |
| 1a | 鉴权：会话、令牌、登出、用户状态 | `/api/auth/logout`、`/api/user/status` | S1a：从 config 导入 `_normalize_phone`；搬鉴权状态/`_is_valid_mobile`/`_revoke_token`/令牌解析（~330）；S1b：`_request_user` + 两条路由（~240） | ~45 | 0a、0b（S1a→S1b） | S1a 从 `src/web/config.py` 导入 `_normalize_phone` 与 `ADMIN_PHONES`（已在 0a 交付），只搬 `_is_valid_mobile`/`_revoke_token`/`is_admin`/`get_user_from_token`/`_lookup_user_from_token` 与 `active_tokens`/`revoked_tokens` 状态；S1b 搬 `_request_user` 与两条路由；`verification_codes` 留给 1b |
| 1b | 鉴权：验证码登录 | `/api/auth/send-code`、`/api/auth/verify-code` | S1：短信/手机号解析/OTP 状态（~200）；S2：send-code 路由（~210）；S3a：verify-code 复制+切换（~220）；S3b：删除旧 verify-code（~210） | ~55 | 1a（S1→S2→S3a→S3b） | S3 两步搬运 204 行的 `verify_code_and_login`；中间态旧函数不再注册路由，S3b 后无重复；发码/登录只碰 OTP/`active_tokens`/`users` |
| 2a | 上传入口 | `/api/upload` | S1：upload 路由 + `allowed_file`（~280；2 文件） | ~45 | 0b、1a、1b | 路由只做鉴权、经 `deps.quota` 预占、落盘、建 job、经 `deps.tasks` 起线程；`process_pdf` 仍由 `app.py` 实现但通过端口注入，本片不搬后台任务 |
| 2b | 上传后台任务与失败收尾 | 无（由 `/api/upload` 触发） | S1：失败辅助/`create_zip`/归属 metadata → `src/web/failures.py`（~350）；S2a：复制 `process_pdf` → `src/web/tasks.py` 并切换 `deps.tasks`（~300）；S2b：删除旧 `process_pdf`（~280） | ~65 | 0b、0c、2a（S1→S2a→S2b） | 明确依赖 2a（不再写“可独立于 2a 合”）；S1 搬 `1273–1386`、`994–1027`、`1665–1684`，S2 两步搬 `1389–1663`；常量已在 0a 的 `src/web/config.py` |
| 3a | 任务状态：查询与鉴权矩阵 | `/api/status/<job_id>` | S1：authz 辅助 → `src/web/authz.py`（~270）；S2：status 路由 → `src/web/routes/status.py`（~280） | ~85 | 0b、0c、1a（S1→S2） | S1 搬 `2240` 之后的 `_resolve_job_owner`/`_job_exists`/`_authorize_job_result`/`_authorize_job_control`/`_resolve_status_owner`/`_authorize_job_status`（`_request_user` 已在 1a）；S2 搬 `1814–1939` 与 `_DB_DOWN_UNTIL`/`_DB_DOWN_COOLDOWN`（960 行，0c-S1 已排除） |
| 3b | 任务状态：停止 | `/api/stop/<job_id>` | S1：stop 路由 + `_persist_stopped_skill`（~240；2 文件） | ~30 | 0b、0c、3a | 走已交付的 `deps.quota` 端口、3a 的 `_authorize_job_control`、0c 的归属辅助与 job store 端口；停止/竞争用例整片回归 |
| 3c | 任务状态：删除 | `/api/delete/<job_id>` | S1：存储清理/失败清单 → `src/web/storage_cleanup.py`（~240）；S2：delete 路由 → `src/web/routes/delete.py`（~380） | ~60 | 0b、0c、3a（S1→S2） | S1 搬 `809`、`812–854`、`857–926`；S2 搬 `2056–2234`，走 `deps.quota` 与 3a authz；失败清单与 DB 行保留规则由现有用例锁定 |
| 4 | 配额服务 | 无新增路由；服务 `/api/upload`、`/api/upload` 后台任务、`/api/stop`、`/api/delete` 与启动恢复 | S1a：台账 globals+读写（~280）；S1b：CAS/原子辅助（~210）；S2a：幂等提交/预占/计次（~240）；S2b：归还/启动恢复/rollback（~200）；S3：切换 deps 绑定并把 `restore_quota_reservations()` 调用迁入 factory（~60） | ~70 | 0b、0c、1a、2a、2b、3b、3c（片内 S1a→S1b→S2a→S2b→S3） | 0b 已交付 `QuotaPort` 接口，2a/2b/3b/3c 全经 `deps.quota` 调用；片 4 才交付实现并换绑定，所以依赖必须包含所有调用方，补上 2a/3c；S1a 搬 `305–434`、S1b 搬 `437–532`、S2a 搬 `535–646`、S2b 搬 `649–743` |
| 5 | 下载 | `/download/<job_id>`、`/api/local-download/<path:filename>` | S1：下载/路径辅助 → `src/web/download.py`、`src/web/paths.py`（~170）；S2：download 路由（~360）；S3：local-download 路由（~70） | ~50 | 0b、0c、1a、3a（S1→S2→S3） | S1 搬 `2439–2483` 与 `2393–2428`；S2 搬 `2486–2657`；S3 搬 `2659–2685`；状态门顺序由终端态/回退用例锁定，两条路由互相依赖所以同片 |
| 6a | 其余：页面与只读任务接口 | `/`、`/api/jobs`、`/api/metadata/<job_id>`、`/api/skill/<job_id>/<skill_file>` | S1：四条只读路由 → `src/web/routes/misc.py`（~200；2 文件） | ~35 | 0b、1a、3a | 搬运行数为 `4+27+23+37=91`，原始 diff 约 182+接线；`index()` 改用 factory 注入的 `INDEX_HTML_PATH`，不再用 `Path(__file__)`（直接搬会按 `src/web/routes/` 解析导致 404） |
| 6b | 其余：用户技能与精选技能 | `/api/user/skills`、`/api/featured-skills` | S1：featured-skills 路由（~140）；S2：user/skills 路由（~250） | ~40 | 0b、1a（S1→S2） | 最后搬两条读多写少接口；完成后 `app.py` 只剩 `create_app()` 装配与 `__main__` 启动 |

关键实现约束（与切片表配套）：

- **裸 endpoint 方案（修 `test_route_table.py:52–72` 断言）**：Flask 3.0 的 `register_blueprint` 会把 endpoint 改成 `蓝图名.函数名`，与快照期望的裸名冲突。因此**不使用 Blueprint**；路由模块统一暴露 `register(app, deps)`，在内部用 `app.add_url_rule(rule, endpoint='index'/'upload_pdf'/..., view_func=..., methods=[...])` 显式传入裸 endpoint，或在 `src/web/factory.py` 提供同语义的 `add_route()` 薄封装。`provide_automatic_options=True`、`strict_slashes=True` 保持默认，不得改变 `url_map` 的 rule/methods/endpoint/flags 快照。
- **`index()` 路径方案**：`src/web/config.py` 计算 `PROJECT_ROOT = Path(__file__).resolve().parents[2]`（`src/web/config.py` 的 `parents[2]` 是仓库根），并导出 `INDEX_HTML_PATH = PROJECT_ROOT / 'templates' / 'index.html'`；`create_app()` 用 `Flask(__name__, root_path=str(PROJECT_ROOT), template_folder='templates', static_folder='static')` 创建 app，并把 `INDEX_HTML_PATH` 放入 `deps`/`app.config`。`index()` 只读 `deps.config.INDEX_HTML_PATH`（或 `current_app.config['INDEX_HTML_PATH']`），不得再依赖 `__file__` 所在目录。
- **配额端口与交付顺序**：0b 在 `src/web/deps.py` 定义 `QuotaPort`（`reserve_quota`、`commit_quota`、`refund_quota`、`rollback_after_cancel`、`restore_on_startup`）并在 `AppDeps` 暴露 `quota` 字段；实现先由 `app.py` 现有函数包装提供，过渡期用请求期延迟查找避免 `app.py` 与 factory 的导入期循环依赖。2a、2b、3b、3c 一律只调用 `deps.quota.*`，不得直接 import `app.py` 配额函数。片 4 把实现搬入 `src/web/quota.py`，在 S3 切换 `AppDeps.quota` 绑定并把 `restore_quota_reservations()` 调用迁入 factory；依赖前置片写全 `2a/2b/3b/3c`，避免“调用方先到、服务后到”的中间态。
- **拆步备案**：若 1b-S3a/S3b 或 2b-S2a/S2b 在评审时发现单步原始 diff 仍超 400，按“辅助函数先搬、路由后搬”继续拆；若某片文件数将超 5，把纯函数辅助拆出独立模块（如 `src/web/ownership.py`、`src/web/authz.py`），不得把两个不相关职责合并进一个新文件。

## 4. 顺序硬约束

1. **`app.py`、`templates/index.html` 同一时间只开一条代码线。** 所有切片 PR 都改 `app.py`（至少改 composition root 的导入与注册），`templates/index.html` 的契约测试又是文本断言、无构建步骤；并行开线会产生同文件冲突、让“每片可独立回滚”失效，也容易把前端改动误判成后端搬迁的回归。涉及 `templates/index.html` 的功能 PR 与阶段 8 切片必须串行合并，不共享分支。
2. **应用工厂与 DI（0b）必须排在第一片业务切片（1a）之前。** 完整顺序是 `0a → 0b → 0c → 1a → 1b → 2a → 2b → 3a → 3b → 3c → 4 → 5 → 6a → 6b`；0a/0b/0c 是骨架片，不是“第一片业务切片”，但同样必须在 1a 之前完成。理由：
   - 1a 要把路由移出 `app.py` 注册到显式 endpoint 的 `register(app, deps)`；没有 `create_app()` 的注册接口，路由模块只能反向 `import app`，形成循环导入。
   - 现在 `app.py` 在导入期执行 G1–G6（尤其 G6 的 DB/磁盘恢复与配额归还）；不在 1a 之前把生命周期收进 factory，后续每搬一个模块都会把导入副作用带进新模块，测试与 WSGI 启动行为会分裂。
   - 现有测试通过 `app_module` 单例注入替身；0b 提供的 `deps`/`flask_app.extensions["skilldistill"]` 是迁移这些 monkeypatch 点的唯一统一接缝。若先搬路由再补 DI，会要求同时改路由、测试、工厂，违反“零行为变更”的评审口径。
   - 可回滚性：0a/0b/0c 只改装配与前置辅助，不碰路由函数体；任何一步失败可整片 revert，已搬切片不受影响。若在切片之后才引入工厂，回滚会牵动所有已搬模块。
   - 0c 内部先 S1（归属/脱敏辅助进 `src/web/ownership.py`）再 S2（任务恢复进 `src/web/startup.py`）；配额归还调用与实现明确留到片 4，0c 不依赖 3a/片 4，避免中间态失败。
3. 切片之间严格串行：按上表 14 片顺序推进，片内 PR 步也按列出的 S1→S2→… 顺序合入；纯测试补洞（第 2 节）可在对应切片开工前并行准备，但不得改运行时文件。

## 5. diff 计法（待定）

> 状态：**待定**。评审要求先挂起本节计法（纯搬迁是否按 git 改名识别后的净改动计规模），等用户拍板。在拍板前，两种口径都成立：每个 PR 步的**原始 diff ≤400 行、≤5 文件**（第 3 节），并且净改动估算 ≤320 行、≤5 文件；文中不再把“净改动扣减”当作放宽上限的理由。

下面保留待拍板的计法草案，供决策引用：

- **规模口径**：纯搬迁 PR 拟以 `git diff --find-renames --find-copies --find-copies-harder --stat <base>..<head>` 识别出的净改动计规模；Git 识别为 rename/copy 的整文件搬运拟不计入 320 行上限。对单文件内块级搬迁（Git 因 `app.py` 仍保留而不识别整文件 rename），PR 正文须列出“搬运行数”，评审用 `git diff --color-moved=blocks` 确认逐行原样搬运后才从规模中扣除；无法证明为原样搬运的改动一律按普通 diff 全额计入。
- **标签区分**：纯搬迁 PR 拟打 `stage8/move`；包含任何行为改动的 PR 拟打 `stage8/change`。标签与具体名称待用户拍板。
- **搬迁 PR 评审只看两件事**：① 是否零行为变更——`test_route_table.py` 快照不变（含裸 endpoint）、全部现有测试通过、响应状态码/JSON 字段/Header/无变化、无配置/迁移改动；② 是否夹带修复——函数体只允许改 import、从 `deps`/`current_app` 取依赖、改模块归属，不允许改条件分支、错误文案、默认值、排序、锁顺序。
- **不适用于夹带修复的 PR**：一旦搬迁 PR 必须顺带改行为（例如解耦时发现必须改并发顺序/错误码/查询列），不得按搬迁计法扣行，必须拆出独立的 `fix:` PR 先行或后行；该 PR 按普通规则全额计 diff（代码 PR 硬顶文件数 ≤5、diff ≤400 行，计划按 ≤320 行），并在 PR 正文写明行为差异与回滚方式。原有 `.github/workflows/pr-size.yml` 仍按 GitHub API 的原始 additions+deletions 做提醒；无论本节最终拍板结果如何，阶段 8 的每个 PR 步都先满足第 3 节的原始 diff ≤400 硬约束。
- 纯测试 / 纯文档 PR 继续按仓库规则放宽到 ≤600 行、≤5 文件，且不得夹带运行时代码。

## 6. 防回潮（不在本 PR 实现）

落地一条检查即可：在 CI 里运行 `scripts/check_app_boundary.py`（或等价 pytest 用例），以 AST 检查 `app.py`：

- 维护“剩余可留在 `app.py` 的路由 endpoint 白名单”和“顶层函数/全局变量白名单”；新增 `@app.route`、新增路由函数、或在 `app.py` 新增白名单外的顶层函数/全局赋值即失败；
- 同时检查 `app.py` 行数相对基线不得增加（切片期间允许下降；0a–0c 骨架片例外在 PR 中显式登记）；
- 检查 `app.py` 中不得出现新的 `Flask(`、`ProxyFix(`、`Blueprint(` 或 `register_blueprint` 调用；路由只能从 `src/web/routes/` 经 `register(app, deps)` 注册，且 endpoint 必须是裸名；
- 报错文案直接指向新归属目录（`src/web/routes/` 或对应领域模块如 `src/web/tasks.py`、`src/web/quota.py`），并禁止把已搬走的符号重新写回 `app.py`。

该检查在 0b 之后单独用 `ci:`/`test:` PR 落地；本条只定义做法，本 PR 不写脚本、不改 CI。

## 7. 第一周只做测量与骨架、不产出功能

第一周允许的产出只有三类，全部不改变用户可见行为：

1. **测量固化**：本蓝图入库；补跑并记录基线（当前 `git rev-parse`、`wc -l app.py`、`pytest` 实际结果、路由表快照），数字以命令/CI 实际输出为准，不估算。
2. **契约补洞（纯测试 PR）**：按第 2 节“开工前必须先补”清单拆成测试 PR（每 PR ≤5 文件、≤600 行、不含运行时代码）；先补 1a/1b 鉴权、0c 恢复与片 4 配额所需的分支与测试解耦（把 `monkeypatch.setattr(app_module, ...)` 与 54 个 `app_module` 属性访问迁到 `deps`/`flask_app.extensions` 的统一替身入口），再补其余。特别是 0c 搬走 `restore_jobs_from_*`/ownership、片 4 搬走配额私有状态前，未解耦用例必须清零。
3. **骨架（0a / 0b / 0c）**：配置外移、factory + DI（含 `QuotaPort` 接口、显式裸 endpoint 注册器、`PROJECT_ROOT`/`INDEX_HTML_PATH` 与 `root_path`）、任务恢复入工厂（含 0c-S1 ownership 前置；配额归还调用留到片 4）；不搬任何路由、不新增功能、不改 `templates/index.html`。0b 合入后先跑一次完整 CI（含 `pytest`、首页 200、冒烟测试），确认 `app_module.app` 与 `test_route_table.py` 完全一致，再开 1a。

**耦合过深时的止损写法**（触发条件：某 PR 步原始 diff >400、文件数 >5、净改动 >320、必须改测试断言才能过、或需要改路由表/响应契约）：

- 不硬搬、不加兼容开关、不改行为凑测试。立即停在该步之前，把该片标为 `blocked`，在 PR/看板写清三件事：卡住的具体全局变量/函数（带行号）、反向依赖方向、需要先拆出的前置小片。
- 用“先搬无状态部分、后搬有状态部分”的止损：只搬纯函数/只读辅助到新模块，原路由仍从 `app.py` 通过 `from ... import ...` 调用；有状态的 `job_store`/配额/鉴权状态留在原处，等 0b 的 deps 接缝完善后再搬。
- 若必须改行为才能解耦：停止搬迁 PR，另开 `fix:` PR 单独修，并在其后重新从新基线切搬迁分支；不得在 `stage8/move` PR 里夹带修复。
- 每步在独立分支上完成，失败可整步 revert；若同一时间有 `templates/index.html` 需求，先冻结拆分队列，处理完那条线再继续，不同时修改两个入口文件。

## 8. 不做清单

- 不重写框架：不改 Flask、不改 WSGI/启动方式、不引入新 Web 框架或构建步骤。
- 不一次性大爆炸：不在一个 PR 里搬完全部路由，不做“先删 `app.py` 再重建”的重写式拆分。
- 不按行数机械切：不按“每 300 行一个文件”切分；切片边界按第 3 节的纵向职责与依赖归属，允许某片行数少、某片行数多但不能跨职责。
- 不在搬迁 PR 夹带修复：发现 bug、竞态、文案、默认值、查询列问题，一律另开 `fix:` PR；`stage8/move` PR 只做原样搬迁与接线。
- 附加边界：不改 `templates/index.html`、不改 API.md 契约、不改 `skills2app/`、不改数据库迁移、不调整 LLM/解析逻辑；如切片中发现必须调整，先回到第 7 节止损流程。
