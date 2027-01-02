# RayNews 原生 iOS 客户端

这是 RayNews 原生 iOS 客户端的 SwiftUI 工程，最低支持 iOS 26.0。模拟器开发使用 Xcode 26.3 和 iOS 26.2 SDK。已安装的 Xcode 中需要包含 iOS 模拟器运行时。构建 App 仅需 Apple SDK，Python 用于运行本地联调站。

## 第一次运行

1. 打开 Xcode，选择 **Open Existing Project**，打开 [RayNews.xcodeproj](RayNews/RayNews.xcodeproj)。
2. 顶栏左侧将 Scheme 选为 **RayNews**，在运行目标里选一台已安装的 iPhone 模拟器。比如 iPhone 17 Pro 或 Pro Max。机型只影响这次模拟运行，之后可以换真机。
3. 按 **⌘R** 编译并启动。首次使用可填入自己的 HTTPS 首页，例如 `https://news.rayyu.me`，点「查看公开新闻」。已升级的站点可直接填写账号和密码，点「登录并绑定」。
4. 访客在「我的 → 登录或更换网站」返回首屏。已登录用户在「我的 → 已绑定的网站」查看设备编号、核对邮件状态、撤销其他设备或解除本机绑定。

只看界面时，打开 [ContentView.swift](RayNews/RayNews/ContentView.swift)，选择 **Editor → Canvas**，按 **⌥⌘P** 恢复预览。修改代码后，用 **⌘R** 把最新构建装入所选模拟器。Canvas 与独立运行的模拟器分别维护运行状态。

| Canvas 预览 | 数据来源和用途 |
| --- | --- |
| 公开新闻 | 匿名读取示例站点。顶部首屏完整显示「全部」和前四个分类，左滑分类栏查看其余分类。点左上角 RayNews 回到全部并刷新 |
| 登录并绑定 | 使用 App 启动流程。实际账号联调建议在独立模拟器中完成 |
| AI 摘要与翻译 · 示例 | 自动显示示例译文，可以展开、收起摘要，切换原文与译文 |
| 每日总结 · 示例 | 使用本地示例日报查看分组、编号和来源，点「社区新闻」在 App 内阅读示例文章 |

后两项仅用于 Debug 预览。它们通过独立会话读取示例数据，不连接真实网站，也不读写账号钥匙串。正常使用时，App 仅显示已登录账号有权访问且站点已生成的内容。

## 站点要求

负责维护网站的开发者或 Agent 请从[服务端适配指南](../docs/ios-server-adaptation.md)开始。服务端改动已独立提交，可按需合入网站分支。指南包含接口示例、数据迁移、权限、反代和回归测试。

App 先匿名请求 `GET /auth/ios/capabilities`。站点需返回 `product=RayNews`、`protocol_version=1` 和 `bind`、`revoke` 两项能力。收到 404 或缺少这些字段时，App 提示升级且不会提交绑定密码。仅有旧版新闻接口的站点仍能公开阅读。

- 同时更新服务端、网站前端和数据库初始化代码（已在 main）。沿用 [Docker Compose](../docker-compose.yml) 部署方式，升级前备份数据卷。
- 使用可信 HTTPS 首页，可以保留端口和部署子路径。遇到重定向时填写跳转后的最终地址，内网部署也要使用设备信任的证书。
- 在站点配置中设置 `RAYNEWS_PUBLIC_URL`。发送安全邮件还需要 `RESEND_API_KEY` 和 `RAYNEWS_FROM_EMAIL`。首次绑定会写入站内通知和投递记录，收件人是账号注册邮箱。未配置邮件不会阻止绑定。发送服务接受请求与邮箱实际收到邮件需分别核对。
- 网站「用户设置 → 账号 → 已绑定设备」可以按编号撤销单台设备。仅清除本机数据后，还需在网页上撤销原绑定。退出登录保留离线数据和安装凭据，重新登录同一有效绑定不会重复提醒。
- `POST /auth/refresh` 会启动抓取任务。更新列表请用下拉刷新，启动抓取请使用「我的 → 刷新新闻源」并确认。

## 功能和边界

| 功能 | 原生端行为 |
| --- | --- |
| 新闻 | 分类、来源、日期、连续加载、更新数量、标题修正。新服务端支持稳定游标和按时间戳与 ID 计数，旧站按页读取 |
| 阅读 | 原生段落、引用、列表、表格、链接、全屏图片。横滑切篇，原文与译文分别记进度。分享图只用公开文章数据 |
| 收藏和搜索 | 与站点同步收藏，默认 Wi-Fi 下载。可单篇立即下载、重试和移除。离线搜索本机公开标题与正文 |
| AI、通知 | 摘要、翻译、标题、每日总结和站内通知受账号权限控制。阅读文章、打开日报、标记通知已读相互独立 |
| 音频 | 朗读使用站点配置，支持流式播放和完整音频回退。播客使用公开 HTTPS 订阅源。支持倍速、队列、系统媒体控制和后台播放 |
| 管理员 | 用户角色、AI 权限、来源名称与分类、AI 自动生成、通知发布、播客管理、服务器统计、调度状态和历史文章清理预览。普通用户无管理入口 |
| 仍在网站完成 | 注册与邀请码、站点密钥和模型服务配置、批量来源重识别、删除历史文章等运维工作 |

阅读进度、标题淡化和排版偏好留在本机。普通缓存按最近使用时间清理，默认上限为 7 天或 500 MB。已保留的收藏下载独立管理。正文和阅读记录按站点、账号分隔。离线时只显示公开内容。撤销设备需要联网才能传达到 App。

会话和安装凭据存入本机钥匙串，密码只用于本次提交。App 使用系统照片选择器更新头像，只有点击保存图片才请求添加到照片图库的权限。站内通知不需要系统推送权限。偏好、应用容器内文件时间和剩余空间检查的用途见 [隐私清单](RayNews/RayNews/PrivacyInfo.xcprivacy) 和 [Apple API 使用原因说明](https://developer.apple.com/documentation/bundleresources/app-privacy-configuration/nsprivacyaccessedapitypes/nsprivacyaccessedapitypereasons)。

## 阅读与播放界面

- 首页的来源、时间和全文标识对齐封面底部。账号有权查看且已生成摘要或正文翻译时，右下角显示彩边 AI 标记。底部「我的」使用账号原色头像，没有头像时显示系统人像。
- 在「我的 → AI 设置」中开启正文翻译后，打开有可用译文的文章会优先显示译文。点「原文」切换回原文，在这次阅读中后台更新不会覆盖手动选择。标题翻译由独立开关控制。
- 每日总结按栏目分组编号。点来源进入本站的原生文章页，返回后继续读日报。支持本站绝对链接和相对链接，例如 `/#/article/27-01-02-75`。其他网站的 HTTP(S) 链接交给系统打开。部署时请让 `RAYNEWS_PUBLIC_URL` 与登录站点的 HTTPS 域名、端口一致。
- 点底部迷你播放器的封面或标题打开播放页。优先显示文章配图，缺图时使用不透明的 RayNews R 图标，由播放器统一裁切轮廓。音频生成完成后可以拖动进度或前后跳转 15 秒。文章朗读还可从播放页查看当前文章。点「完成」收起，点「停止播放」结束本次播放。

## 朗读故障排查

- 文章页或每日总结没有「朗读」时，登录后检查「我的 → AI 设置 → 语音朗读」。开关不可用时，核对账号的语音权限和站点的语音服务配置。
- 显示「语音服务繁忙，正在等待…」时，App 会复用本次朗读标识重试，最长等待 12 分钟。点关闭可取消。只有站点明确返回 `429 TTS_BUSY` 时才自动重试，普通限流与权限错误会直接提示。
- 流式播放不可用时，App 会查询原任务并在生成完成后取回完整 MP3。若网页端的同一篇文章也无法播放，请管理员在站点测试语音服务，并核对反代是否能转发 `/ai/tts/` 请求和 `X-TTS-Listener` 请求头。排查时记录错误提示和时间，不要分享令牌或密钥。
- 网页「测试语音」也显示上游 HTTP 502 时，检查合成服务是否已启动，以及网关能否转发 `POST /audio/speech`。能列出模型只说明模型目录可用。

## 安装已打包的 IPA

可以直接使用仓库里打包好的未签名 IPA，通过自签工具安装，无需自己编译。最新构建是 [RayNews-1.0-4-unsigned.ipa](build/RayNews-1.0-4-unsigned.ipa)，校验文件为 [RayNews-1.0-4-unsigned.ipa.sha256](build/RayNews-1.0-4-unsigned.ipa.sha256)。`iOS/build/` 里保留了 build 1 到 4 的历史包。

用 AltStore、SideStore、Sideloadly 等自签工具签名后安装即可，需要用自己的 Apple ID。安装前可先校验下载的文件：

```sh
(cd iOS/build && shasum -a 256 -c RayNews-1.0-4-unsigned.ipa.sha256)
```

**该 IPA 未签名，需完成签名和设备授权才能安装。** 也可以按下方「真机验收」用 Xcode 把工程装到自己的设备。需要正式分发时，在 Xcode 配置团队和签名后，选择 `Product → Archive`，再从 Organizer 按分发方式导出签名版本。

## 自行重新打包 IPA

修改客户端代码后才需要重新打包。在仓库根目录执行以下命令。若 Xcode 已通过 `xcode-select` 选中，可省略第一行。

```sh
export DEVELOPER_DIR="/Applications/Xcode.app/Contents/Developer"
./iOS/package-ipa.sh
(cd iOS/build && shasum -a 256 -c RayNews-1.0-4-unsigned.ipa.sha256)
```

[打包脚本](package-ipa.sh) 使用真机 SDK 归档 Release 构建，检查 arm64、应用清单与隐私清单，再生成 `iOS/build/RayNews-<版本>-<构建号>-unsigned.ipa` 和同名 `.sha256` 文件。文件名采用 Xcode 工程中的版本和构建号，修改后相应替换上面的校验文件名。同版本再次打包会更新本地文件。请在校验通过后将 [IPA 和校验文件](build/) 一起提交到仓库。脚本不会自动提交、上传或发布。

## 测试

选择模拟器后按 **⌘U** 可运行不依赖测试站的用例。需要临时服务器或模拟器交互的用例默认跳过。完整验证从仓库根目录执行。使用 Python 3.11 或 3.12 及支持 `req -addext` 的 OpenSSL。若 Xcode 位于其他目录，修改第一行路径。

```sh
export DEVELOPER_DIR="/Applications/Xcode.app/Contents/Developer"
python3 -m venv /tmp/raynews-ios-venv
/tmp/raynews-ios-venv/bin/python -m pip install -r requirements.txt
/tmp/raynews-ios-venv/bin/python iOS/Tests/run_local.py --result /tmp/RayNews-iOS.xcresult
```

[联调脚本](Tests/run_local.py) 在回环地址的 18443 和 18444 端口启动两个隔离 HTTPS 站点。它创建一台临时模拟器，仅在这台模拟器信任测试证书，结束时清理设备和站点。测试使用临时数据库、虚拟账号、模拟邮件和静音 MP3，不向真实用户发信。结果路径需要尚不存在。可在 Xcode 打开生成的 `.xcresult` 检查截图。

默认使用 iPhone 17 Pro Max。可追加 `--model iPhone-17-Pro` 验证较窄的屏幕。联调覆盖绑定重试、钥匙串恢复、网页撤销、跨站隔离、头像和昵称、分类横滑、列表和正文位置恢复、计数与分页、断网重连、图片补全、权限收回、朗读和播客播放。断网测试控制网络状态回调，电话和耳机测试模拟系统事件。真机仍需按下列步骤单独验证。

调试单个场景时可追加 `--only-testing RayNewsUITests/ReaderUITests/testCategoryBarShowsAllAndFourUntilSwiped`，可多次传入。`--derived-data /tmp/RayNews-TestBuild` 可复用编译结果。每轮的站点数据库和测试模拟器仍单独创建并清理。

复测朗读时可追加 `--only-testing RayNewsTests/PlaybackTests`。默认使用静音 MP3。设置环境变量 `RAYNEWS_TEST_SPEECH_MP3` 可指定一段 12 到 14 秒的本地测试语音，建议使用 24 kHz 单声道 MP3。测试站将它分批送入与正式站相同的朗读任务队列，测试服务忙时重试、取消、流式播放、完整文件回退及权限收回。

## 真机验收

1. 将 iPhone 连接到这台 Mac 并在设备上完成信任和开发者模式设置。在 Xcode 的 **Signing & Capabilities** 里选择自己的 Team，然后把运行目标换成真机。
2. 按 **⌘R** 安装。分别记录安装、首次启动、公开站点读取、断点、覆盖升级和重装后钥匙串的实际行为。
3. 使用已升级的测试站和受控邮箱验证首次绑定邮件、App 与网页的同一条站内提醒、重登和单设备撤销。
4. 在长文中段进入飞行模式，重启后调整字号，核对段落位置。恢复网络后检查缺图是否补全。
5. 验证锁屏、耳机拔出、蓝牙切换、来电中断、退出账号和撤销权限。再核对 VoiceOver、放大文字、深浅色、降低透明度和增强对比度。

更多验收条件见 [iOS 路线图](../docs/plans/raynews-ios-roadmap.md)。
