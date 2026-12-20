# PDF2Skills（沥金）

把 PDF 书籍转成可被 Claude Code 直接调用的 Skill 包：上传 → 章节切分 → 语义密度分析 →
知识融合 → LLM 生成 → 下载 ZIP。带手机验证码登录、任务配额与云端持久化。

> **权威文档**：目录约定与运行方式以 [AGENTS.md](AGENTS.md) 为准，接口字段与错误码以
> [API.md](API.md) 为准。本文件只做架构总览，与两者冲突时以它们为准。

## 当前架构

Flask 单进程应用 + 原生 JS 单页前端，无前端框架、无构建步骤。

```
SkillDistill/
├── app.py                  # 入口单文件：16 条路由（含首页）+ 后台处理线程 + 配额 + 存储/下载
├── src/
│   ├── pdf_to_skills.py    # 文本提取、文本质量判定、章节检测、语义密度、知识融合、Skill 生成
│   ├── job_store.py        # 任务状态机（线程安全、终态冻结、删除墓碑）
│   ├── rate_limit.py       # 发送验证码频控（单进程内存）
│   ├── llm/                # LLM 客户端与模型名收敛点（Coze 运行时 / OpenAI 兼容端点）
│   └── storage/            # Supabase 客户端、S3 与本地存储后端（统一 storage port）
├── templates/index.html    # 单页应用：上传、进度轮询、技能预览、下载
├── tests/                  # pytest 契约与回归用例（离线可跑）
├── scripts/                # 运维脚本（存储 GC、内联 JS 语法检查等）
└── docs/                   # 架构审计、存储一致性等设计记录
```

## 处理流程

| 阶段 | 实现 | 说明 |
|------|------|------|
| 1. 上传与配额 | `app.py` | 只接受 PDF（≤100MB），EPUB 直接 400；上传时预占 1 次配额 |
| 2. 文本提取 | `PDFExtractor` | pdfplumber 提取并度量文本层质量；命中乱码规则先清洗再复测 |
| 3. 章节检测 | `PDFExtractor` | 按标题结构切章节；识别不出结构按 `unstructured_text` 归因失败 |
| 4. 语义密度 | `SemanticDensityAnalyzer` | 规则打分 + LLM 校准，给出章节密度 |
| 5. 知识融合 | `KnowledgeFuser` | 跨章节去重、标签归一 |
| 6. 技能生成 | `StandardSkillGenerator` / `BookSkillBuilder` | 产出 `SKILL.md` + `references/`，打包为 ZIP |
| 7. 持久化 | `app.py` + `src/storage/` | 本地 /tmp 热文件 + S3 长存，数据库存 storage key |

失败有稳定归因：`no_text_layer` / `garbled_text` / `unstructured_text` / `no_skills` /
`no_content` / `processing_error`。最终生成 0 个技能一律判失败，不产出 ZIP，并按失败归还配额
（判定细节见 [API.md](API.md) 3.2）。

## 快速开始

**前置条件**：`coze-coding-dev-sdk` 与 `coze-coding-utils` 由 Coze 运行时提供，公网 PyPI 不可安装
（见 [requirements.txt](requirements.txt) 里的注释）。在 Coze 运行时之外启动，需要自行注入这两个包；
只想先确认服务能起来，可用仓库内的替身模块：

```bash
PYTHONPATH=$PWD/tests/stubs DEV_MODE=true python3 app.py
```

否则直接 `python3 app.py` 会报 `ModuleNotFoundError: No module named 'coze_coding_dev_sdk'`。
替身只打通导入路径，首页可访问；登录、上传与生成仍需按下面的离线配置或生产配置准备好
数据库、存储与 LLM。

在 Coze 运行时内（或已自行注入 SDK）时，按下面启动：

```bash
pip install -r requirements.txt

# 开发模式：验证码固定 123456，不依赖阿里云短信
DEV_MODE=true python3 app.py

# 生产模式（DEV_MODE 未设置即为生产）
python3 app.py
```

启动后访问 `http://127.0.0.1:5000`，应用固定监听 5000 端口。

全离线启动（不依赖 Supabase / S3，Coze SDK 用替身）：

```bash
PYTHONPATH=$PWD/tests/stubs \
USE_LOCAL_DB=true USE_LOCAL_STORAGE=true USE_LOCAL_LLM=true \
LOCAL_DATA_DIR=/tmp/skilldistill-data DEV_MODE=true \
DEEPSEEK_API_KEY=<your_key> python3 app.py
```

> **两个硬前提，缺一不可**：一是 `coze-coding-dev-sdk` / `coze-coding-utils` 必须可导入
> （Coze 运行时注入，或用上面的 `tests/stubs` 替身）；二是 LLM 必须可调用——`USE_LOCAL_LLM=true`
> 时靠 `DEEPSEEK_API_KEY` 指向 OpenAI 兼容端点，默认则用 Coze 运行时注入的模型。
> 替身只解决导入问题，不提供真实短信与真实 LLM 能力。

## 环境变量

| 变量 | 默认 | 说明 |
|------|------|------|
| `DEV_MODE` | `false` | `true` 时验证码固定 `123456`，token 为 `dev_token_*` |
| `ADMIN_PHONES` | 空 | 逗号分隔的完整手机号；未配置则没有管理员 |
| `ALIYUN_ACCESS_KEY_ID` / `ALIYUN_ACCESS_KEY_SECRET` | 空 | 阿里云短信凭证，生产模式必填 |
| `ALIYUN_SMS_SIGN_NAME` / `ALIYUN_SMS_TEMPLATE_CODE` | 空 | 短信签名与模板编号 |
| `SEND_CODE_COOLDOWN_SECONDS` | `60` | 同号冷却时间 |
| `SEND_CODE_PHONE_LIMIT` / `SEND_CODE_IP_LIMIT` | `5` / `20` | 单号 / 单 IP 小时内次数上限 |
| `SEND_CODE_WINDOW_SECONDS` | `3600` | 频控计数窗口 |
| `USE_LOCAL_DB` | `false` | `true` 用本地 SQLite 代替 Supabase |
| `USE_LOCAL_STORAGE` | `false` | `true` 用本地目录代替 S3 |
| `LOCAL_DATA_DIR` | `data` | 本地数据库、对象存储、配额台账的根目录 |
| `USE_LOCAL_LLM` | `false` | `true` 走 OpenAI 兼容端点而非 Coze 运行时 |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL` | — / `https://api.deepseek.com/v1` / `deepseek-chat` | 本地 LLM 端点配置 |
| `LLM_MODEL` | `doubao-seed-2-0-lite-260215` | Coze 运行时使用的模型名 |
| `JOB_CANCEL_TIMEOUT_SECONDS` | `5` | 停止/删除时等待工作线程退出的上限 |

Supabase 与对象存储通过 `COZE_SUPABASE_*` / `COZE_BUCKET_*` 读取，由 Coze 运行时注入；
本地模式下无需这些变量。

## 接口

全部 HTTP 接口见 [API.md](API.md)：认证、用户、上传 / 进度 / 停止 / 删除 / 任务列表、
下载 / 元数据 / 技能内容 / 精选技能、本地文件下载。所有受保护接口统一使用
`Authorization: Bearer <token>`。

## 测试

```bash
pip install -r requirements-dev.txt
pytest                        # 离线用例，不需要外部服务

python3 tests/smoke_test.py   # 需先启动应用；默认打 http://127.0.0.1:5000
```

CI（持续集成）跑同一套：先做内联 JS 语法检查，再跑 `pytest`，最后以离线配置启动应用并执行
冒烟测试。

## 边界与已知限制

- **EPUB 未支持**：上传入口直接返回 400；解析器只接受 PDF。
- **`skills2app/` 不在主流程**：独立子系统，未被 `app.py` 引用，改动它不影响主应用。
- **单进程假设**：任务表、验证码、频控计数、token 撤销名单与删除墓碑都在进程内存，
  重启即清空；不支持多 worker 并行。
- **配额预占**：并发上传按存储层条件更新扣减，余额为 K 时最多放行 K 个上传，其余 403；
  争抢过密时返回 503 让客户端重试。
- **热文件在 `/tmp`**：上传与产物落在 `/tmp/pdf2skills_uploads`、`/tmp/pdf2skills_outputs`，
  长期保存靠对象存储与数据库记录恢复。

## License

MIT
