# hark2api

<p align="center">
  <strong>一个功能完整的 OpenAI 兼容 API 服务，为 Hark 提供统一的接口</strong>
</p>

<p align="center">
  <a href="https://github.com/jyao0708/hark2api"><img src="https://img.shields.io/badge/GitHub-jyao0708%2Fhark2api-181717?logo=github" alt="GitHub Repository"></a>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white" alt="Docker ready">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-F59E0B" alt="MIT License"></a>
</p>

> [!WARNING]
> 仅建议用于个人学习、研究和自托管。请遵守 Hark 的使用条款及当地法律法规。Cookie、API Key 和账号导出文件都是敏感凭据，不要提交到 Git 或公开分享。

## 它是什么

`hark2api` 是一个轻量的本地 API 网关：使用已登录的 Hark 会话调用文本、图片和图片编辑能力，并提供一个 Web 控制台管理账号、任务和媒体文件。

## 界面预览

<p align="center">
  <img src="docs/images/overview.png" width="100%" alt="总览页面">
</p>

<p align="center">
  <img src="docs/images/workspace.png" width="100%" alt="图片工作台">
</p>

<table>
  <tr>
    <td width="50%"><img src="docs/images/account.png" width="100%" alt="账号管理"></td>
    <td width="50%"><img src="docs/images/tasks.png" width="100%" alt="任务记录"></td>
  </tr>
  <tr>
    <td align="center">账号管理</td>
    <td align="center">任务记录</td>
  </tr>
</table>

<p align="center">
  <img src="docs/images/media.png" width="100%" alt="媒体库">
</p>

<p align="center">媒体库</p>

## 当前支持

| 能力 | 接口 | 说明 |
| --- | --- | --- |
| 文本对话 | `/v1/chat/completions` | 支持普通响应、SSE 流式响应和图片输入（识图） |
| Responses API | `/v1/responses` | 支持文本、图片输入和流式响应 |
| 文生图 | `/v1/images/generations` | 支持 URL、Base64、异步任务和 `n` 张并行生成 |
| 图片编辑 | `/v1/images/edits` | `multipart/form-data`，每次一张参考图，支持 `n` |
| 异步图片任务 | `/v1/images/tasks` | 支持轮询、持久化和 `Idempotency-Key` |
| 模型列表 | `/v1/models` | 返回当前可用的 Hark 模型入口 |
| 媒体访问 | `/v1/media/{filename}` | 为生成结果提供本地访问地址 |

Hark 目前不是常规的视频生成模型，所以项目不提供 `/v1/videos`。Hark 返回的是阶段状态，项目只展示排队、等待响应、生成中和整理结果等真实阶段。

## 快速开始

### 本地运行

环境要求：Python 3.10 或更高版本。

```bash
git clone https://github.com/jyao0708/hark2api.git
cd hark2api

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

编辑 `.env`，至少配置以下一种凭据来源：

```dotenv
# 完整 Cookie 请求头，或单独的 __Secure-hark.session_token
HARK2API_COOKIE=

# 也可以填入只允许当前用户读取的本地文件路径
HARK2API_COOKIE_FILE=
```

启动服务：

```bash
python -m uvicorn main:app --app-dir src --host 0.0.0.0 --port 18611
```

打开控制台：<http://127.0.0.1:18611/>

其他入口：
- Swagger 文档：<http://127.0.0.1:18611/docs>
- 健康检查：<http://127.0.0.1:18611/healthz>
- 就绪检查：<http://127.0.0.1:18611/readyz>

### Docker Compose

```bash
cp .env.example .env
# 编辑 .env 后执行
docker compose up -d --build
```

Compose 会把 `./data` 挂载到容器内的 `/app/data`，用于保存账号、任务和媒体文件。

## 常用配置

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `HARK2API_KEY` | 空 | API 鉴权 Key；为空时不启用鉴权 |
| `HARK2API_ADMIN_KEY` | 空 | 控制台和 `/admin/*` 专用 Key；为空时沿用 `HARK2API_KEY`。管理接口能导出账号 Cookie，把 API Key 分享给别人时务必单独设置 |
| `HARK2API_COOKIE` | 空 | 完整 Cookie 或 session token |
| `HARK2API_COOKIE_FILE` | 空 | Cookie 文件路径，优先于 `HARK2API_COOKIE` |
| `HARK2API_UPSTREAM` | `https://hark.com` | Hark 上游地址 |
| `HARK2API_HOST` | `0.0.0.0` | 服务监听地址 |
| `HARK2API_PORT` | `18611` | 服务监听端口 |
| `HARK2API_PUBLIC_BASE` | 空 | 对外访问地址，反向代理部署时设置 |
| `HARK2API_CHAT_TIMEOUT` | `300` | 对话和图片请求超时秒数 |
| `HARK2API_LOG_LEVEL` | `INFO` | 日志级别；`DEBUG` 会额外记录 GET 请求和每次分配账号 |
| `HARK2API_SSE_KEEPALIVE` | `15` | 流式响应等待期间发送心跳的间隔秒数，防止反向代理断开空闲连接；`0` 关闭 |
| `HARK2API_TASK_QUEUE_LIMIT` | `8` | 未结束图片任务队列上限 |
| `HARK2API_MAX_MEDIA_BYTES` | `134217728` | 单个媒体文件大小上限 |
| `HARK2API_ACCOUNT_CONCURRENCY` | `1` | 每个账号同时处理的请求数 |
| `HARK2API_QUEUE_TIMEOUT` | `300` | 所有账号都忙时，请求排队等待的最长秒数；超时返回 503 |
| `HARK2API_QUOTA_COOLDOWN` | `60` | 账号遇到限流或额度不足（HTTP 429/402）后暂停调度的秒数 |
| `HARK2API_ERROR_COOLDOWN` | `10` | 账号遇到网络错误或上游 5xx 后暂停调度的秒数 |
| `HARK2API_MAX_IMAGES_PER_REQUEST` | `4` | 图片接口 `n` 的上限 |
| `HARK2API_MAX_INPUT_IMAGES` | `4` | 一次对话请求最多附带的图片数，超出时保留最新的几张；`0` 表示禁用图片输入 |
| `HARK2API_REMOTE_IMAGES` | `true` | 是否允许服务端下载消息里的 http(s) 图片链接 |
| `HARK2API_TASK_RETENTION_DAYS` | `30` | 已结束的任务记录保留天数，`0` 表示不按时间清理 |
| `HARK2API_TASK_MAX_RECORDS` | `1000` | 最多保留的已结束任务记录数，`0` 表示不限 |
| `HARK2API_MEDIA_RETENTION_DAYS` | `0` | 自动删除超过该天数的生成媒体文件，`0` 表示关闭（默认不自动删除） |
| `HARK2API_MEDIA_CLEANUP_INTERVAL` | `3600` | 媒体自动清理的执行间隔秒数 |

控制台设置页中的 Key 只保存到当前浏览器的 `sessionStorage`，不会写入服务端文件。设置了 `HARK2API_ADMIN_KEY` 时，控制台里填管理 Key（它同样可以调用 `/v1/*`）。

## 多账号调度

- 请求优先分配给**空闲**账号，多个账号可以同时处理请求；所有账号都忙时排队等待，等待超过 `HARK2API_QUEUE_TIMEOUT` 返回 `503`（带 `Retry-After`）。
- 已知额度用完（每日或月度剩余为 0 且未到重置时间）的账号会被跳过，到重置时间后自动恢复；没有其他账号可用时仍会尝试它。
- 在消息**发送给 Hark 之前**遇到 Cookie 失效、限流、额度不足、网络错误或上游 5xx，会自动换下一个账号重试。消息一旦发出就不再重试，避免重复生成、重复扣额度。
- 轮询生成结果时遇到偶发的网络错误或 5xx 会继续轮询，连续失败 5 次才放弃。
- `/admin/accounts` 返回每个账号的 `active_requests`（进行中请求数）和 `available_at`（冷却或额度恢复时间）；`/admin/status` 的 `accounts` 里有 `busy`、`active_requests`、`waiting`。

## 一次生成多张

图片接口的 `n` 大于 1 时，每张图都是一次独立的 Hark 生成，经账号池并行执行：账号够多就同时生成，不够就排队。部分失败时返回成功的那些；异步任务会显示“已生成 2/3”这样的真实进度，部分失败时阶段为“部分完成”，并在 `partial_error` 里给出原因。每张图都会消耗一次额度。

## 图片输入（识图）

`/v1/chat/completions` 和 `/v1/responses` 的消息内容里可以带图片，会作为附件随消息一起发给 Hark：

```json
{"role": "user", "content": [
  {"type": "text", "text": "这张图里有什么？"},
  {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}
]}
```

- 支持 base64 `data:` URL；本服务生成的 `/v1/media/...` 链接会直接读取本地文件，可以把生成结果再发回来继续处理。
- 其他 http(s) 链接由服务端下载（可用 `HARK2API_REMOTE_IMAGES=false` 关闭）。下载不带 Hark Cookie，并拒绝指向内网、本机或云元数据等非公网地址的链接（重定向也会检查）。
- 客户端每轮都会重发整段历史，所以只保留最近 `HARK2API_MAX_INPUT_IMAGES` 张图，更早的图片在提示词里显示为 `[图片已省略]`；保留多张时用 `[图片1]`、`[图片2]` 标出位置。只发图片不带文字时，默认提示词是“请描述这张图片。”
- 暂不支持 `file_id` 形式的图片。

## 数据保留

- 任务记录：新建任务时自动清理超过 `HARK2API_TASK_RETENTION_DAYS` 天或超出 `HARK2API_TASK_MAX_RECORDS` 条的**已结束**任务，排队中和处理中的任务不会被清理。`Idempotency-Key` 在任务记录保留期内有效。
- 媒体文件：设置 `HARK2API_MEDIA_RETENTION_DAYS` 后，服务启动时和之后每隔 `HARK2API_MEDIA_CLEANUP_INTERVAL` 秒清理一次过期文件；下载中断留下的 `.part` 临时文件超过 1 小时也会被清理。图片被清理后，以 `b64_json` 查询对应任务会返回 `410`。

## 日志

日志输出到标准错误，每行带请求 ID，例如 `[demo-1]`。请求可以通过 `X-Request-ID` 头传入自己的 ID，响应头会原样返回。同一请求在后台线程（流式输出、异步任务、并行生图）里的日志也带同一个 ID。日志记录方法、路径、状态码、耗时、所用账号 ID、换号与出错原因，**不记录**提示词、图片和 Cookie。启动时如果没设 Key 又监听在非本机地址，会打印警告。

## 开发

```bash
pip install -r requirements-dev.txt
python -m pyflakes src tests
python -m pytest
```

测试会用假的 Hark 客户端替换上游，不需要真实账号，也不会访问网络。GitHub Actions 会在 Python 3.10 / 3.12 / 3.13 上跑同样的检查。

代码结构：

| 位置 | 内容 |
| --- | --- |
| `src/api/app.py` | 创建应用：中间件、错误处理、注册路由、后台清理 |
| `src/api/deps.py` | 账号池、任务存储、鉴权等共享对象 |
| `src/api/prompts.py` | 把对话消息拼成 Hark 提示词并收集输入图片 |
| `src/api/routes/` | `chat`（文本）、`images`（图片与任务）、`admin`（控制台接口）、`pages`（页面与健康检查） |
| `src/services/` | Hark 客户端、账号池调度、输入图片下载 |
| `src/storage/` | 任务记录与媒体文件 |

## 社区交流

QQ群：**1124104343**

<p align="center">
  <img src="docs/images/qq-group.png" width="320" alt="QQ群 1124104343 二维码">
</p>

## 许可证

本项目基于 [MIT License](LICENSE) 开源。Hark 及其相关商标和服务归其各自权利人所有，本项目与 Hark 官方没有隶属或背书关系。
