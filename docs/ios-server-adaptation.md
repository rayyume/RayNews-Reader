# RayNews 6.5.0 连接 iOS 客户端

6.5.0 支持 iOS 绑定协议第 1 版。原生工程和[客户端说明](https://github.com/rayyume/RayNews-Reader/blob/iOS/iOS/README.md)在 `iOS` 分支。只部署服务端时，无需安装 Xcode。

## 升级站点

1. 备份数据卷和站点配置，保留原有的 `RAYNEWS_SECRET` 或数据卷中的 `raynews_secret`。
2. 将 `RAYNEWS_PUBLIC_URL` 设为可信的对外地址。App 需要设备信任的 HTTPS 证书。若使用外层反代，保留请求方法、查询参数、请求体、`Authorization`、`X-TTS-Listener` 和上游状态码。避免记录请求体和凭据。路径转发见 [nginx.conf](../nginx.conf)。
3. 需要邮件提醒时，同时配置 `RESEND_API_KEY` 和 `RAYNEWS_FROM_EMAIL`。新设备首次绑定会向注册邮箱发送一次提醒。未配置时仍有站内通知，后续补配置不会补发历史邮件。邮件状态 `accepted` 表示服务商已受理，是否送达请核对收件箱。
4. 用包含 6.5.0 改动的镜像一起更新服务端和网页。使用仓库默认的 `build: .` 配置时，在项目根目录执行 `docker compose up -d --build`。首次打开 `raynews.db` 时，服务会自动建表，保存设备绑定、重试记录和待发送邮件。原账号、网页会话、收藏和新闻继续使用原有数据。

## 验证连接

将下方地址换成 App 使用的最终首页地址，保留部署子路径，去掉末尾斜线。检查时无需提交账号或密码。

```sh
site='https://news.example.com'
curl -sSi "$site/auth/ios/capabilities"
curl -sSi "$site/api/news?cursor=start&size=2"
```

两个接口都应直接返回 HTTP 200 和 JSON。第一个响应应包含 `product="RayNews"`、整数 `protocol_version=1`，以及包含 `bind` 和 `revoke` 的 `capabilities` 数组。第二个响应应包含 `items`、`total` 和 `next_cursor`，末页的游标为空字符串。若返回网页、重定向或 404，请先核对镜像版本和反代路由。

## 账号与权限

- 在 App 中登录并绑定。用网页打开「用户设置 → 账号 → 已绑定设备」，核对设备编号和绑定时间。重复登录同一安装不会重复提醒。登录失败次数和限流与网页共用。
- 手机丢失时，在网页撤销对应编号。该设备下次访问受保护接口时收到 HTTP 401 和 `binding_revoked`，其他设备和网页保持登录。仅在本机退出登录不会撤销绑定。
- 看不到 AI 摘要时，检查管理员授权、用户的 AI 展示开关和该篇文章的生成状态。公开新闻接口不返回私有 AI 结果。接口字段与错误码见[客户端分支的协议说明](https://github.com/rayyume/RayNews-Reader/blob/iOS/docs/ios-server-adaptation.md)。

**回退注意事项**　旧版服务端无法检查设备撤销记录。若要回退，请保留设备校验逻辑，或在回退前使受影响账号的所有会话失效，以免已撤销的令牌恢复访问。
