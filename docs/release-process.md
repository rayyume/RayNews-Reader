# 版本号与镜像发布约定

`VERSION` 和 `BETA_REVISION` 两个文件由 `Dockerfile` 写入页面页脚与 `sw.js`（`FULL_BUILD_VERSION`、`FULL_VERSION`），决定用户看到的版本号。构建和发版都按本文执行。

## 两个文件

- **`VERSION`**：用户可见版本，如 `6.3.0`。带功能的正式版才递增；hotfix 不改。
- **`BETA_REVISION`**：`dev` 的 beta 序号。`main` 上永远是 `0`。

## 规则

1. **只在构建 beta 镜像之前递增 `BETA_REVISION`**：`dev` 上的 `BETA_REVISION` 就是「下一个要构建的 beta 编号」，构建镜像前 +1，构建后不再动。
2. **正式版 / hotfix 发版不消耗 beta 编号**：发版时 `main` 写 `0`；`dev` 重置回 `main` 后保持当前的 beta 编号，**不要顺手 +1**。
3. **不构建镜像的提交不要动 `BETA_REVISION`**（文档同步、测试修复等）。之前每轮同步文档都 +1，结果下一个 beta 从 2 起步、镜像 tag 与页脚差一位。
4. 新版本开始开发时，在 `dev` 的功能提交里同时写 `VERSION=X.Y.Z` 和 `BETA_REVISION=1`。
5. `BETA_REVISION` 必须与镜像 tag `vX.Y.Z-beta.N` 里的 `N` 一致，也与页脚 `vX.Y.Z-beta.N-<sha>` 里的 `N` 一致。

## Git tag

- 正式版：`vX.Y.Z`（annotated tag：`git tag -a`），`main` 上 `VERSION=X.Y.Z`、`BETA_REVISION=0`。
- hotfix：`vX.Y.Z-hotfix.N`（`VERSION` 不变），同样是 annotated tag；每次 hotfix 在 `main` 上合并 `dev` 后把 `BETA_REVISION` 归 `0`。
- `dev` 不打 git tag，只有镜像 tag。

## 镜像构建

正式版 / hotfix（在 `main` 上）：

```
COMMIT_SHA=$(git rev-parse --short HEAD)
docker buildx build --builder multiarch --platform linux/amd64 \
  --build-arg FULL_VERSION_OVERRIDE="vX.Y.Z" --build-arg COMMIT_SHA=$COMMIT_SHA \
  -t ghcr.io/rayyume/raynews:latest \
  -t ghcr.io/rayyume/raynews:vX.Y.Z \
  [-t ghcr.io/rayyume/raynews:vX.Y.Z-hotfix.N] --push .
```

beta（在 `dev` 上，不带 `FULL_VERSION_OVERRIDE`，页脚由 `VERSION` + `BETA_REVISION` 生成）：

```
COMMIT_SHA=$(git rev-parse --short HEAD)
docker buildx build --builder multiarch --platform linux/amd64 \
  --build-arg COMMIT_SHA=$COMMIT_SHA \
  -t ghcr.io/rayyume/raynews:dev \
  -t ghcr.io/rayyume/raynews:vX.Y.Z-beta.N --push .
```

## 发版顺序

1. `dev` 功能完成并通过全量测试 → 合并进 `main`（`--no-ff`），`main` 的 `BETA_REVISION` 归 `0`，打 annotated tag 并推 `main` 与 tag。
2. 构建正式镜像（`latest` + `vX.Y.Z` / `vX.Y.Z-hotfix.N`）。
3. `dev` `reset --hard main`，把 `BETA_REVISION` 放回当前 beta 编号，force push。
4. 准备下一个 beta 镜像时再递增 `BETA_REVISION`，构建 `dev` + `vX.Y.Z-beta.N`。
5. Release：标题只用版本号（`vX.Y.Z`），正文首行 `# Release Notes vX.Y.Z`；先建草稿，审批后 `--draft=false --latest`。
6. hotfix 发布后更新已发布版本的正文：hotfix 内容并入原章节，不单列章节；正文只写用户可感知的变化，测试数取最后一次全量测试结果。
