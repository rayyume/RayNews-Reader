# RayNews 服务端如何适配 iOS App

这份指南供在 `main` 上维护服务端的开发者或 Agent 使用。目标是让现有 iOS App 可以绑定账号、按权限读取 AI 结果，并让用户从网页撤销单台设备。**`iOS` 分支已经实现配套服务端，独立提交为 `c40ebd7`**，开发基线为 RayNews 6.4.0（`7e4b9ef`）。准备 IPA 和更新服务端是两件独立的工作。打包 App 不会改变线上站点的接口。

## 先判断要做什么

1. 在需要适配的分支上检查 `git log -1 --oneline` 和 `git grep -n 'auth/ios/capabilities' -- web_server.py`。在能访问 `iOS` 分支的仓库中用 `git show --stat c40ebd7` 核对范围。已有相同实现时直接跑验收，避免重复移植。若其他克隆尚无该提交，先取得包含它的分支或补丁。
2. 若只合入服务端，在基于目标版本的干净集成分支上应用 `git cherry-pick -x c40ebd7`。若同时合入完整 `iOS` 分支，服务端提交已包含在内。保留目标版本后续在登录、限流、权限和分页方面的改动。合并时按下表核对每处调用。
3. 跑本文末尾的测试，在隔离站点验收后交给维护者按[现有发版流程](release-process.md)操作。适配本身不需要更改 `VERSION`、`BETA_REVISION`、镜像工作流或创建标签。

| 改动位置 | 移植时要保留的行为 |
| --- | --- |
| [web_server.py](../web_server.py) | 复用 `_check_login`，实现四条 iOS 路由，设置私有响应禁止缓存，启动安全邮件后台任务 |
| [auth.py](../auth.py) | 创建含绑定标识的会话，所有受保护请求校验账号版本和单台设备状态。继续接受普通网页登录令牌 |
| [models.py](../models.py)、[ios_bindings.py](../ios_bindings.py) | 初始化三张表和索引，在同一事务中完成绑定、操作去重、通知和邮件入队。异步发送并记录结果 |
| [frontend/index.html](../frontend/index.html) | 在「用户设置 → 账号 → 已绑定设备」列出本账号的设备，确认后撤销，刷新列表。用户丢失手机时仍能操作 |
| [refresh_server.py](../refresh_server.py)、[news_search.py](../news_search.py) | 为按时间排序的公开新闻增加稳定分页和新增数量。保留普通页码和搜索逻辑 |
| [绑定测试](../tests/test_ios_bindings.py)、[网页测试](../tests/test_browser_ios_bindings.py)、[新闻测试](../tests/test_news_search.py) | 一并移植。服务端测试可在没有 Xcode 的机器上运行 |

若仅移植服务端，客户端解析规则可在 `iOS` 分支的 `iOS/RayNews/RayNews/` 下查看。主要入口是 `RayAPI.swift`、`AppState.swift`、`BindingStore.swift`、`ReaderModels.swift`、`ReaderSession.swift` 和 `NewsFeed.swift`。字段名使用 `snake_case`，Swift 端通过 `convertFromSnakeCase` 解析。下文均使用相对站点根路径的接口。

## 1. 在提交账号密码前确认站点能力

先用无需凭据的请求检查对外地址。以下命令只读取站点状态。若部署在子路径下，将该前缀保留在 `site` 中，末尾不加斜线。

```sh
site='https://news.example.com'
curl --silent --show-error --include "$site/auth/ios/capabilities"
curl --silent --show-error --include "$site/api/news?cursor=start&size=2"
```

`GET /auth/ios/capabilities` 应直接返回 HTTP 200 和 JSON，包含以下内容。允许扩展能力数组。

```json
{"product":"RayNews","protocol_version":1,"capabilities":["bind","revoke"]}
```

App 仅使用可信 HTTPS，API 请求不跟随重定向。`404`、返回首页 HTML、产品名不符、版本不为整数 `1` 或缺少任一能力都会中止绑定。此时应先检查转发和部署版本，密码尚未提交。`/auth/health` 只能检查存活。不要用静态 JSON 伪造能力，也不要把 App 改成回退到 `/auth/login`，否则无法保证单设备撤销。

[nginx.conf](../nginx.conf) 已将 `/auth/`、`/settings`、`/sources`、`/ai/`、`/notifications`、`/favorites`、`/admin/` 等转给 `web_server.py`（8082），将 `/api/` 和 `/img-cache` 转给 `refresh_server.py`（8081）。外层反代应保留查询参数、HTTP 方法、请求体、`Authorization`、`X-TTS-Listener` 和真实状态码。不要把 API 回退到网页入口。`/auth/ios/*` 返回 `Cache-Control: private, no-store`。不要把密码、安装凭据、令牌或完整请求体写入访问日志。

## 2. 绑定、重登与撤销

### 绑定请求

`POST /auth/ios/bind` 使用 `Content-Type: application/json`，不带旧会话。下面是字段示意，尖括号内容为占位符。

```json
{
  "login": "reader@example.test",
  "password": "<测试账号密码>",
  "installation_secret": "<64 位小写十六进制字符串>",
  "operation_id": "<32 位小写十六进制字符串>"
}
```

- `login` 支持邮箱或用户名。邮箱忽略大小写，用户名区分大小写。与网页登录共用密码校验、失败计数和限流。
- App 为一次安装生成 32 字节随机值，转为 64 位小写十六进制字符串。服务端对收到的 ASCII 字符串计算 SHA-256，数据库只存摘要。每次登录仍须验证密码。不要使用设备名称、硬件标识或安装凭据代替账号鉴权。
- `operation_id` 是本次操作的随机标识。App 请求前先写入钥匙串，响应丢失时重复使用相同的两个字段。成功后下一次登录生成新操作标识，沿用安装凭据。

HTTP 200 响应示例只列出客户端所需的字段。`expires_at` 是 Unix 秒数，`created_at` 是带时区的 ISO 8601 时间。不要返回密码、安装凭据、凭据摘要或邮件正文。

```json
{
  "token": "<会话令牌>",
  "expires_at": 1800000000,
  "user": {"id": 7, "email": "reader@example.test", "nickname": "读者", "role": "user", "avatar_url": null},
  "binding": {"id": "0123456789abcdef0123456789abcdef", "created_at": "2027-01-01T10:00:00+08:00", "email_status": "pending"}
}
```

### 会话与设备接口

后续私有请求通过 `Authorization: Bearer <token>` 传递会话。`auth.create_token` 仅为 iOS 令牌追加 `ios_binding`。`require_auth` 先检查令牌有效期、用户和 `token_version`，再按绑定 ID、用户 ID 及 `revoked_at IS NULL` 检查设备。角色按数据库当前值判断，`require_role` 继续执行权限校验。所有私有接口都应经过同一套校验。

| 请求 | 期望行为 |
| --- | --- |
| `GET /auth/me` | 返回当前用户对象，字段与 `user` 一致。有效会话可恢复登录 |
| `GET /auth/ios/bindings` | 返回 `{"items":[…]}`，仅包含当前用户未撤销的绑定，每项与 `binding` 同形。网页令牌和有效 App 令牌均可请求 |
| `DELETE /auth/ios/bindings/{id}` | 使用完整绑定 ID，仅可撤销自己的设备。成功返回 `{"ok":true}`。同一账号用其他有效会话重复撤销仍成功。不存在或不属于本人返回 404 |
| `POST /auth/login` | 保持原网页行为，不创建 iOS 绑定，不发送绑定通知 |
| `POST /auth/refresh` | 启动新闻抓取。会话到期时应重新登录，禁止用该接口续期 |

用户退出登录可保留设备绑定。解绑成功或收到撤销错误后，App 清理本地凭据和该账号缓存。仅清除本地数据不会修改服务端。设备离线时，撤销到下次访问受保护接口时生效。

| 状态 | 响应及处理 |
| --- | --- |
| 400 | 请求体或安装凭据、操作标识格式无效 |
| 401 | 账号密码错误、令牌过期或账号会话版本已更新。提示重新登录 |
| 401 + `code=binding_revoked` | 受保护请求的设备已撤销。App 停止该会话并清理本机绑定 |
| 403 | 账号无权使用该功能。保留登录状态，刷新权限，停止展示相应内容 |
| 409 + `code=binding_revoked` | 用已撤销的安装凭据重新绑定。清除旧凭据后由用户重新登录 |
| 409 + `code=operation_conflict` | 同一用户的同一操作标识被用于另一安装。拒绝请求，不新建记录 |
| 429 | 与网页登录共享的限流生效。返回正整数 `retry_after` 和 `Retry-After`，单位为秒 |

## 3. 数据库和安全提醒

升级前按现有流程备份数据卷及站点配置。使用隔离副本验证旧数据库能启动。`models.get_db()` 首次打开每个账号库时通过 `_initialize_db` 执行 `SCHEMA_SQL`。新增表在 `DATA_DIR/raynews.db`，新闻仍在 `news.db`。无需删除旧库或手工重建用户。

| 表 | 关键约束与用途 |
| --- | --- |
| `ios_bindings` | `id` 为主键，`(user_id, installation_digest)` 唯一。撤销填写 `revoked_at`，保留记录阻止旧凭据复活 |
| `ios_binding_operations` | `(user_id, operation_id)` 为主键，指向 `binding_id`。超时和并发重试复用同一绑定 |
| `ios_binding_mail` | 每个 `binding_id` 只有一条投递记录。保存首次入队时的收件人、发件人、标题、正文、状态与重试时间。`idx_ios_mail_due` 用于选取到期任务 |

`ios_bindings.bind` 用 `BEGIN IMMEDIATE` 串行化写入。首次绑定、`models.insert_notification` 写入的 `ios_binding` 通知、邮件任务和操作记录同一事务提交，任一写入失败全部回滚。已有有效绑定再次登录时只返回绑定并登记新操作。响应丢失或并发重试不会产生第二条提醒。

从[部署配置](../docker-compose.yml)读取 `RAYNEWS_PUBLIC_URL`、`RAYNEWS_FROM_EMAIL`、`RESEND_API_KEY` 和可选的 `RAYNEWS_TOKEN_EXPIRY_SECONDS`（默认 2592000）。使用可信对外地址生成通知，收件人为注册邮箱。配置缺失时邮件状态为 `unconfigured`，绑定和站内通知仍成功。后补配置不会自动重发这些历史记录。

`web_server.py` 的启动入口运行 `ios_bindings.delivery_loop`。若改用其他进程管理器，请核对这个任务也在运行。不要将网络发信放入绑定事务。投递使用固定幂等键 `ios-binding-{binding_id}`，任务租期 120 秒，最多尝试 4 次，窗口 23 小时。`pending` 表示待发送，`accepted` 仅表示服务商已受理，`failed` 表示明确拒绝，`unknown` 表示结果不确定，可结合 `due_at` 查看是否还会重试。真实收件箱需另行核对。

## 4. 新闻列表和分类

公开接口不需要令牌。下列字段应继续使用原有类型，尤其是数字 ID、时间戳和布尔开关。

- `GET /sources/public` 返回有序的 `categories` 字符串数组、`category_names` 显示名称映射和 `sources` 数组。来源至少包含 `source`，可附 `label` 和 `category`。服务端返回全部启用的分类。App 自行添加「全部」，首屏显示它和前四个分类，左滑后显示其他分类。不要从服务端截成四条。
- `GET /api/news` 返回 `items`、`page`、`total`、`size`。每篇至少有整数 `id`，提供 `title`、`timestamp`、`date`、`time`、`thumb`、`source`、`display_source`、`display_source_key`、`has_full_content` 等公开字段。`has_full_content` 使用整数 0 或 1。详情由 `GET /api/news/{id}` 返回，正文在 `body_html` 中，`telegraph_url` 是原文地址。公开数据不混入私有 AI 结果。
- `GET /api/news/title-updates?since=…` 返回 `cursor` 和 `items`，每条更正包含 `id` 和 `title`。保留 `/img-cache?url=…` 的既有校验和图片转发。

### 向下翻页与更新数量

| 请求示例 | 服务端语义 |
| --- | --- |
| `/api/news?page=1&size=30&cursor=start` | 按 `timestamp DESC, id DESC` 排序，读取一条额外记录判断有无下一页。存在下一页时 `next_cursor` 为最后一条已返回新闻的 `timestamp:id`，到尾部返回空字符串 |
| `/api/news?page=2&size=30&cursor=300:7` | 只取 `(timestamp,id) < (300,7)` 的记录。不要再叠加页码偏移。响应仍回显 `page=2`。计数不受这一上界影响 |
| `/api/news?page=1&size=100&cursor=start&after=300:7` | 严格统计 `(timestamp,id) > (300,7)` 的记录。返回原值 `after="300:7"` 和符合条件的完整 `total`，即使当前只返回部分记录。无新增时 `total=0` |

分类、来源和日期筛选须同时用于数据和计数。相同时间戳用 ID 消除歧义，删除游标所指的新闻后仍能翻页。边界为非负时间戳和正整数 ID，均小于 2 的 63 次方。`q` 搜索和旧版 `since` 增量查询沿用原协议，不与 `cursor`、`after` 混用。普通页码请求不强制加新字段。App 对缺少 `next_cursor` 的旧站使用页码，未回显 `after` 时仅按已读取的记录估计新增数。

## 5. 登录成功后仍看不到 AI 摘要时

现有接口足以提供 AI、收藏、通知和播放功能。先核对它们的响应和账号权限，避免另建一套移动端数据或把 AI 字段加入公开列表。

1. `GET /auth/me` 核对账号。`GET /settings` 需返回 `access`、`theme_preference`、`daily_summary_enabled` 和 `daily_summary_inapp_enabled`。`access` 需包含 `permissions` 和 `services` 两个布尔值映射，以及 `view_summary`、`view_translation`、`view_title_translation`、`view_title_shortening`、`view_daily_digest`、`view_tts` 六个布尔值。权限、服务可用性和个人展示开关的计算见 [ai_access.py](../ai_access.py)。
2. `GET /ai/results?ids=75,74&fields=titles` 返回以文章 ID 字符串为键的 `items` 对象及 `access`。`GET /ai/result/{id}` 在顶层返回 `access` 和该用户可见的已生成结果。`summary` 必须有内容，`translation` 是含 `html` 的 JSON **字符串**。App 要求这里的 `access` 与设置一致。没有权限时服务端过滤字段或返回 403。授权后无结果，应检查该篇文章的生成状态与站点生成配置。
3. `GET /ai/result-updates?since=…` 返回 `cursor`、`items`、`access`，支持 `has_more` 和 `reset`。这与公开标题修正使用不同的游标。权限发生变化时 App 会重新读取设置，清理不再可见的结果。
4. `GET /ai/daily-summary/today` 在 `view_daily_digest` 开启后可读。`status=completed` 且 `summary` 非空时显示日报，`scheduled`、`generating`、`retrying` 和 `failed` 代表其他状态。检查站点时区、生成时间和当天任务。文章摘要、每日总结和站内通知的已读状态各自独立。

### 其他已有接口回归范围

| 模块 | 核对项 |
| --- | --- |
| 个人资料、偏好 | `PUT /auth/me`、`PUT /auth/me/avatar`、`GET/PUT /settings`。修改后重新获取用户信息和设置 |
| 收藏 | `GET/POST /favorites`、`DELETE /favorites/{id}`、`GET /favorites/{id}/status`。列表兼容 `article_id` |
| 通知 | `GET /notifications` 返回 `items` 和 `unread`，`POST /notifications/{id}/read`、`POST /notifications/read-all` 与删除操作共用账号数据 |
| 朗读 | `POST /ai/tts/{id}` 或 `POST /ai/tts/daily-summary/{day}` 接收 `X-TTS-Listener`。保留 `/ai/tts/jobs/{job}`、`/ai/tts/stream/{job}`、`/ai/tts/audio/{job}` 和 `DELETE /ai/tts/listeners/{listener}`。音频流用 `audio/mpeg`，反代关闭缓冲，按请求检查用户权限。详见 [tts_routes.py](../tts_routes.py) |
| 播客与管理 | `GET /podcast/feed.xml` 和公开音频不携带账号令牌。`/auth/users`、管理来源及 `/admin/*` 写操作继续在服务端校验角色，普通用户不能用隐藏入口绕开权限 |

## 6. 移植后的验收

在仓库根目录使用独立的 Python 3.11 或 3.12 环境。依赖已安装时可省略前两步。浏览器回归使用 Chromium 和模拟接口，绑定回归使用临时账号库与模拟邮件服务。不要用生产数据目录运行测试。

```sh
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m playwright install chromium
export DATA_DIR="$(mktemp -d)"
python -m pytest -q tests/test_ios_bindings.py tests/test_news_search.py \
  tests/test_auth_security.py tests/test_browser_ios_bindings.py
```

完整分支还可以在 Mac 上运行 `python iOS/Tests/run_local.py --model iPhone-17-Pro`。该脚本启动两个隔离 HTTPS 站点，使用临时模拟器联调。详见 [iOS 开发说明](../iOS/README.md)。仅移植服务端时，可在保留原生工程的工作区检出待验收的服务端改动，再运行同一套联调。

| 验收场景 | 通过条件 |
| --- | --- |
| 旧站、新站与反代 | 旧站可看公开新闻，绑定前中止。新站对外域名直接返回正确能力 JSON，路径不跳转，错误响应保留原状态码 |
| 并发首次绑定、超时重试与重登 | 同一账号和安装只有一个绑定、一次站内提醒和一条邮件记录。网页登录不产生绑定。任一事务写入失败不留半成品 |
| 单台设备撤销 | 同账号两台设备和一个网页会话。网页撤销其中一台后，该设备访问 `/auth/me` 与 `/favorites` 均返回 401，其他会话继续可用。其他账号无法查看或撤销这台设备 |
| 权限切换 | 有权账号读取已有摘要、翻译和日报。收回授权后私有结果不再返回，朗读按权限停止。访客与离线缓存没有私有摘要 |
| 刷新与翻页 | 新插入新闻、同秒多条、删除边界记录、分类筛选后，翻页不跳项，`after` 的更新数与相同筛选条件的实际条数一致 |
| 邮件 | 用受控邮箱验证一次真实送达。若服务商未配置，验证站内提醒仍在且绑定状态为 `unconfigured`。模拟测试不能证明真实收件 |

交接时记录目标提交、测试结果、对外能力检查和未验证项。若需回退到尚无设备校验的旧版本，请先评估仍有效的 iOS 会话。旧鉴权逻辑不会识别单设备撤销，回退方案应保留绑定校验或按站点既有流程使受影响会话失效。避免直接删表或恢复会丢失其他新数据的旧库。
