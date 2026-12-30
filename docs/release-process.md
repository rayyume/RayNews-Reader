# 版本号与镜像发布约定

`VERSION` 和 `BETA_REVISION` 两个文件由 `Dockerfile` 写入页面页脚与 `sw.js`（`FULL_BUILD_VERSION`、`FULL_VERSION`），决定用户看到的版本号。构建和发版都按本文执行。

## 两个文件

- **`VERSION`**：用户可见版本，如 `6.3.0`。带功能的正式版才递增；hotfix 不改。
- **`BETA_REVISION`**：`dev` 的 beta 序号。`main` 上永远是 `0`。

## 规则

1. **只在准备新 beta 镜像时递增 `BETA_REVISION`**。新版本首个 beta 用 1，后续每个新构建先加 1，再提交到 `dev`。重试同一提交时不递增。
2. **正式版 / hotfix 发版不消耗 beta 编号**。发版时 `main` 写 `0`。`dev` 同步 `main` 后恢复发版前的 beta 编号。
3. **不构建镜像的提交不要动 `BETA_REVISION`**（文档同步、测试修复等）。之前每轮同步文档都 +1，结果下一个 beta 从 2 起步、镜像 tag 与页脚差一位。
4. 新版本开始开发时，在 `dev` 的功能提交里同时写 `VERSION=X.Y.Z` 和 `BETA_REVISION=1`。
5. `BETA_REVISION` 必须与镜像 tag `vX.Y.Z-beta.N` 里的 `N` 一致，也与页脚 `vX.Y.Z-beta.N-<sha>` 里的 `N` 一致。

## Git tag

- 正式版：`vX.Y.Z`（annotated tag：`git tag -a`），`main` 上 `VERSION=X.Y.Z`、`BETA_REVISION=0`。
- hotfix：`vX.Y.Z-hotfix.N`（`VERSION` 不变），同样是 annotated tag；每次 hotfix 在 `main` 上合并 `dev` 后把 `BETA_REVISION` 归 `0`。
- `dev` 不打 git tag，只有镜像 tag。

## 镜像构建

由 [Container Image](../.github/workflows/image.yml) 执行。旧的本地发布脚本已移除，勿手动推送相同的镜像标签。首次启用前确认 GHCR 包 `rayyume/raynews` 已授权本仓库 Actions 写入。手动触发需要默认分支 `main` 也包含工作流。

| 操作 | 发布到 `ghcr.io/rayyume/raynews` 的标签（按顺序） |
|---|---|
| 推送正式版注释标签 | `vX.Y.Z`、`latest` |
| 推送热修复注释标签 | `vX.Y.Z-hotfix.N`、`vX.Y.Z`、`latest` |
| 在 `dev` 手动运行 `gh workflow run image.yml --ref dev` | `sha-<短提交号>`、`vX.Y.Z-beta.N`、`dev` |

普通分支推送和 PR 仅运行测试。发布任务在测试前和上传前核对远端状态。正式版和热修复须指向当前 `main` 顶端，版本须与 `VERSION` 一致，不能落后于已有的更高版本标签。手动运行时选错分支会直接报错，Beta 须指向当前 `dev` 顶端。

Beta 发布前两次读取 GHCR 公开镜像元数据。仅当版本标签尚不存在，或已有镜像的 `org.opencontainers.image.revision` 与当前完整提交号一致时允许发布。标签已被其他提交占用时，递增 `BETA_REVISION` 并提交。旧镜像缺少完整提交号时，人工核对并选择未占用的序号。查询失败时先排查网络和读取权限。

工作流复用全量回归测试，构建 `linux/amd64` 镜像，在隔离容器内检查三个服务及页面与 Service Worker 的版本，再推送同一份镜像。多个标签依次更新，任一步失败即停止。查看任务摘要中每个标签的状态和 Digest。推送中断或校验失败时，先在 GHCR 核对该标签的实际状态，再决定是否重试。已推送的标签不会自动回滚。

## 发版顺序

1. `dev` 功能完成并通过全量测试 → 合并进 `main`（`--no-ff`），`main` 的 `BETA_REVISION` 归 `0`，打 annotated tag 并推 `main` 与 tag。
2. 等待对应标签的 Container Image 工作流成功并核对发布结果。
3. 确认没有未合并的开发提交后，将 `dev` 快进到 `main`，把 `BETA_REVISION` 放回当前 beta 编号，提交并推送。
4. 准备下一个 beta 镜像时再递增 `BETA_REVISION` 并在 `dev` 手动触发构建。
5. Release：标题只用版本号（`vX.Y.Z`），正文首行 `# Release Notes vX.Y.Z`；先建草稿，审批后 `--draft=false --latest`。
6. hotfix 发布后更新已发布版本的正文：hotfix 内容并入原章节，不单列章节；正文只写用户可感知的变化，测试数取最后一次全量测试结果。
