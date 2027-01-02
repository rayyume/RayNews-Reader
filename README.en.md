# RayNews Reader

A lightweight self-hosted AI news reader built on Telegram

<p align="center">
  <a href="README.md">🇨🇳 中文</a> | <b>🇺🇸 English</b>
</p>

An AI-powered self-hosted news reader: it pulls news from a public Telegram channel and serves it as a responsive web app and PWA, with an optional AI API for summaries, translation, daily digests, text-to-speech and podcast generation.

> **⚠️ Prerequisite: RayNews only reads a public Telegram channel — it does not push RSS content into one.**
> First set up a public channel, then use [RSS-to-Telegram-Bot](https://github.com/Rongronggg9/RSS-to-Telegram-Bot), another bot, or manual posts to turn your news sources into channel messages. RayNews reads from that channel.

RayNews includes a [native iOS client](iOS/README.md) for iOS 26 and later. A prebuilt [unsigned IPA](iOS/build/RayNews-1.0-4-unsigned.ipa) is included: sign it yourself with AltStore, SideStore, Sideloadly or similar and install — no local build required. You can also open the [RayNews project](iOS/RayNews/RayNews.xcodeproj) in Xcode. Account binding requires the [matching server update](docs/ios-server-adaptation.md). Public reading remains available on older sites.

## Preview

<table>
  <tr>
    <td align="center"><img src="docs/screenshots/home.webp" alt="Home: categories and article list" width="100%"><br><sub>Home · categories and list</sub></td>
    <td align="center"><img src="docs/screenshots/article.webp" alt="Article view: AI summary and body" width="100%"><br><sub>Article · summary and body</sub></td>
  </tr>
  <tr>
    <td align="center"><img src="docs/screenshots/tts.webp" alt="Text-to-speech player" width="100%"><br><sub>Text-to-speech · plays while generating</sub></td>
    <td align="center"><img src="docs/screenshots/share.webp" alt="Share image: poster with summary and QR code" width="100%"><br><sub>Share image · poster generation</sub></td>
  </tr>
</table>

## Features

### Reading

- **Fetching**: new articles arrive automatically every 15 minutes, and you can refresh on demand
- **Full text**: extracts full articles from Telegraph and similar pages; WeChat article links are fetched on a best-effort basis
- **Filtering**: browse by publisher and by your own categories, with publishers and categories managed separately
- **Search and paging**: search titles, sources and summaries, with cached results marked when you are offline
- **Swipe navigation**: swipe left or right on the home page to switch categories; the current one stays until the next is ready
- **Favorites**: save articles and have them sync across your logged-in devices
- **iOS devices**: starting with 6.5.0, sign in to the [native iOS client](https://github.com/rayyume/RayNews-Reader/blob/iOS/iOS/README.md) over HTTPS. Each new device triggers an in-app alert. Revoke a device in the web app under User Settings → Account → Linked Devices. See the [server upgrade guide](docs/ios-server-adaptation.md) (Chinese).
- **Sharing**: share a link, or generate a share image with title, source, summary and QR code
- **Image cache**: article images are cached server-side; images of favorited articles are kept permanently and never evicted
- **Themes and offline**: light, dark or system theme, installable as a PWA, and previously read content stays available offline

### AI

The server-side API is configured once by the administrator and granted per user; each user decides whether to display the result.

- **Summary**: a key-points summary for each article
- **Title shortening**: long headlines compressed into a short title
- **Translation**: English titles and bodies translated into Chinese, original and translation shown independently
- **Daily digest**: a daily roundup of the previous day's news, delivered in-app, by email, or both
- **Text-to-speech**: reads the title, summary and body aloud, with segmented streaming, playback speed, previous/next article and background playback
- **Daily podcast**: turns the previous day's digest into an episode — AI script, synthesized speech (your own TTS service required), optional background music and chapters; preview it, then publish to Cloudflare R2 with an RSS feed ready for Spotify and other podcast apps

## Daily podcast

Once enabled, RayNews turns each day's digest into a Mandarin podcast episode — AI script → speech synthesis → background music → published to your Cloudflare R2 bucket, with an RSS feed any podcast app (Spotify, Apple Podcasts and others) can subscribe to.

Example: [Spotify](https://open.spotify.com/show/1kCI9FUmJ3xoecslAhXDSA) [Apple Podcasts](https://podcasts.apple.com/us/podcast/id6852955112) [RSS feed](https://raynews-podcast.rayyu.me/podcast/feed.xml)

<p><a href="https://open.spotify.com/show/1kCI9FUmJ3xoecslAhXDSA"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/spotify-podcast-badge-dark.png"><img src="docs/assets/spotify-podcast-badge.png" alt="Listen on Spotify" width="165"></picture></a> <a href="https://podcasts.apple.com/us/podcast/id6852955112"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/apple-podcasts-badge-dark.svg"><img src="docs/assets/apple-podcasts-badge.svg" alt="Listen on Apple Podcasts" width="165"></picture></a></p>

See the [digest and podcast guide](docs/digest-podcast.md) for setup.

## Quick Start

You need Docker with Docker Compose, and a public Telegram channel that already contains news posts (see the prerequisite above).

```bash
git clone https://github.com/rayyume/RayNews-Reader.git
cd RayNews-Reader
cp .env.example .env
```

Fill in at least these two values in `.env`:

```dotenv
TELEGRAM_CHANNEL_URL=https://telegram.me/s/your_public_channel
RAYNEWS_PUBLIC_URL=https://news.example.com
```

Then start it:

```bash
docker compose up -d
```

Open `http://<server-address>:8090`. The web app is available immediately; the first fetch runs in the background, so article lists may be empty for a moment.

**The first account to sign up becomes the administrator.** Later users register with an invite code and need the administrator to grant AI permissions.

## Configuration

The two values above are required; everything else is optional.

| Variable | Default | Description |
|----------|---------|-------------|
| `TZ` | `Asia/Shanghai` | Container timezone, also the schedule timezone for daily digests |
| `RAYNEWS_SECRET` | generated | Token signing key; generated and stored in `/app/data` when unset |
| `DATA_DIR` | `/app/data` | Data directory |
| `RESEND_API_KEY` | empty | With a sender address, enables invite codes, signup notices, device alerts and daily digest mail |
| `RAYNEWS_ADMIN_EMAIL` | first admin's email | Receives invite requests, signup notices and cleanup results |
| `RAYNEWS_FROM_EMAIL` | Empty | Required for email delivery. Use a verified domain |
| `IMAGE_CACHE_MAX_MB` | `5120` | Image cache size limit; favorited articles' images are excluded |
| `TTS_WORKERS` | `2` | Number of simultaneous speech jobs (1–8) |
| `TTS_CACHE_MAX_MB` | `256` | Temporary audio size limit (64–2048) |
| `TTS_REQUEST_TIMEOUT_SECONDS` | `300` | Per-request synthesis timeout |
| `HTTP_PROXY` / `HTTPS_PROXY` | empty | Proxy used when fetching articles and images |
| `CUSTOM_HEAD_HTML` / `CUSTOM_FOOTER_HTML` | empty | Custom HTML injected into the page, e.g. analytics |

The AI endpoint, model and key are not environment variables — the administrator sets them in the UI. **See [configuration reference](docs/configuration.en.md) for the full variable list and advanced tuning.**

## Usage

### Administrator

Open **Admin settings** and work through three steps:

1. **Sources**: review fetched publishers, set categories, merge or delete publishers and their past articles
2. **AI service**: enter the endpoint, model and key, then enable summaries, titles, translation, daily digest and text-to-speech individually
3. **Users**: grant each regular user the five permissions — summary, title shortening, translation, daily digest, TTS

Other common tasks:

- **Digest settings**: On a new installation, set weights totaling 100% under **Sources → Category template** before enabling the digest under **AI service → Daily digest**. Upgrades distribute the initial weights evenly across enabled categories.
- **Resources and cleanup**: check resource usage and temporary audio size under **System maintenance**, and delete historical articles by date
- **Invites**: generate invite codes for new users; the first account to register becomes the administrator
- **Podcast**: configure voice synthesis, background music, the daily generation time and Spotify publishing (Cloudflare R2 bucket and public domain) under **AI service → Podcast**; once the first episode is published, submit the RSS URL to Spotify for Creators

### Regular user

- **Enable features**: turn on each granted feature under **User settings → AI features**
- **Text-to-speech**: tap the speaker before the summary button in an article to start; a spinning disc appears bottom-right, tap it to open the player with pause, seek, speed and previous/next controls; returning to the list or browsing other articles does not stop playback
- **Daily digest**: in-app notices live under **Avatar menu → My notifications**; email delivery is enabled separately under **User settings → Notifications**
- **Theme**: switch light, dark or system under **User settings → Theme**

## Permissions

There are only two roles: regular user and administrator.

| Capability | Anonymous | User | Admin |
|------------|-----------|------|-------|
| Read articles | First 3 on the home page only | ✓ | ✓ |
| Search, paging, favorites, manual refresh | — | ✓ | ✓ |
| AI summaries, translation, digest, TTS | — | Granted per feature and switched on | ✓ |
| Theme, notifications and AI display settings | — | ✓ | ✓ |
| Manage publishers, AI service, users and cleanup | — | — | ✓ |

## Images and Updates

`docker-compose.yml` builds the current source with `build: .` by default. To use prebuilt images instead, comment out `build` and set:

```yaml
image: ghcr.io/rayyume/raynews:latest   # stable
image: ghcr.io/rayyume/raynews:dev      # development
```

Updating:

```bash
docker compose pull && docker compose up -d
```

## Data and Backup

```yaml
volumes:
  - ./data:/app/data
```

`/app/data` holds the article database, users and AI settings, the login secret, avatars, the image cache and fetch state. **Keep the whole directory when upgrading or recreating the container** — backing it up is backing up RayNews. Temporary audio lives inside the container, never in `/app/data`, and needs no backup.

## Upgrading to 6.3.1

- Before upgrading, set both RESEND_API_KEY and RAYNEWS_FROM_EMAIL for email delivery. A missing sender stops all email, including invitation requests and daily summaries.
- If direct image retrieval fails, RayNews sends the image URL to wsrv.nl by default. Set RAYNEWS_WSRV_FALLBACK=false to disable this fallback.
- Podcast speech recognition tuning defaults to off. Save a separate ASR endpoint, key and model, then test word timestamps before enabling it. Existing ASR profiles keep `sensevoice` on upgrade.

## Upgrading from v5

Back up the whole `/app/data` directory first. After upgrading:

- Existing users receive all five AI permissions once; regular users created later start with none and must be granted access
- Existing translation, summary and title display preferences are kept; the old title toggle becomes separate translation and shortening switches
- Existing users keep the daily digest enabled with their subscription choices; text-to-speech starts disabled
- AI summaries, translations and titles generated under v5 remain available, governed by the new permissions and switches

See [architecture and migration notes](docs/architecture.md) for details.

## Roadmap

### Short term

- [x] Publisher categories
- [x] Best-effort full text for WeChat articles
- [x] Favorites
- [x] Automatic English title and body translation
- [x] Custom AI endpoints
- [x] Daily digest and text-to-speech
- [ ] User-selected visible publishers
- [ ] New-article notifications for followed publishers

### Long term

- [ ] Bundled [RSStT](https://github.com/Rongronggg9/RSS-to-Telegram-Bot) integration, no separate deployment
- [ ] Keyword filtering
- [x] News podcast generation
- [x] Native iOS client ([iOS branch](https://github.com/rayyume/RayNews-Reader/tree/iOS/iOS))

## License

MIT
