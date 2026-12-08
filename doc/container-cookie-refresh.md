# 容器内续期平台 Cookie

Bot 在启动后读取 `data/config/cookie_refresh.yaml`。在生产容器内是 `/app/data/config/cookie_refresh.yaml`，通过原有 `data` 挂载持久化。首次迁移时先上线镜像，等旧的宿主机刷新任务退出后再启用容器调度。

```yaml
platforms: [youtube, instagram, threads, facebook]
interval_seconds: 180
jitter_seconds: 420
failure_cooldown_seconds: 3600
```

每个平台启动独立的无头 Chromium，复用同一个标签页。首次打开目标页面，后续调用浏览器的 `page.reload()`。YouTube 在登录后保留历史记录页。浏览器配置存放于 Compose 的 `cookie-browser` 卷，容器重建后继续使用。

凭据来自同目录 `platform_config.yaml` 各平台的第一条可用 Cookie。首次使用配置或手动更新 Cookie 时，浏览器载入新的 Cookie。运行期间由浏览器维护登录状态，只有网页确认登录后，容器才向应用配置写回 Cookie。新配置随下次读取生效。缺少登录 Cookie 时记录 `missing_session`，该平台等待配置。

Facebook 使用自己的 `c_user` 和 `xs`。Instagram 与 Threads 分别使用对应网站的会话。登录过期、遇到验证码或平台无法确认账号时，使用该网站的浏览器正常登录后在服务器上更新对应 Cookie。刷新器依靠已有会话续期。

`cookie_refresh_status.json` 保存结果和下次可试时间。浏览器、状态文件和配置随 Bot 所在容器一起管理，镜像里只有代码和浏览器依赖。上一次写入前的配置保存在 `platform_config.before-cookie-refresh.yaml`。

回退时先暂停容器刷新（配置改为 `platforms: []`，等待正在执行的一轮退出），再启用宿主机的 `yt-cookie-refresh.timer`。
