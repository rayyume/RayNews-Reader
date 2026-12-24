# RayNews 6.3.0 日报与 Podcast

日报生成时先合并同一进展，再排序和分栏。每条可以显示多家媒体，首页、站内通知和邮件使用同一份已保存的日报。管理员在「AI 服务 → 每日总结」可看到最近一期适用的复核状态，使用 `/admin/daily-digest/events?date=2026-12-22` 可查询相应期次的细节。旧日报继续使用保存的正文。Podcast 读取 6.3.0 起新增的结构化日报。

## 定时生成与语音测试

1. 打开「管理员设置 → AI 服务 → Podcast」，在「Podcast 语音设置」填写本部署的服务地址、模型、语言、音色、语速和鉴权。配置保存在当前实例的 Podcast 专用记录里。点击「测试」可用已保存的设置合成短句，定时开关关闭时也能测试。容器镜像包含 FFmpeg 和 FFprobe。若连接自己管理的私网 TTS，可在部署时设置 `AI_ALLOW_PRIVATE_ENDPOINTS=1`。
2. 设置每日生成时间并开启 Podcast。到点后按服务端 `TZ` 读取上一日的已定稿结构化日报，单集标题和开场日期也使用同一时区。同一日报日期共用一条节目记录。`.env` 的 `PODCAST_GENERATE_AT=07:00` 提供首次配置的默认时间。
3. 单集标题按播出日期使用 `YYMMDD-RayNews全球每日新闻总结`。AI 在同一次请求中生成口播稿和单集简介。简介按实际栏目各写一段，服务端沿用日报的重要性排序，为每条新闻保留一则最多 10 个字符的短语。模型未给出有效短语时，十字以内的原标题可直接使用，其余提示读者查看当日日报。服务端加上日报日期和栏目名称，发布时写入 RSS。

容器从固定版本的 FFmpeg 源码构建音频子集，保留 MP3、常用 PCM/ADPCM WAV、内部 FLAC、混音和响度校验。最终镜像携带 `ffmpeg`、`ffprobe` 和 MP3 编码库 `libmp3lame0`，编译工具只在构建阶段使用。源码版本、SHA-256 与编译参数记录在 `Dockerfile`。 [FFmpeg 7.1.6 源码](https://ffmpeg.org/releases/ffmpeg-7.1.6.tar.xz) · [FFmpeg 许可证](https://ffmpeg.org/legal.html)

## 音乐与持久化

将背景音乐放在 `DATA_DIR/podcast/assets/background/`。默认 Compose 项目中的宿主机路径是 `./data/podcast/assets/background/`。目录直接放 MP3 或 WAV，进程需要读取权限。节目开启随机背景音乐时，每期首次生成随机选择一首，保存在该期任务记录中。重试和修订沿用已选曲目。目录为空时生成纯口播节目。背景音乐的平均电平与旁白对齐。说话时按 `background_volume` 压低，默认 12%。短音乐循环至节目结束，并在开头和结尾淡入淡出。

若要通过节目配置接口指定单独的片头、转场或片尾，将素材放在 `DATA_DIR/podcast/assets/`，再更新 `assets` 中对应的文件名。

节目数据库、段落与成品都在 `DATA_DIR/podcast/`。备份和迁移时保留整棵目录。语音段落的合成结果按文本和现有音色配置复用。合成失败可从期次管理重试，已发布版本保留可用。时长超出范围时保留可播放的试听，管理员可查看实测秒数与失败原因。每日任务只等待指定的上一期日报，超过等待窗口后会显示失败。

## RSS 与平台认领

1. 在 Cloudflare 创建 R2 Standard 存储桶。为该桶创建具有 Object Read & Write 权限的 R2 API Token，记下 S3 API 地址、Access Key ID 和 Secret Access Key。 [R2 鉴权](https://developers.cloudflare.com/r2/api/tokens/)
2. 在「管理员设置 → AI 服务 → Podcast → Spotify 发布设置」保存 S3 API 地址、存储桶名和密钥，点击「测试 R2」。测试上传、读取并清理独立的临时 MP3。密钥留空保存时保留原值。
3. 测试通过后，给桶绑定公开 HTTPS 自定义域名并填入 RayNews。再次测试可验证公开域名上的分段读取。同时设置 `RAYNEWS_PUBLIC_URL` 和公开封面地址。RSS 默认用部署环境里的 `RAYNEWS_ADMIN_EMAIL` 作为认领邮箱，首集发布后会公开显示。也可在发布设置填写专用邮箱。 [绑定自定义域名](https://developers.cloudflare.com/r2/buckets/public-buckets/) · [RSS 邮箱验证](https://support.spotify.com/us/creators/article/adding-your-email-address-to-your-rss-feed/)
4. 配置齐全后，新生成的定时节目通过 15–20 分钟时长校验，便会自动上传到 R2。服务端验证公开 MP3 的分段读取，再更新 R2 上固定的 `/podcast/feed.xml`。公开 RSS 验证通过后清理本地成品和语音缓存。上传或验证失败时保留本地成品，后台稍后重试。若使用 Cloudflare 的 UA 拦截规则，将媒体子域名的 `/podcast/feed.xml` 的 `GET` 和 `HEAD` 加入例外。
5. 第一集发布后，在 Spotify for Creators 选择「已有节目 → 在其他平台托管」，提交发布设置中显示的 R2 RSS 地址并完成邮箱验证。后续 Spotify 读取同一个 RSS。 [Spotify 认领流程](https://support.spotify.com/us/creators/article/claiming-your-podcast-on-spotify-for-creators/)

RSS 只包含已发布版本。同集修订保留 GUID，发布新版本时更新音频 URL。已发布的音频链接保存在对应版本中，后续修改桶或域名设置时，历史节目继续使用发布时的地址。 [Apple Podcasts RSS 要求](https://podcasters.apple.com/support/823-podcast-requirements)

## 验收与回放

以历史 `news.db` 导出、原始方案附件及独立的服务端 AI 配置 JSON 执行回放。脚本从只读数据库复制数据，在临时副本重跑 12 月 16 日至 22 日的日报，保留原发布窗口，报告已知重复、阶段边界、各日选题和复核指标。另提供 `--podcast-dir` 和 `--tts-config` 可生成七期私有 MP3。

```sh
python scripts/replay_digest_podcast.py /path/to/news.db /path/to/方案.md \
  --ai-config /path/to/system-ai.json --report /path/to/report.json \
  --podcast-dir /path/to/private-preview --tts-config /path/to/tts.json
```

回放时使用仅在验收环境可读的服务配置文件。日报复核预算可通过 `DIGEST_REVIEW_NEIGHBORS`、`DIGEST_REVIEW_PAIRS`、`DIGEST_REVIEW_BATCH`、`DIGEST_REVIEW_CALLS`、`DIGEST_REVIEW_WORKERS`、`DIGEST_REVIEW_REQUEST_SECONDS` 和 `DIGEST_REVIEW_SECONDS` 配置。适合用回放结果一并比较候选覆盖、合并准确率与耗时。

本地使用模拟事件、OpenAI 兼容的测试语音接口和 FFmpeg 生成了一期 1,021.248 秒的试播，共 19 条，含政经、科技和商业三栏及背景音乐。正式七期回放仍需要历史数据库和实际使用的 AI/TTS，真实频道的首次发布及 Spotify 验证由上线验收执行。

另用部署的 Kokoro 服务复测同一组合成语料。配音参数为 `z`、`zf_001(0.5)+zf_022(0.5)`、语速 `1.3`，音量沿用平台默认。实测 954.768 秒，共 38 条，包含三栏与测试背景音乐。试播经过完整 MP3 解码，保留在私有验收环境。

## 口播调优与混音

写稿时将每句控制在一个信息点，用标点预留换气。服务端保留逐字稿，另准备给 Kokoro 的纯文本，将日期、时间、金额、比例、单位、版本号和缩写转为适合普通话朗读的形式。优先整句分段，长句在分句边界切开。节目可用 `lexicon` 设置人名、品牌和缩写的读法。 [Microsoft 语音标记的读法说明](https://learn.microsoft.com/azure/ai-services/speech-service/speech-synthesis-markup-pronunciation) · [ElevenLabs 文本规范化与停顿](https://elevenlabs.io/docs/overview/capabilities/text-to-speech/best-practices)

混音前测量旁白有效部分与背景音乐的平均电平。留白处把音乐校准到与旁白相近的电平，继续播报前平滑压低。片头留出约 2.4 秒、片尾留出约 2.8 秒让音乐独立播放。混音使用各段有效语音的时间范围，句内短暂停顿保持底乐音量。成品做淡入、淡出和峰值限制。 [FFmpeg 音量检测和混音](https://ffmpeg.org/ffmpeg-filters.html)

### 播报台本、品牌名与新闻间隔

节目编排使用固定的英文品牌声标、中文欢迎词、栏目转场和收束词。文本模型按主持人直接播读的视角写各条正文。估计、指控、测评和待签署事项保留具体机构、当事人或进度，稿件校验会拦截「根据日报」「日报称」等转述稿件的开场。同一栏目内的两条新闻之间留白 1.5 秒，栏目之间留白 3 秒。合成时扣除 TTS 片段已有的句头和句尾静音。背景配乐在留白中抬升，章节位置与时长按混音后的片段计算。

品牌声标与中文主持词使用同一套已配置的音色和语速。英文名字在合成文本里拆为 `Ray News` 并为两个英文单词留短停，稿件仍显示 `RayNews`。其他品牌名和缩写可通过 `lexicon` 指定读法。若需要使用录制好的声标，可将 WAV 或 MP3 放到 `DATA_DIR/podcast/assets/`，在高级设置里显式配置 `assets.brand`。 [Kokoro 中英文语音工具链](https://github.com/hexgrad/kokoro/blob/main/kokoro/__main__.py)

### 母带响度和展示样片

成品混音使用 FFmpeg 两遍响度归一化，目标为 −16 LUFS。编码后复测整体响度及真峰值，允许的响度范围为 −17 至 −15 LUFS，真峰值最高为 −1 dBTP。片头、口播和已经做好的音乐起伏一起进入母带。 [Apple Podcasts 音频要求](https://podcasters.apple.com/support/893-audio-requirements) · [FFmpeg 响度归一化](https://www.ffmpeg.org/ffmpeg-filters.html#loudnorm)

对外展示的试听样片使用开头约三分钟和完整片尾，在自然停顿处剪接，按同样的响度标准导出。

### 主持词和段内停顿

欢迎词将星期读作「周一」「周二」等口语表达，说完日期和星期后留出约 0.8 秒，再进入「接下来」。长新闻优先按完整句子拆成较短的句组，组间留约 0.55 秒。英文品牌声标和 `Bye bye!` 单独合成，Kokoro 使用英文发音规则、相同音色和语速。音频拼接会扣除 TTS 已生成的起止静音，配乐在段内停顿时保持口播下的音量。
