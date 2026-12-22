# 阶段 8：`app.py` 拆分蓝图与切片顺序

> 基线：`feature/local-storage @ 2dfcba8`；`app.py` 共 3579 行，16 个业务路由。
> 本文只做测量与改造方案，不改 `app.py`、`templates/index.html` 或任何运行时逻辑。
> 术语约定：PR（合并请求）、CI（持续集成：提交后自动跑测试的流水线）、diffstat（改动统计）、factory（应用工厂）、DI（依赖注入）、ADR（架构决策记录）。

## 0. 测量口径

- 行号来自基线 `2dfcba8` 的真实文件，用 AST 取“装饰器起始行至函数结束行”，与 `grep -n '^@app.route'` 交叉核对。
- 路由总数与 `tests/test_route_table.py::EXPECTED_BUSINESS_ROUTE_COUNT` 一致：16 条业务路由 + Flask 内置 `static`。
- 辅助函数行号采用同一份 AST 输出；下表只列路由直接调用或直接读写的辅助函数，间接调用链在“全局状态”列用 `→` 标出。
- 测试名称来自 `tests/test_*.py` 源码中的实际函数名，不按印象补写。

### 0.1 模块级全局状态分组

| 记号 | 实际对象（行号） |
|---|---|
| 配置 | `DEV_MODE`(98)、`ADMIN_PHONES`(133–137)、`ALIYUN_*`(140–143)、`VERIFICATION_CODE_*`(146–147)、`UPLOAD_FOLDER`/`OUTPUT_FOLDER`(240–241)、`ALLOWED_EXTENSIONS`(242)、`MAX_FILE_SIZE`(243)、`JOB_CANCEL_TIMEOUT`(257–262)、`PUBLIC_ERROR_MESSAGE`(265)、`EMPTY_SKILLS_*`(273–302) |
| 鉴权状态 | `verification_codes`(150)、`active_tokens`(153)、`MAX_REVOKED_TOKENS`(157)、`revoked_tokens`/`_revoked_tokens_order`/`_revoked_tokens_lock`(160–162) |
| job store | `job_store = JobStore()`(254) |
| 配额台账 | `_QUOTA_LOCK`(316)、`_QUOTA_COMMIT_LOCKS`(319)、`_quota_reservations`(321)、`_quota_committed`(323)、`_QUOTA_*`(324–329)、`_QUOTA_LEDGER_FILE`(336–338) |
| 存储客户端 | 无模块级缓存客户端；每次调用 `get_supabase_client(...)`、`get_storage()`、`storage.port`/`s3_storage` 薄封装函数（导入 65–81，调用点见各路由） |
| S3 | `upload_job_outputs`、`upload_original_file`、`generate_download_url`、`delete_job_files`、`read_metadata_from_s3`、`storage_object_exists`（导入 65–72） |
| LLM 客户端 | 路由不直接读写；`_use_local_llm`/`_get_llm_client`(46–56) 在 `app.py` 内无调用方，实际客户端在 `src/pdf_to_skills.py` 内创建 |
| 日志 | `safe_log`(168–175) → `app.logger`；部分鉴权路由直接用 `app.logger` |
| 其他 | `_DB_DOWN_UNTIL`/`_DB_DOWN_COOLDOWN`(960)、`_STORAGE_FAILURES_FILE`(809)、`_STORAGE_PATH_PREFIXES`(2393)、`_KEY_SEGMENT_RE`(751) |

### 0.2 `app.py` 顶层导入期副作用（所有路由共同承受）

- G1 `load_dotenv(.env)`：24–31；`sys.path.insert(src)`：34。
- G2 `app = Flask(__name__)` 与 `ProxyFix`：164–165；16 个 `@app.route` 在导入时注册。
- G3 密钥：读 `SECRET_KEY`，否则读写 `data/.secret_key`（194–205，可能落盘）。
- G4 日志：设置 werkzeug/root 级别，创建 `LOGS_DIR=/tmp/pdf2skills_logs` 并挂 `RotatingFileHandler`（208–237）。
- G5 目录与常量：创建 `/tmp/pdf2skills_uploads`、`/tmp/pdf2skills_outputs`（240–251）；初始化 `job_store`（254）。
- G6 启动恢复：`restore_jobs_from_database()` → `_restore_on_startup()`（1204–1209）、`restore_quota_reservations()`（1213）。导入即访问 DB/扫描磁盘/写配额台账。

> 下表的“导入时副作用”列只写路由自身的额外副作用；G1–G6 是 `app.py` 顶层的公共副作用，切片后必须由 factory（应用工厂）承接。

## 1. 接缝清单（16 个 `@app.route`）

辅助函数索引（均为 `app.py` 内定义）：`_normalize_phone` 101–106、`_is_valid_mobile` 109–111、`_parse_login_phone` 117–129、`safe_log` 168–175、`_revoke_token` 178–190、`QuotaContentionError` 341–345、`_reserve_quota` 573–596、`_commit_quota` 599–646、`_refund_quota` 649–672、`_rollback_user_skill` 719–729、`_rollback_after_cancel` 732–743、`_is_safe_key_segment` 754–766、`_owner_from_db_row` 769–774、`_owner_from_metadata` 777–782、`_mask_uid` 785–792、`_mask_storage_key` 795–800、`_record_storage_failure` 832–854、`_delete_job_objects` 857–926、`_fetch_skill_row` 930–957、`_restore_filename` 980–991、`_write_ownership_metadata` 994–1027、`allowed_file` 1215–1217、`_empty_skills_failure` 1273–1288、`_persist_failed_skill` 1291–1345、`_fail_job_on_empty_skills` 1348–1386、`process_pdf` 1389–1663、`create_zip` 1665–1684、`_persist_stopped_skill` 1942–1989、`_request_user` 2240–2261、`_resolve_job_owner` 2263–2279、`_job_exists` 2281–2295、`_authorize_job_result` 2297–2320、`_authorize_job_control` 2322–2337、`_resolve_status_owner` 2339–2367、`_authorize_job_status` 2369–2390、`_path_owner` 2395–2412、`_authorize_local_path` 2414–2428、`_download_filename` 2439–2442、`_download_effective_status` 2445–2456、`_derived_zip_key` 2459–2463、`_try_storage_download` 2466–2483、`is_admin` 2786–2794、`get_user_from_token` 2796–2809、`_lookup_user_from_token` 2812–2910、`send_aliyun_sms` 2913–2984。

| # | 路由 / 方法 | endpoint → 函数 | 行号区间 | 读写模块级全局状态 | 依赖仅在 `app.py` 定义的辅助函数 | 导入时副作用 |
|---|---|---|---|---|---|---|
| 1 | `GET /` | `index` | 1686–1690 | 无；按请求读 `templates/index.html` | 无 | 无（仅装饰器注册） |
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
- `_QUOTA_COMMIT_LOCKS`、台账文件路径与所有配额全局只在 2/4/5 三条路由和 `process_pdf` 的调用链里出现；它们是纵向切片“配额”的真正边界。
- `POST /api/upload` 的 `file.save` 受 `app.config['MAX_CONTENT_LENGTH']`（251）约束；这是工厂配置，不应下沉到路由模块。
- `GET /api/featured-skills` 的查询只 select 了 5 列（3525–3532），未 select `metadata_storage_key`，因此 3538–3539 的 S3 回填分支在当前查询下不可达；本阶段只记录，不在搬迁 PR 顺手修。

## 2. 契约测试缺口表

判定口径：只要存在通过 Flask `test_client` 调用该路由、断言状态码/响应体/头部的用例，就记「有契约测试」；否则记「只测了内部函数」或「无」。基线实测 16 条路由都已有 HTTP 层契约测试（主要在 `tests/test_route_contracts.py`），因此没有「只测了内部函数 / 无」的路由；真正的缺口是分支级契约与测试对 `app_module` 内部属性的绑定。

| 路由 | 现有测试文件与用例名 | 判定 | 开工前必须先补的契约用例 |
|---|---|---|---|
| `/` | `test_route_contracts.py::test_root_serves_spa_without_auth`；`test_route_table.py::test_route_table_matches_snapshot` | 有契约测试 | 无 |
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

- 现有用例大量用 `monkeypatch.setattr(app_module, ...)` 绑定 `app.py` 模块属性：`PDF2SkillsPipeline`(6 处)、`_record_task_used`(5)、`_QUOTA_COMMIT_BACKOFF_SECONDS`(5)、`get_supabase_client`(5)、`storage_object_exists`(4)、`process_pdf`(3)、`JOB_CANCEL_TIMEOUT`(3)、`upload_job_outputs`(2)、`send_aliyun_sms`(2)、`safe_log`(2)、`_release_quota`(2)、`generate_download_url`(2)、`ALIYUN_*`(8)、`_QUOTA_LEDGER_FILE`、`_QUOTA_COMMITTED_LIMIT`、`_reserve_quota`、`_fetch_skill_row`、`_persist_stopped_skill`、`_record_task_used_raw`、`_read_total_tasks_used`、`MAX_REVOKED_TOKENS`、`OUTPUT_FOLDER`、`DEV_MODE`、`ADMIN_PHONES`、`restore_jobs_from_disk`、`create_zip`、`delete_job_files`、`get_storage`、`storage.*`、`job_store.*` 等。
- 在 0b（factory + DI）落地前，先把测试里的替换点收到 `flask_app.extensions["skilldistill"]` 或 `deps` 同一入口；否则路由一搬走，测试改的是旧模块属性，会出现“用例仍绿但实际未生效”或“无谓返修”。这一步属于测试改造，按纯测试 PR（≤600 行、≤5 文件）拆。

## 3. 切片顺序

规则：每片目标净改动 ≤320 行、文件数 ≤5；表中的“净改动”按第 5 节的搬迁计法估算（不含整块原样搬运的原行），并同时给出搬运行数供评审核对。所有切片依次串行合并；每片必须能单独通过全部现有测试并保持 `test_route_table.py` 快照不变。

| 片 | 名称 | 涉及路由 | 预计搬运行数 | 预计净改动 | 预计文件数 | 依赖前置片 | 可独立合并的理由 |
|---|---|---|---:|---:|---:|---|---|
| 0a | 环境配置/路径/失败文案常量外移 | 无 | ~125（98–162、240–251、256–302、809） | ~35 | 3（`app.py`、`web/config.py`、`web/__init__.py`） | 无 | 只改导入来源，路由函数体零改动；路由表、契约测试全绿 |
| 0b | 应用工厂 + DI 骨架 | 无 | ~100（192–262 的 Flask/密钥/日志/目录与 `job_store` 初始化） | ~120 | 4（`app.py`、`web/factory.py`、`web/deps.py`、`web/__init__.py` 已存则 3） | 0a | `app = create_app()` 保持 `app_module.app` 接口；蓝图注册表与 `deps` 端口先就位，后续每片只加一个 blueprint |
| 0c | 启动恢复编排入工厂 | 无 | ~180（`restore_jobs_from_database`/`from_disk`/`_restore_on_startup` 1030–1199、调用点 1204–1213） | ~40 | 3（`app.py`、`web/factory.py`、`web/startup.py`） | 0b | 导入期 G6 从 `app.py` 移到 factory 生命周期；测试仍通过 `import app` 触发同样启动，行为不变 |
| 1a | 鉴权：会话、令牌、登出、用户状态 | `/api/auth/logout`、`/api/user/status` | ~190（41+45 + `_revoke_token`/`is_admin`/`get_user_from_token`/`_lookup_user_from_token`/`_request_user` 等） | ~45 | 3（`app.py`、`web/auth.py`、`web/routes/auth.py`） | 0b、0c | 只搬两条无 job store 写入的路由与令牌解析；`active_tokens`/`revoked_tokens` 状态归属 `web/auth.py`，测试可用 deps 替换 |
| 1b | 鉴权：验证码登录 | `/api/auth/send-code`、`/api/auth/verify-code` | ~390（92+204 + `_parse_login_phone`/`send_aliyun_sms`/`verification_codes`） | ~55 | 4（`app.py`、`web/auth.py`、`web/routes/auth.py`、`web/sms.py`） | 1a | 发码/登录只碰 `verification_codes`/`active_tokens`/`users` 表；短信发送可经 `deps.sms` 注入，离线契约可测 |
| 2a | 上传入口 | `/api/upload` | ~123（路由 120 + `allowed_file` 3） | ~45 | 2（`app.py`、`web/routes/upload.py`） | 0b、1a、1b | 路由只负责鉴权、预占、落盘、建 job、起线程；`process_pdf` 经 `deps.tasks` 注入，本片不搬后台任务 |
| 2b | 上传后台任务与失败收尾 | 无（由 `/api/upload` 触发） | ~460（`process_pdf` 275 + `_empty_skills_failure`/`_persist_failed_skill`/`_fail_job_on_empty_skills`/`_write_ownership_metadata`/`create_zip`；常量已在 0a 的 `web/config.py`） | ~65 | 3（`app.py`、`web/tasks.py`、`web/failures.py`） | 0b、2a（可独立于 2a 合，但按序串行） | 任务线程逻辑与失败落库从路由文件解耦；只搬函数体，不改 `process_pdf` 的状态机顺序 |
| 3a | 任务状态：查询与归属鉴权 | `/api/status/<job_id>` | ~350（125 + `_resolve_status_owner` 29 + `_authorize_job_status` 22 + `_authorize_job_result`/`_authorize_job_control` + `_fetch_skill_row`/`_owner_*`/`_restore_filename`/`_job_exists`/`_mask_*`/`_is_safe_key_segment`） | ~85 | 4（`app.py`、`web/ownership.py`、`web/authz.py`、`web/routes/status.py`） | 0b、1a | 先落地归属解析与 401/403/404/503 鉴权矩阵，后续 stop/delete/download/metadata/skill 共用；`_DB_DOWN_UNTIL` 与冷却常量同模块 |
| 3b | 任务状态：停止 | `/api/stop/<job_id>` | ~110（62 + `_persist_stopped_skill` 48） | ~30 | 2（`app.py`、`web/routes/stop.py`） | 3a、0b | 停止只依赖 3a 的 `authorize_job_control`、配额端口与 job store；停止/竞争用例可整片回归 |
| 3c | 任务状态：删除 | `/api/delete/<job_id>` | ~300（178 + `_delete_job_objects` 70 + `_record_storage_failure`/`_mask_error_text`/`_storage_failures_path` 等 50） | ~60 | 3（`app.py`、`web/routes/delete.py`、`web/storage_cleanup.py`） | 3a、0b | 删除链路与存储清理独立成片；失败清单写盘与 DB 行保留规则由现有 12+ 用例锁定 |
| 4 | 配额服务 | 无新增路由；服务 `/api/upload`、`/api/stop`、`/api/delete`、`process_pdf` 的调用 | ~440（305–743，含 `QuotaContentionError`/台账读写/CAS/预占/计次/归还/启动恢复） | ~70 | 4（`app.py`、`web/quota.py`、`web/deps.py`、`web/startup.py`） | 0b、0c、1a、3b | 配额实现移入 `web/quota.py` 后由 deps 暴露同一组函数；`test_quota_atomic.py` 与并发用例锁定原子性与幂等 |
| 5 | 下载 | `/download/<job_id>`、`/api/local-download/<path:filename>` | ~270（171+26 + `_download_*`/`_derived_zip_key`/`_try_storage_download`/`_path_owner`/`_authorize_local_path` 63） | ~50 | 3（`app.py`、`web/routes/download.py`、`web/paths.py`） | 0b、1a、3a | 下载链的状态门顺序由 `test_download_fallback.py`/`test_download_terminal_state.py` 锁定；两条路由互相依赖（local-download 是第二跳），同片搬完 |
| 6a | 其余：页面与只读任务接口 | `/`、`/api/jobs`、`/api/metadata/<job_id>`、`/api/skill/<job_id>/<skill_file>` | ~131（4+27+23+37） | ~35 | 2（`app.py`、`web/routes/misc.py`） | 1a、3a | 只读接口不碰配额/写入；路由表与契约用例直接验证输出体不变 |
| 6b | 其余：用户技能与精选技能 | `/api/user/skills`、`/api/featured-skills` | ~177（115+62） | ~40 | 2（`app.py`、`web/routes/user.py`） | 1a、3a | 最后搬两条读多写少的接口；完成后 `app.py` 只剩 `create_app()` 装配与 `__main__` 启动 |

拆法说明（超限时怎么再拆）：

- 若 0b 的 `deps.py` + `factory.py` 净改动超过 320 或文件数超 5：拆成 0b1（factory + 蓝图注册表，不定义端口）与 0b2（deps 端口与测试注入入口），仍是 0a 之后、1a 之前。
- 若 1b 的 `send_aliyun_sms`/`_lookup` 之外还有短信配置迁移导致文件数 >5：把 `web/sms.py` 与 `web/auth.py` 的 OTP 状态拆开，先合 1b1（send-code + sms），再合 1b2（verify-code + OTP 校验），两片共用已建 `web/auth.py`。
- 若 2b 的 `process_pdf` 与失败持久化合计净改动 >320：拆成 2b1（`process_pdf` 主流程搬入 `web/tasks.py`）与 2b2（`_persist_failed_skill`/`_fail_job_on_empty_skills`/`_empty_skills_failure` + 常量搬入 `web/failures.py`），2b2 改 import 即可。
- 若 3a 的归属/鉴权辅助函数净改动 >320：拆成 3a1（`web/ownership.py` + `web/authz.py`，无路由）与 3a2（`/api/status` 路由接入），仍排在 3b 之前。
- 若 3c 的存储清理净改动 >320：拆成 3c1（`web/storage_cleanup.py` + 失败清单，无路由）与 3c2（`/api/delete` 接入）。
- 若 4 配额迁移触及 `web/startup.py` 与 `web/deps.py` 合计 >5 文件：拆成 4a（`web/quota.py` + deps 端口）与 4b（启动恢复调用点迁回 factory），两者都必须在 5 下载之前合完。

## 4. 顺序硬约束

1. **`app.py`、`templates/index.html` 同一时间只开一条代码线。** 所有切片 PR 都改 `app.py`（至少改 composition root 的蓝图注册与 import），`templates/index.html` 的契约测试又是文本断言、无构建步骤；并行开线会产生同文件冲突、让“每片可独立回滚”失效，也容易把前端改动误判成后端搬迁的回归。涉及 `templates/index.html` 的功能 PR 与阶段 8 切片必须串行合并，不共享分支。
2. **应用工厂与依赖注入（0b）必须排在第一片之前。** 理由：
   - 第一片（1a）要把路由移出 `app.py` 注册到 blueprint；没有 `create_app()` 的蓝图注册接口，路由模块只能反向 `import app`，形成循环导入。
   - 现在 `app.py` 在导入期执行 G1–G6（尤其 G6 的 DB/磁盘恢复与配额归还）；不在第一片之前把生命周期收进 factory，后续每搬一个模块都会把导入副作用带进新模块，测试与 WSGI 启动行为会分裂。
   - 现有测试通过 `app_module` 单例注入替身；0b 提供的 `deps`/app extensions 是迁移这些 monkeypatch 点的唯一统一接缝。若先搬路由再补 DI，会要求同时改路由、测试、工厂，违反“零行为变更”的评审口径。
   - 可回滚性：0a/0b/0c 只改装配，不碰路由函数体；任何一步失败可整片 revert，已搬切片不受影响。若在切片之后才引入工厂，回滚会牵动所有已搬模块。
3. 切片之间严格串行：`1a → 1b → 2a → 2b → 3a → 3b → 3c → 4 → 5 → 6a → 6b`；纯测试补洞（第 2 节）可在对应切片开工前并行准备，但不得改运行时文件。

## 5. diff 计法（本次采用规则）

- **规模口径**：纯搬迁 PR 以 `git diff --find-renames --find-copies --find-copies-harder --stat <base>..<head>` 识别出的净改动计规模；Git 识别为 rename/copy 的整文件搬运不计入 320 行上限。对单文件内块级搬迁（Git 因 `app.py` 仍保留而不识别整文件 rename），PR 正文必须列出“搬运行数”，评审用 `git diff --color-moved=blocks` 逐块确认是原样搬运后才从规模中扣除；**无法证明为逐行原样搬运的改动一律按普通 diff 全额计入**，防止用“搬迁”名义夹带逻辑修改。
- **标签区分**：纯搬迁 PR 打 `stage8/move`（评审只看零行为变更）；包含任何行为改动的 PR 打 `stage8/change`。标签在阶段 8 期间由交付方在开 PR 时加，评审与合并前核对。
- **搬迁 PR 评审只看两件事**：① 是否零行为变更——`test_route_table.py` 快照不变、全部现有测试通过、响应状态码/JSON 字段/Header/路由 endpoint 无变化、无配置/迁移改动；② 是否夹带修复——函数体只允许改 import、从 `deps`/`current_app` 取依赖、取模块归属，不允许改条件分支、错误文案、默认值、排序、锁顺序。
- **本条不适用于夹带修复的 PR**：一旦搬迁 PR 必须顺带改行为（例如解耦时发现必须改并发顺序/错误码/查询列），不得按搬迁计法扣行，必须：拆出独立的 `fix:` PR 先行或后行；该 PR 按普通规则全额计 diff（代码 PR 硬顶文件数 ≤5、diff ≤400 行，计划按 ≤320 行）；并在 PR 正文写明行为差异与回滚方式。原有 `.github/workflows/pr-size.yml` 仍按 GitHub API 的原始 additions+deletions 做提醒，只作参考；阶段 8 是否合规以本节的净改动复核为准，PR 正文同时贴原始 diffstat 与净改动计算。
- 纯测试 / 纯文档 PR 继续按仓库规则放宽到 ≤600 行、≤5 文件，且不得夹带运行时代码。

## 6. 防回潮（不在本 PR 实现）

落地一条检查即可：在 CI 里运行 `scripts/check_app_boundary.py`（或等价 pytest 用例），以 AST 检查 `app.py`：

- 维护“剩余可留在 `app.py` 的路由 endpoint 白名单”和“顶层函数/全局变量白名单”；新增 `@app.route`、新增路由函数、或在 `app.py` 新增白名单外的顶层函数/全局赋值即失败；
- 同时检查 `app.py` 行数相对基线不得增加（切片期间允许下降；0a–0c 骨架片例外在 PR 中显式登记）；
- 报错文案直接指向新归属目录（`src/web/routes/` 或 `src/web/services/`），并禁止把已搬走的符号重新写回 `app.py`。

该检查在 0b 之后单独用 `ci:`/`test:` PR 落地；本条只定义做法，本 PR 不写脚本、不改 CI。

## 7. 第一周只做测量与骨架、不产出功能

第一周允许的产出只有三类，全部不改变用户可见行为：

1. **测量固化**：本蓝图入库；补跑并记录基线（当前 `git rev-parse`、`wc -l app.py`、`pytest` 实际结果、路由表快照），数字以命令/CI 实际输出为准，不估算。
2. **契约补洞（纯测试 PR）**：按第 2 节“开工前必须先补”清单拆成测试 PR（每 PR ≤5 文件、≤600 行、不含运行时代码）；先补 1a/1b 鉴权与 3a 状态所需分支，再补其余。测试解耦（把 `monkeypatch.setattr(app_module, ...)` 迁到 `deps`/app extensions 的替身入口）也放在这一周完成。
3. **骨架（0a / 0b / 0c）**：配置外移、factory + DI、启动恢复入工厂；不搬任何路由、不新增功能、不改 `templates/index.html`。0b 合入后先跑一次完整 CI（含 `pytest`、首页 200、冒烟测试），确认 `app_module.app` 与 `test_route_table.py` 完全一致，再开 1a。

**耦合过深时的止损写法**（触发条件：某片净改动 >320、文件数 >5、必须改测试断言才能过、或需要改路由表/响应契约）：

- 不硬搬、不加兼容开关、不改行为凑测试。立即停在该片之前，把该片标为 `blocked`，在 PR/看板写清三件事：卡住的具体全局变量/函数（带行号）、反向依赖方向、需要先拆出的前置小片。
- 用“先搬无状态部分、后搬有状态部分”的止损：只搬纯函数/只读辅助到新模块，原路由仍从 `app.py` 通过 `from ... import ...` 调用；有状态的 `job_store`/配额/鉴权状态留在原处，等 0b 的 deps 接缝完善后再搬。
- 若必须改行为才能解耦：停止搬迁 PR，另开 `fix:` PR 单独修，并在其后重新从新基线切搬迁分支；不得在 `stage8/move` PR 里夹带修复。
- 每片在独立分支上完成，失败可整片 revert；若同一时间有 `templates/index.html` 需求，先冻结拆分队列，处理完那条线再继续，不同时修改两个入口文件。

## 8. 不做清单

- 不重写框架：不改 Flask、不改 WSGI/启动方式、不引入新 Web 框架或构建步骤。
- 不一次性大爆炸：不在一个 PR 里搬完全部路由，不做“先删 `app.py` 再重建”的重写式拆分。
- 不按行数机械切：不按“每 300 行一个文件”切分；切片边界按第 3 节的纵向职责与依赖归属，允许某片行数少、某片行数多但不能跨职责。
- 不在搬迁 PR 夹带修复：发现 bug、竞态、文案、默认值、查询列问题，一律另开 `fix:` PR；`stage8/move` PR 只做原样搬迁与接线。
- 附加边界：不改 `templates/index.html`、不改 API.md 契约、不改 `skills2app/`、不改数据库迁移、不调整 LLM/解析逻辑；如切片中发现必须调整，先回到第 7 节止损流程。
