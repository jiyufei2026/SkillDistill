# PDF2Skills (沥金) API 接口文档

> Base URL: `http://{host}:5000`
> 所有请求/响应均使用 JSON 格式，编码 UTF-8。

---

## 目录

1. [认证接口](#1-认证接口)
   - [发送验证码](#11-发送验证码)
   - [验证码登录/注册](#12-验证码登录注册)
   - [退出登录](#13-退出登录)
2. [用户接口](#2-用户接口)
   - [获取用户状态](#21-获取用户状态)
   - [获取用户技能列表](#22-获取用户技能列表)
3. [文件处理接口](#3-文件处理接口)
   - [上传文件](#31-上传文件)
   - [查询任务进度](#32-查询任务进度)
   - [停止任务](#33-停止任务)
   - [删除任务](#34-删除任务)
   - [列出当前用户任务](#35-列出当前用户任务)
4. [结果获取接口](#4-结果获取接口)
   - [下载 Skills ZIP](#41-下载-skills-zip)
   - [获取任务元数据](#42-获取任务元数据)
   - [获取技能文件内容](#43-获取技能文件内容)
   - [获取精选技能](#44-获取精选技能)
   - [本地文件下载](#45-本地文件下载本地存储模式)
5. [通用说明](#5-通用说明)
   - [认证方式](#51-认证方式)
   - [错误码](#52-错误码)
   - [管理员账号](#53-管理员账号)
   - [开发模式](#54-开发模式)
6. [页面入口](#6-页面入口)
   - [首页](#61-首页)

---

## 1. 认证接口

### 1.1 发送验证码

向手机号发送短信验证码。开发模式下直接返回固定验证码。

**请求**

```
POST /api/auth/send-code
Content-Type: application/json
```

```json
{
  "phone": "13800138000"
}
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| phone | string | 是 | 手机号，11 位中国大陆号码，可带 `+86` 前缀；含其它字符（如 `+abcdef`）一律视为格式无效 |

**响应 — 成功**

```json
{
  "success": true,
  "message": "Verification code sent via Aliyun SMS",
  "expires_in": 300,
  "dev_mode": false
}
```

**响应 — 开发模式**

```json
{
  "success": true,
  "message": "Verification code sent (Dev Mode)",
  "dev_code": "123456",
  "dev_mode": true
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| dev_code | string | 仅开发模式返回，固定验证码 `123456` |
| expires_in | number | 验证码有效期（秒），仅生产模式返回 |

**错误响应**

| HTTP 状态码 | 场景 | 示例 |
|-------------|------|------|
| 400 | 手机号为空，或请求体缺失/不是 JSON 对象 | `{"error": "Phone number is required"}` |
| 400 | 手机号格式无效（非 11 位大陆号、伪 `+` 前缀、含其它字符） | `{"error": "Please enter a valid 11-digit mobile number"}` |
| 429 | 触发频控（冷却/单号/单 IP 超限） | `{"error": "Verification code already sent. Please wait before requesting again.", "retry_after": 60}` |
| 500 | 短信服务未配置 | `{"error": "Aliyun SMS service not configured"}` |
| 500 | 短信发送失败 | `{"error": "SMS sending failed"}` |
| 500 | 服务端未预期异常 | `{"error": "Failed to send verification code. Please try again later."}` |

> 500 响应一律返回固定文案，不回显异常文本或堆栈；详细原因只写服务端日志。
> 只有通过格式校验的号码才会进入频控计数与短信发送流程。

**频控（R19）**

以下限制均在调用短信服务**之前**校验；被拒绝的请求不会发送短信，也不会占用计数。

| 限制 | 默认值 | 环境变量 |
|------|--------|----------|
| 同一手机号冷却时间 | 60 秒 | `SEND_CODE_COOLDOWN_SECONDS` |
| 单号窗口内次数上限 | 5 次 | `SEND_CODE_PHONE_LIMIT` |
| 单 IP 窗口内次数上限 | 20 次 | `SEND_CODE_IP_LIMIT` |
| 计数窗口长度 | 3600 秒（1 小时） | `SEND_CODE_WINDOW_SECONDS` |

超限时返回 `429`，响应体含 `error` 与 `retry_after`（秒），响应头同时带 `Retry-After: <秒>`：

```json
{
  "error": "Too many verification code requests for this phone number.",
  "retry_after": 3286
}
```

| 场景 | error 文案 |
|------|-----------|
| 同号冷却期未过 | `Verification code already sent. Please wait before requesting again.` |
| 单号窗口超限 | `Too many verification code requests for this phone number.` |
| 单 IP 窗口超限 | `Too many verification code requests from this IP address.` |

> 计数器保存在单进程内存中（`src/rate_limit.py`），多 worker 之间不共享，**服务重启即清零**；不写入数据库。

---

### 1.2 验证码登录/注册

验证短信验证码，登录或自动注册用户。新用户默认 10 个免费任务。

**请求**

```
POST /api/auth/verify-code
Content-Type: application/json
```

```json
{
  "phone": "13800138000",
  "token": "123456"
}
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| phone | string | 是 | 手机号（同发送验证码格式：11 位大陆号，可带 `+86` 前缀） |
| token | string | 是 | 短信验证码（开发模式固定 `123456`） |

**响应 — 成功**

```json
{
  "success": true,
  "token": "dev_token_dev_user_+86_13800138000",
  "user": {
    "id": "dev_user_+86_13800138000",
    "phone": "+8613800138000",
    "remaining_tasks": 10,
    "total_tasks_used": 0
  },
  "dev_mode": true
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| token | string | 认证令牌，后续请求通过 `Authorization: Bearer <token>` 携带 |
| user.id | string | 用户唯一 ID |
| user.phone | string | 手机号（含国际区号） |
| user.remaining_tasks | number | 剩余任务数。管理员返回 `-1`（表示无限） |
| user.total_tasks_used | number | 已使用任务数 |

**错误响应**

| HTTP 状态码 | code 字段 | 场景 |
|-------------|-----------|------|
| 400 | — | 手机号或验证码为空，或请求体缺失/不是 JSON 对象 |
| 400 | — | 手机号格式无效（与 send-code 同一套校验） |
| 401 | `INVALID_TOKEN` | 开发模式下验证码错误 |
| 404 | `NOT_FOUND` | 该手机号未发送过验证码 |
| 401 | `EXPIRED` | 验证码已过期 |
| 401 | `TOO_MANY_ATTEMPTS` | 验证码尝试次数过多（≥3次） |
| 401 | `INVALID_CODE` | 验证码错误（含 `attempts_left` 字段） |
| 500 | `SERVER_ERROR` | 服务器内部错误，固定文案 `{"error": "验证失败，请稍后重试", "code": "SERVER_ERROR"}`，不回显异常文本 |

---

### 1.3 退出登录

使当前 token 失效。登出后该 token 立即进入服务端撤销名单，再访问任何受保护接口均返回 `401`；
DEV 模式的 `dev_token_*` 同样会被真正撤销（不只是清理内存缓存）。该接口不读取请求体。

无法解析出用户的 token（伪造 / 已失效）仍返回成功（幂等，不泄露信息），但不会写入撤销名单。

> 撤销名单是**进程内存**状态：重启即清空，最多保留 8192 条（超出按 FIFO 淘汰最旧条目）。
> 因此 `logout` 的语义是「让当前 token 在当前进程内失效」，不是持久黑名单。

**请求**

```
POST /api/auth/logout
Authorization: Bearer <token>
```

**响应 — 成功**

```json
{
  "success": true,
  "message": "Logged out successfully"
}
```

**错误响应**

| HTTP 状态码 | 场景 |
|-------------|------|
| 400 | 未提供 token（`{"error": "No token provided"}`） |
| 500 | 服务端未预期异常，固定文案 `{"error": "Logout failed. Please try again later."}` |

---

## 2. 用户接口

### 2.1 获取用户状态

查询当前用户的配额和使用情况。

**请求**

```
GET /api/user/status
Authorization: Bearer <token>
```

**响应 — 成功**

```json
{
  "success": true,
  "user": {
    "id": "dev_user_+86_13800138000",
    "phone": "+8613800138000",
    "remaining_tasks": 9,
    "total_tasks_used": 1
  }
}
```

> `remaining_tasks` 为 `-1` 表示管理员账号，配额无限。
> 值取自数据库当前余额：处理中的任务已预占配额，因此会先体现为已扣除，任务失败 / 停止 / 删除后归还。

**错误响应**

| HTTP 状态码 | 场景 |
|-------------|------|
| 400 | 未提供 token |
| 401 | token 无效或已过期 |

---

### 2.2 获取用户技能列表

获取用户所有已处理和正在处理的任务/技能列表。

**请求**

```
GET /api/user/skills
Authorization: Bearer <token>
```

**响应 — 成功**

```json
{
  "success": true,
  "skills": [
    {
      "id": 1,
      "job_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
      "user_id": "dev_user_+86_13800138000",
      "pdf_name": "test.pdf",
      "skills_count": 8,
      "status": "completed",
      "skills_data": "{\"skills\": [...]}",
      "zip_storage_key": "users/xxx/jobs/xxx/output.zip",
      "metadata_storage_key": "users/xxx/jobs/xxx/metadata.json",
      "original_file_storage_key": "users/xxx/jobs/xxx/original.pdf",
      "created_at": "2024-01-01T00:00:00Z"
    },
    {
      "job_id": "b2c3d4e5-f6a7-8901-bcde-f12345678901",
      "pdf_name": "processing.pdf",
      "skills_count": 0,
      "status": "processing",
      "progress": 45,
      "current_step": "Generating skill 3/8...",
      "created_at": "2024-01-02T00:00:00Z"
    }
  ]
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| skills[].id | number | 数据库记录 ID（仅已入库的记录有） |
| skills[].job_id | string | 任务唯一 ID |
| skills[].pdf_name | string | 原始文件名 |
| skills[].skills_count | number | 生成的技能数量 |
| skills[].status | string | 任务状态：`completed` / `processing` / `failed` / `stopped` |
| skills[].skills_data | string | JSON 字符串，包含技能详情（name/description 等） |
| skills[].progress | number | 处理进度百分比（仅 processing 状态） |
| skills[].current_step | string | 当前处理步骤描述（仅 processing 状态） |

> 终态会落库：`stopped` 与 `failed` 各自在 `user_skills` 里留一行，刷新或服务重启后
> 仍出现在列表中，不会「凭空消失」。`failed` 行的 `skills_data` 里带失败归因
> `{"failure_reason": "...", "failure_message": "..."}`；`failure_reason` 的取值与
> 3.2 的 `reason` 一致。失败行没有任何产物，`download_url` 不会出现（见 4.1）。

**错误响应**

| HTTP 状态码 | 场景 |
|-------------|------|
| 400 | 未提供 token |
| 401 | token 无效 |

---

## 3. 文件处理接口

### 3.1 上传文件

上传 PDF 文件，自动开始后台处理。每次上传消耗 1 个任务配额（管理员不受限）。EPUB 暂不支持，上传 `.epub` 会在入口直接返回 400，不创建任务、不消耗配额。

> 配额语义（阶段 5 起）：上传时**预占** 1 次（存储层条件更新 `remaining_tasks > 0` 原子扣减，
> 不只依赖 token 里的余额），任务成功终态才累加 `total_tasks_used`；任务**失败 / 停止 / 删除**
> 会归还预占，因此"成功才计费、失败不计费"不变。并发上传同一账号不会超发：余额为 `K` 时
> 最多 `K` 个上传被放行，其余返回 403。预占会落台账（`data/quota_reservations.json`），
> 进程重启时对残留的在途预占逐个归还，不会出现"扣了不还"。
>
> 结果为空也算失败：流水线最终生成 **0 个技能**时任务置 `failed`（见 3.2「0 技能」），
> 不生成 ZIP、不上传对象存储，写一行 `status=failed` 的 `user_skills` 记录（列表可见、
> 但不可下载），并按失败归还预占配额。

**请求**

```
POST /api/upload
Authorization: Bearer <token>
Content-Type: multipart/form-data
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| file | File | 是 | PDF 文件，最大 100MB。EPUB 暂不支持（返回 400） |
| language | string | 否 | 输出语言，默认 `en`。可选 `en` / `ch` |

**响应 — 成功**

```json
{
  "job_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "status": "queued",
  "message": "File uploaded successfully. Processing started.",
  "remaining_tasks": 9
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| job_id | string | 任务 ID，用于后续查询进度、下载结果 |
| status | string | 初始状态为 `queued` |
| remaining_tasks | number | 预占后的剩余任务数。`-1` 表示管理员无限配额 |

**错误响应**

| HTTP 状态码 | 场景 |
|-------------|------|
| 401 | 未认证（token 缺失或无效） |
| 403 | 配额已用完 |
| 400 | 未提供文件 / 文件格式不支持（EPUB 暂不支持，仅接受 PDF） |
| 503 | 配额结算争抢过密，可稍后重试（余额未必为 0，与 403 区分） |
| 500 | 服务器错误 |

**典型调用流程**

```
1. POST /api/upload        → 获得 job_id
2. GET  /api/status/<id>   → 轮询进度（建议间隔 3-5 秒）
3. GET  /download/<id>     → 完成后下载 ZIP
```

---

### 3.2 查询任务进度

查询任务处理状态和进度。支持服务重启后的任务恢复。
需要登录，且只能查询自己的任务（管理员不受归属限制）。他人任务与不存在的任务返回
完全相同的响应，不泄露任务是否存在。

**请求**

```
GET /api/status/<job_id>
Authorization: Bearer <token>
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| job_id | string | 是 | 路径参数，上传时返回的任务 ID |

**响应 — 处理中**

```json
{
  "job_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "status": "processing",
  "progress": 50,
  "current_step": "Analyzing semantic density...",
  "filename": "test.pdf"
}
```

**响应 — 已完成**

```json
{
  "job_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "status": "completed",
  "progress": 100,
  "current_step": "Completed",
  "filename": "test.pdf",
  "download_url": "/download/a1b2c3d4-e5f6-7890-abcd-ef1234567890"
}
```

**响应 — 失败**

```json
{
  "job_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "status": "failed",
  "progress": 80,
  "current_step": "未生成任何技能",
  "filename": "scanned.pdf",
  "error": "文档几乎没有可提取的文本（疑似扫描版或没有文本层），未生成任何技能。请上传带文字层的 PDF，或先对扫描件做 OCR。",
  "reason": "no_text_layer"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| status | string | `queued` / `processing` / `completed` / `failed` / `stopped` |
| progress | number | 进度百分比 0-100 |
| current_step | string | 当前步骤文字描述 |
| filename | string | 文件名（已经过安全字符过滤） |
| original_filename | string | 上传时的原始文件名，仅内存任务记录分支返回 |
| total_skills | number | 技能总数，仅「重启后从产物目录恢复」分支返回；内存记录分支不带该字段 |
| download_url | string | 仅 completed 状态返回，下载路径 |
| error | string | 仅 failed 状态返回，面向用户的失败说明（中文可读文案，不含 traceback、堆栈或内部路径）；无具体归因时为通用摘要 `Processing failed. Please try again or contact support.` |
| reason | string | 仅 failed 状态返回，机器可读原因，见下表；异常终止统一为 `processing_error` |

| reason | 含义 | 对应 `error` 文案 |
|--------|------|------------------|
| `no_text_layer` | 文本层几乎为空（提取到的有效字符不足阈值），扫描版最常见的形态 | 文档几乎没有可提取的文本（疑似扫描版或没有文本层），未生成任何技能。请上传带文字层的 PDF，或先对扫描件做 OCR。 |
| `garbled_text` | 有文本层但乱码（字体缺 Unicode 映射等），清洗后没有可读内容 | 文档的文本层编码异常（字体缺少 Unicode 映射），提取到的内容以乱码为主，未生成任何技能。建议换一份带完整文字层的 PDF，或先做 OCR。 |
| `unstructured_text` | 有足量文本，但没能识别出章节结构（如文本层只剩目录/零散标题） | 文档可以提取到文本，但未能识别出章节结构（例如文本层只剩目录或零散标题），未生成任何技能。 |
| `no_skills` | 能提取到文本，但生成阶段没有产出任何技能 | 文档可以提取到文本，但生成阶段没有产出任何技能，请确认文档内容后重试。 |
| `no_content` | 兜底：提取阶段没有给出归因（历史结果或解析异常），只按章节数分类 | 未能从文档中提取到可用的文本或章节（可能是扫描版、无文本层，或章节结构无法识别），未生成任何技能。 |
| `processing_error` | 处理过程中抛出未预期异常（流水线内部错误等），没有更具体的归因 | `Processing failed. Please try again or contact support.` |

**「0 技能」判定**

判定点在流水线出结果之后、写库/打包/上传之前：最终技能数为 0 时任务直接进入 `failed`，
因此这类任务**不会**产生任何"看起来成功"的痕迹：

- 不生成 `skills_output.zip`，`download_url` 不返回；`/download/<job_id>` 返回 400；
- 不上传对象存储，但会写一行 `status=failed` 的 `user_skills`（带 `failure_reason`）：
  用户技能列表里能看到这条任务，但拿不到任何产物；
- 按失败路径归还上传时预占的配额，`total_tasks_used` 不增加。

通用异常（非 0 技能）的失败同样落一行 `status=failed`，`failure_reason` 为
`processing_error`，配额同样归还。

不同原因的具体文案可能调整，但 `status` 与 `reason` 的语义保持稳定；客户端应按 `status`
判断成败，`error` 仅用于展示。

**错误响应**

| HTTP 状态码 | 场景 |
|-------------|------|
| 401 | 未登录或 token 无效 |
| 404 | 任务不存在，或任务不属于当前用户且当前用户不是管理员（两种情况响应一致，不泄露任务是否存在） |
| 503 | 存储/数据库暂不可用：此时归属无法判定，按 fail-closed 处理，不放行也不伪装成 404 |

**进度阶段参考**

| progress | 阶段 | current_step 示例 |
|----------|------|-------------------|
| 0-20 | 文本提取 | `Extracting text from PDF...` |
| 20-50 | 语义密度分析 | `Analyzing semantic density...` |
| 50-70 | 知识融合 | `Fusing knowledge...` |
| 70-90 | 技能生成 | `Generating skill 3/8...` |
| 90-100 | 保存结果 | `Saving results...` |

---

### 3.3 停止任务

停止正在处理的任务。仅 `queued` 和 `processing` 状态的任务可以停止。
需要登录，且只能停止自己的任务（管理员不受归属限制）。

**请求**

```
POST /api/stop/<job_id>
Authorization: Bearer <token>
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| job_id | string | 是 | 路径参数，任务 ID |

**响应 — 成功**

```json
{
  "success": true,
  "job_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
}
```

**错误响应**

| HTTP 状态码 | 场景 |
|-------------|------|
| 401 | 未登录或 token 无效 |
| 404 | 任务不存在，或任务不属于当前用户且当前用户不是管理员（两种情况响应一致，不泄露任务是否存在） |
| 400 | 任务状态不允许停止（已完成/已停止等） |

停止为协作式取消：接口返回后任务状态保持 `stopped`，工作线程不会再把状态改回 `completed`。

---

### 3.4 删除任务

删除任务及其所有关联文件（本地文件、S3 对象存储、数据库记录）。
如果任务正在处理中，会先置取消标记、等待工作线程退出（默认最多 5 秒，可用
`JOB_CANCEL_TIMEOUT_SECONDS` 调整），再清理文件与任务记录。删除后该 `job_id`
会留下进程内墓碑，`/api/status` 不会根据残留文件把任务恢复回来。
需要登录，且只能删除自己的任务（管理员不受归属限制）。

**请求**

```
DELETE /api/delete/<job_id>
Authorization: Bearer <token>
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| job_id | string | 是 | 路径参数，任务 ID |

**响应 — 成功**

```json
{
  "job_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "message": "Job deleted successfully"
}
```

**删除语义（重要）**

- 返回 200 且 `message=Job deleted successfully` 只代表**内存任务记录已移除**，
  不代表对象存储与 `user_skills` 行一定清干净。自动重试目前不存在。
- **对象删除失败**时仍返回 200，但响应体改为：

  ```json
  {
    "job_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
    "message": "Job deleted, but some storage objects could not be removed",
    "objects_remaining": 2
  }
  ```

  不再复用 `Job deleted successfully`。`objects_remaining` 是**失败计数**：失败的
  key 条数 + 失败的前缀数（一个前缀无论其下多少对象失败只计 1）。
  **DB 可达且该任务在 `user_skills` 有行时**，行保留并置 `status=stopped`
  （`skills_count` / `skills_data` 清零，存储 key 故意保留，供按 key 重试）：
  - `/api/user/skills` 仍能列出该任务（`status=stopped`），不会凭空消失；
  - `GET /download/<job_id>` 对该任务的判定按 **§4.1 状态门口径**（`stopped` → 410），
    本文不重复定义。
  - **DB 不可达或查不到行时不做任何行更新**：仍返回上面的 200 部分成功，行停在原
    状态（通常是 `completed`），`/download` 门照旧放行，见下文「已知残余」。
- 对象删除失败会追加到 `LOCAL_DATA_DIR/storage_gc_failures.jsonl`（默认在
  `data/` 下），每行一个 JSON：`{"ts","backend","op","target","job_id","error"}`，
  其中 `target`/`error` 里的 user 段已脱敏。
- S3 后端在没有 list 能力时，「按前缀删除」只覆盖布局里的固定文件名
  （`output.zip` / `metadata.json` / `index.md`），无法清理其它未知对象。
- **已知残余（行改终态失败）**：DB 可达且有行、但更新 `status=stopped` 本身失败时
  接口返回 500，见下表；此时 `user_skills` 行仍是 `completed`、存储 key 也在，
  `/download` 仍可能返回 200。
- **已知残余（DB 查询失败）**：DB 不可达或 `select` 抛错时（`app.py:1979-1993`），
  上面的行更新整段被跳过，行停在原状态（通常 `completed`）；若对象也没删净，接口
  返回 **200 部分成功**（`message` + `objects_remaining`），行仍 `completed`，
  `/download` 状态门照旧放行并可能签发 `download_url`。与上一条 500 并列，同属
  待后续 PR 封闭的墓碑缺口。
- 进程内删除墓碑只挡 `/api/status` 的孤儿恢复，挡不住下载门；上面两条残余的彻底
  封闭待后续 PR。

**错误响应**

| HTTP 状态码 | 场景 |
|-------------|------|
| 401 | 未登录或 token 无效 |
| 404 | 任务不存在且无残留文件；或任务不属于当前用户且当前用户不是管理员（两种情况响应一致，不泄露任务是否存在） |
| 500 | 对象删除失败且 `user_skills` 行未能改成 `stopped` 终态：内存记录已清，但任务仍可能被下载，删除不能算成功（响应带 `objects_remaining`） |

**500 响应体**

```json
{
  "error": "Deletion incomplete: storage objects remain and the task record could not be marked non-downloadable",
  "job_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "objects_remaining": 2
}
```

错误信息的键是 `error`（不是 `message`），文本含 `Deletion incomplete`。

---

### 3.5 列出当前用户任务

调试视图：列出**当前用户**在**本进程内存**中的任务。只返回白名单字段，token、手机号等
敏感信息永不出接口。

**请求**

```
GET /api/jobs
Authorization: Bearer <token>
```

**响应 — 成功**

返回**裸数组**（没有 `success` 包装），无任务时为 `[]`。

```json
[
  {
    "job_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
    "status": "processing",
    "filename": "test.pdf",
    "progress": 50,
    "current_step": "Analyzing semantic density...",
    "uploaded_at": "2024-01-01T00:00:00"
  }
]
```

| 字段 | 类型 | 说明 |
|------|------|------|
| job_id | string | 任务 ID |
| status | string | `queued` / `processing` / `completed` / `failed` / `stopped` |
| filename | string | 文件名 |
| progress | number | 进度百分比 0-100 |
| current_step | string | 当前步骤描述 |
| uploaded_at | string | 上传时间（ISO 8601，服务端本地时间） |
| total_skills | number | 技能总数，仅 completed 任务存在 |
| download_url | string | 仅 completed 任务存在 |

> **字段是白名单**：上表之外的字段（含 `user_id`、`should_stop`、`language`、
> `original_s3_key` 等内部字段）一律不返回。
>
> **归属隔离**：只列本人任务；没有归属信息的历史任务（legacy）不对任何用户列出。
> 管理员在这里**没有**越权查看他人任务的例外——想看他人任务请查数据库。
>
> **只看内存**：数据源是进程内任务表，服务重启后尚未被 `/api/status` 恢复的任务
> 不在此列表中；落库的终态记录请用 2.2 `/api/user/skills`。顺序即任务表的插入顺序，
> 无分页与筛选参数。

**错误响应**

| HTTP 状态码 | 场景 | 响应体 |
|-------------|------|--------|
| 401 | 缺少 token | `{"error": "Authentication required"}` |
| 401 | token 无效、已过期或已登出 | `{"error": "Invalid token"}` |

---

## 4. 结果获取接口

### 4.1 下载 Skills ZIP

下载任务生成的 Skills ZIP 包。优先返回 S3 签名 URL，回退到本地文件直接下载。

**请求**

```
GET /download/<job_id>
Authorization: Bearer <token>
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| job_id | string | 是 | 路径参数，任务 ID |

仅任务归属者本人或管理员可下载。

**响应 — S3 签名 URL 模式**

```json
{
  "download_url": "https://s3.xxx.com/...?X-Amz-Expires=3600&...",
  "filename": "test_skills.zip"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| download_url | string | S3 预签名下载链接，有效期 1 小时 |
| filename | string | 建议保存的文件名 |

> **注意**：获得签名 URL 后需自行发起 GET 请求下载文件内容，该 URL 可直接在浏览器打开。
>
> 本地存储模式下 `download_url` 是站内路径 `/api/local-download/<path>`，请求时**必须**带上同一 `Authorization` 头；S3 预签名 URL 则不要带。该路由的字段与错误码见 4.5。
>
> **解析顺序固定**（服务端按下述顺序执行，每层命中都记日志 `[Download] hit=db|s3|local|none`）：
>
> 1. **DB 查询**：按 `job_id` 读 `user_skills` 的 `status`、`zip_storage_key`、`pdf_name`、`user_id`。DB 行存在时 `status` 是终态权威；同一 `job_id` 出现多行时 `stopped` 优先。
> 2. **状态门**：只有 `completed` 才允许继续访问存储，口径见下表。
> 3. **DB 记录 `zip_storage_key`** → **推导 key `skills/{user_id}/{job_id}/output.zip`** → **本地热文件** → 404。对象存在性探测不可用（S3 后端无法 head/确认）时，先尝试热文件，最后才返回未经验证的签名地址（该情形记 `hit=db verified=0`）。DB 记录里的 `user_id` 或 `zip_storage_key` 的 user 前缀与本次鉴权归属不一致时，该 key 会被丢弃并改用调用者自己的前缀推导（管理员除外，按 DB 记录原样取，用于运维导出），日志记 `[Download] owner_mismatch`，其中的用户标识与存储 key 均已脱敏。
>
> 状态门口径：
>
> | 终态来源 | 结果 |
> |----------|------|
> | DB 行 `status=completed` | 放行，进入第 3 步 |
> | DB 行或内存记录任一侧为 `stopped` | `410 {"error":"Job was stopped"}`，不访问任何存储 |
> | DB 行 `status` 非 `completed`（如 `processing`） | `400 {"error":"Processing not completed"}`，内存里的 `completed` 不足以放行 |
> | DB 无该 `job_id` 的记录 | 退回内存记录的状态：仅 `completed` 放行，其余按未完成 400 |
> | DB 查询异常 | `503 {"error":"Storage state unavailable"}`，不降级到内存状态或热文件 |
>
> **503 的适用边界**：DB 查询发生在鉴权之后，503 只覆盖**已通过鉴权**的请求（内存记录自带归属，或当前用户是管理员）。数据库不可用时，归属只能靠 DB 解析的请求会更早被拦下：任务有可观测痕迹时 403、无痕迹时 404，都到不了 503。因此「DB 不可用一律 503」不成立。

**响应 — 本地文件模式**

```
Content-Type: application/zip
Content-Disposition: attachment; filename="test_skills.zip"
```

直接返回 ZIP 文件二进制流。

**错误响应**

| HTTP 状态码 | 场景 |
|-------------|------|
| 401 | 缺少 token / token 无效 |
| 403 | 任务存在但不属于当前用户（或归属无法解析），且当前用户不是管理员 |
| 404 | 任务不存在（无 DB 记录且无任何产物）/ 输出文件不存在 |
| 400 | 状态门未通过：DB 行或内存记录非 `completed`（如 `processing`、`failed`），`stopped` 见 410 |
| 410 | 任务已停止（DB 行或内存记录任一侧为 `stopped`），终态不再提供下载 |
| 503 | 已通过鉴权的请求遇到 DB 查询异常，无法判定终态；不降级放行 |

---

### 4.2 获取任务元数据

获取已完成任务的元数据（技能总数、来源文件等）。

**请求**

```
GET /api/metadata/<job_id>
Authorization: Bearer <token>
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| job_id | string | 是 | 路径参数，任务 ID |

仅任务归属者本人或管理员可读取。

**响应 — 成功**

```json
{
  "source": "test.pdf",
  "total_skills": 8,
  "generated_at": "2024-01-01T12:00:00",
  "language": "en"
}
```

**错误响应**

| HTTP 状态码 | 场景 |
|-------------|------|
| 401 | 缺少 token / token 无效 |
| 403 | 任务存在但不属于当前用户，且当前用户不是管理员 |
| 404 | 任务不存在（无 DB 记录且无产物）/ 元数据文件不存在 |
| 400 | 任务未完成 |

---

### 4.3 获取技能文件内容

读取指定任务下某个技能目录的 SKILL.md 内容。

**请求**

```
GET /api/skill/<job_id>/<skill_file>
Authorization: Bearer <token>
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| job_id | string | 是 | 路径参数，任务 ID |
| skill_file | string | 是 | 路径参数，技能目录名（如 `skill-name`），自动读取其中的 `SKILL.md` |

仅任务归属者本人或管理员可读取。

**响应 — 成功**

```
Content-Type: text/plain; charset=utf-8
```

返回 SKILL.md 的原始 Markdown 文本。

**示例**

```
GET /api/skill/a1b2c3d4.../my-skill-name
→ 返回 /output/a1b2c3d4.../my-skill-name/SKILL.md 的内容
```

**错误响应**

| HTTP 状态码 | 场景 |
|-------------|------|
| 401 | 缺少 token / token 无效 |
| 403 | 任务存在但不属于当前用户，且当前用户不是管理员 |
| 400 | 非法路径（目录穿越） |
| 404 | 任务不存在 / 技能目录或 SKILL.md 不存在 |

---

### 4.4 获取精选技能

获取首页展示的精选技能列表。已登录用户优先返回自己的技能，未登录用户返回任意可用技能。

**请求**

```
GET /api/featured-skills?limit=6
Authorization: Bearer <token>   (可选)
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| limit | number | 否 | 返回数量上限，默认 6 |

**响应 — 成功**

```json
{
  "success": true,
  "skills": [
    {
      "skill_id": "project-management",
      "name": "项目管理",
      "description": "掌握项目管理核心方法论",
      "source": "PMBOK Guide.pdf"
    }
  ]
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| skill_id | string | 技能唯一标识 |
| name | string | 技能名称 |
| description | string | 技能描述 |
| source | string | 来源文件名 |

---

### 4.5 本地文件下载（本地存储模式）

`USE_LOCAL_STORAGE=true` 时，4.1 返回的 `download_url` 指向站内路径
`/api/local-download/<path>`，由本接口吐出文件流。请求**必须**带同一
`Authorization` 头——这一点与 S3 预签名 URL 相反（预签名 URL 不要带）。

**请求**

```
GET /api/local-download/<path:filename>
Authorization: Bearer <token>
```

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| filename | string | 是 | 路径参数，即存储 key：`<skills\|uploads>/<user_id>/<job_id>/<file>` |

存储根目录为 `LOCAL_DATA_DIR/storage`（未设置时退回 `data/storage`）。

**鉴权与路径校验**

- 归属按 key 里的 `user_id` 段判定：非本人且非管理员一律 `403`，
  **不区分「文件不存在」与「无权访问」**，避免用本接口探测他人文件。
- 路径先归一化再取段：空段、`.`、`..`、反斜杠、以 `/` 开头，或归一化后与原路径
  不一致时一律拒绝（`%2e%2e` 解码后同样命中）。
- 解析后的真实路径必须仍落在存储根目录内，越界返回 `403 Invalid file path`（管理员
  不受归属限制，但同样受这条越界检查约束）。

**响应 — 成功**

直接返回文件二进制流：

```
Content-Type: application/zip          # .zip 文件显式指定；其它后缀由 Flask 按扩展名推断
Content-Disposition: attachment; filename="<basename>"
```

**错误响应**

| HTTP 状态码 | 场景 | 响应体 |
|-------------|------|--------|
| 401 | 缺少 token | `{"error": "Authentication required"}` |
| 401 | token 无效、已过期或已登出 | `{"error": "Invalid token"}` |
| 403 | 路径不属于当前用户、或路径段不可解析（无法取出合法 `user_id`） | `{"error": "You do not have access to this file"}` |
| 403 | 归一化后跳出了存储根目录 | `{"error": "Invalid file path"}` |
| 404 | 存储中没有该文件 | `{"error": "File not found: <filename>"}` |

> S3 后端下本接口不参与下载链：`download_url` 直接是预签名地址，不需要走这里。

---

## 5. 通用说明

### 5.1 认证方式

除明确标注"无需认证"的接口外，所有需要认证的接口均通过 HTTP Header 携带 token：

```
Authorization: Bearer <token>
```

token 在调用 `/api/auth/verify-code` 登录成功后获取。

**认证失败响应**（按路由分别定义，不是全局统一文案）：

| 场景 | 路由 | 响应 |
|------|------|------|
| 缺少 token | `/api/user/status`、`/api/user/skills`、`/api/auth/logout` | `400 {"error": "No token provided"}` |
| 缺少 token | `/api/upload`、`/api/status/<job_id>`、`/api/stop/<job_id>`、`/api/delete/<job_id>`、`/download/<job_id>`、`/api/local-download/<path>`、`/api/jobs`、`/api/metadata/<job_id>`、`/api/skill/<job_id>/<skill_file>` | `401 {"error": "Authentication required"}` |
| token 无效、已过期或已登出 | 上述全部受保护路由 | `401 {"error": "Invalid token"}` |

> 例外：`/api/auth/logout` 对无法解析的 token 仍返回 `200`（幂等，不泄露信息），见 1.3。
>
> 已通过 `/api/auth/logout` 撤销的 token（含 DEV 模式的 `dev_token_*`）一律按 `401` 处理。

---

### 5.2 错误码

所有错误响应均包含 `error` 字段（字符串），部分认证接口额外包含 `code` 字段用于程序化处理：

| code 值 | 含义 |
|---------|------|
| `INVALID_TOKEN` | 验证码错误（开发模式） |
| `NOT_FOUND` | 未找到验证请求 |
| `EXPIRED` | 验证码已过期 |
| `TOO_MANY_ATTEMPTS` | 验证码尝试次数过多 |
| `INVALID_CODE` | 验证码错误（含 `attempts_left`） |
| `SERVER_ERROR` | 服务器内部错误 |

---

### 5.3 管理员账号

管理员账号拥有无限任务配额，`remaining_tasks` 返回 `-1`。管理员上传不消耗配额。

管理员由环境变量 `ADMIN_PHONES`（逗号分隔的完整手机号，如 `13800138000,13900139000`）显式配置；未配置时没有管理员。

---

### 5.4 开发模式

`DEV_MODE` 默认 `false`（未显式设置即生产模式）。环境变量 `DEV_MODE=true` 时进入开发模式：

- 验证码固定为 `123456`，发送验证码接口直接在响应中返回
- 不依赖阿里云短信服务
- token 格式为 `dev_token_dev_user__86<phone>`，非 JWT
- 该 token 仅在 `DEV_MODE=true` 时被接受，其它环境一律返回 401；即使在开发模式，后缀也必须能还原出合法手机号（空后缀、乱码同样拒绝）

生产模式（`DEV_MODE=false`，默认）：

- 通过阿里云短信发送真实验证码
- 验证码有效期 300 秒，最多尝试 3 次
- token 格式为 `token_<user_id>_<random_hex>`

---

## 6. 页面入口

### 6.1 首页

单页应用入口，无需认证。上传、进度轮询、技能预览与下载都在这一页完成（原生 JS，无构建步骤）。

**请求**

```
GET /
```

**响应 — 成功**

```
Content-Type: text/html; charset=utf-8
```

直接返回 `templates/index.html` 的 HTML，没有 JSON 包装，也没有其它错误分支。
