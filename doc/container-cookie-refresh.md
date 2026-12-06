# 容器内续期平台 Cookie

Bot 在启动后读取 `data/config/cookie_refresh.yaml`。在生产容器内是 `/app/data/config/cookie_refresh.yaml`，通过原有 `data` 挂载持久化。首次迁移时先上线镜像，等旧的宿主机刷新任务退出后再启用容器调度。

```yaml
platforms: [youtube, instagram, threads, facebook]
interval_seconds: 180
jitter_seconds: 420
failure_cooldown_seconds: 3600
```

每轮启动一个无头 Chromium，每个平台一页，浏览器上下文独立。凭据从同目录 `platform_config.yaml` 各平台的第一条可用 Cookie 读取。容器只在网页确认原会话后写回，配置变更随下一次平台配置读取生效。轮到无登录态的平台时记录 `missing_session`，标签页等待种子。

Facebook 使用自己的 `c_user` 和 `xs`。Instagram 与 Threads 分别使用对应网站的会话。登录过期、遇到验证码或平台无法确认账号时，使用该网站的浏览器正常登录后在服务器上更新对应 Cookie。刷新器依靠已有会话续期。

`cookie_refresh_status.json` 保存结果和下次可试时间。浏览器、状态文件和配置随 Bot 所在容器一起管理，镜像里只有代码和浏览器依赖。上一次写入前的配置保存在 `platform_config.before-cookie-refresh.yaml`。

回退时先暂停容器刷新（配置改为 `platforms: []`，等待正在执行的一轮退出），再启用宿主机的 `yt-cookie-refresh.timer`。
