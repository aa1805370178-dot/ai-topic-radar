# 手动获取平台凭证

> **合规提示**　仅使用个人合法授权的凭证进行低频测试，遵守目标平台《用户服务协议》、`robots.txt` 和适用法律。[完整免责声明](../DISCLAIMER.md)

打开本机仪表盘，点击顶部的平台认证标记，选中对应平台，点击「手动配置」。保存后点击「验证」。平台标记会显示未配置、待验证、已验证或验证失败。一个平台验证可用时，具体搜索、榜单和作品接口仍受账号权限与平台频控影响。

## 从自己的网页登录获取 Cookie

1. 在 Chrome 或 Edge 打开对应平台，用自己的账号正常登录。刷新一次页面并确认头像或账号入口出现。
2. 按 `F12` 打开开发者工具，选择 **Application（应用）→ Storage（存储）→ Cookies**，找到下文对应域名。macOS 也可以用 `Option+Command+I` 打开开发者工具。
3. 按下列字段逐一复制 **Value**，组成一行 `名称=值; 名称=值`。保留浏览器里的原始值，包括诸如 `%2C` 的转义。若找不到必需字段，检查选中的域名并重新登录。
4. 在本机面板的 **Cookie** 字段粘贴这行内容。只粘贴值行，省略 `Cookie:` 前缀、引号和任何其他请求头。

也可以在面板选择 Chrome 或 Edge，点击「导入 Cookie」。系统或浏览器禁用本地导入时，使用上述手动步骤，或使用下面的独立浏览器登录。

## B站

1. 登录 [Bilibili](https://www.bilibili.com/)。
2. 在 `bilibili.com` 对应的 Cookie 表查找 `SESSDATA`、`bili_jct`、`DedeUserID`。
3. 按下列格式填入 B站的 **Cookie**，保存并验证。

   ```text
   SESSDATA=<你的值>; bili_jct=<你的值>; DedeUserID=<你的值>
   ```

## 微博

登录验证、搜索和作品详情使用移动站，热搜直连使用网页版。登录验证通过只说明所测渠道有效。热搜返回 403 时，面板分别列出直连状态和实际接替的镜像。浏览器同步或导入时，两个站点分别保存会话，避免同名字段互相覆盖。旧版单行记录和手动配置保持兼容，旧数据无法恢复每个字段的原始域名，下次正常同步时才启用分站保存。

1. 登录 [微博网页版](https://weibo.com/)。在 `weibo.com` 或已登录的 `m.weibo.cn` 查看该会话的 Cookie。
2. 复制 `SUB` 和 `SUBP`，找到 `XSRF-TOKEN` 时也一并复制。保持字段来自同一次登录会话。
3. 在微博的 **Cookie** 保存并验证。

   ```text
   SUB=<你的值>; SUBP=<你的值>; XSRF-TOKEN=<你的值>
   ```

**可选的开放 API**

1. 用自己的账号登录微博开放平台，完成开发者注册和账号要求的验证，在应用管理中创建或选中已授权的应用。[微博开放平台](https://open.weibo.com/)
2. 在对应数据服务的应用详情中获得 `app_id` 和 `app_secret`。雷达使用 `open-im.api.weibo.com` 的智搜换取令牌与数据接口。请在应用权限中确认已开通相应能力。通用 OAuth 应用可能需要另外申请该能力。
3. 在面板的微博 **App ID**、**App Secret** 中填写并验证。如果应用权限不足，可继续使用自己的网页登录。

## 抖音

1. 登录 [抖音网页版](https://www.douyin.com/)。
2. 在 `douyin.com` 对应的域查看登录请求使用的 Cookie。可用开发者工具 **Network（网络）→ 刷新 → 选择发往 douyin.com 的同源请求 → Request Headers（请求标头）→ Cookie**，只复制 `Cookie` 的值行。登录票据会随浏览器会话变化。
3. 粘贴到抖音 **Cookie** 并验证。浏览器搜索页要求登录或 Cookie 很快失效时，可使用下文的 Playwright 登录。

**可选的开放 API**

抖音开放平台的热点榜（`hotsearch`）权限通常要求企业主体认证及应用审批，具体以应用控制台为准。平台已公告停止移动和网站应用新申请这项权限，并分批回收已开通的权限。[主体认证要求](https://developer.open-douyin.com/docs/resource/zh-CN/developer/join/join-into-developer-platform) · [热点数据权限调整公告](https://developer.open-douyin.com/forum/bulletin/post/672d828be9f6234d658c8dd2)

个人用户可使用公开热榜、在面板中手动钉选作品 URL，或使用 TikHub。已有合规来源的指标可以通过 `POST /api/topics/{id}/ingest` 或 Agent 工具 `radar_ingest_metrics` 写入，无需为写入配置抖音凭证。[外部写入说明](AGENT_SETUP.md#写入外部观测)

1. 在抖音开放平台完成开发者注册，创建支持目标能力的应用。
2. 在「控制台 → 设置 → 应用信息 → 应用基础信息」复制 **Client Key** 和 **Client Secret**，并在控制台申请对应的热点榜与热点关联视频接口权限。[抖音开放平台通用参数](https://developer.open-douyin.com/docs/resource/zh-CN/dop/develop/openapi/common-params)
3. 在面板把 `client_key` 填入 **App ID**，把 `client_secret` 填入 **App Secret**。雷达通过应用凭证获取服务端令牌。部分权限需要平台审批，开放接口的数据覆盖也因应用而异。[应用授权调用凭证](https://developer.open-douyin.com/docs/resource/zh-CN/mini-app/develop/server/basic-abilities/interface-request-credential/non-user-authorization/get-client_token)

## 小红书

1. 登录 [小红书网页版](https://www.xiaohongshu.com/explore)。
2. 在 `xiaohongshu.com` 对应的域查找 `a1` 和 `web_session`。
3. 填入小红书 **Cookie** 并验证。若搜索只返回公开页或登录状态过期，可使用下文的 Playwright 登录重新同步。

   ```text
   a1=<你的值>; web_session=<你的值>
   ```

## 抖音或小红书的 Playwright 登录

1. 在面板选中平台，点「打开浏览器登录」。它使用本项目的独立浏览器配置目录。
2. 在打开的窗口扫码或按平台提示完成常规登录，确认页面已经显示自己的账号。
3. 回到本地面板，点「保存并同步 Cookie」。雷达保存该域名的 Cookie 并尝试验证。登录过期后可重新打开窗口同步。
4. 电脑缺少可用的 Chrome 或 Edge 时，在已激活的 `.venv` 中运行 `python -m playwright install chromium`，然后重试。Linux 若缺少浏览器系统组件，请按 Playwright 的提示补齐系统依赖。[Playwright 浏览器安装](https://playwright.dev/python/docs/browsers)

## TikHub（可选）

1. 注册 TikHub API 账户并验证邮箱。登录控制台，在 **API Settings → API Keys** 创建单独的 API Key。[TikHub API 控制台](https://user.tikhub.io/) · [TikHub 帮助](https://tikhub.io/faq)
2. 复制 Key，在面板的 TikHub 卡片点「手动配置」，填入 **TikHub Token**，保存并验证。
3. 核对所选接口的配额和计费。启用备用渠道后，采样可能在主渠道不可用时使用额度。

## 本地存储与环境变量

| 平台 | 环境变量 |
| --- | --- |
| B站 | `RADAR_BILIBILI_COOKIE` |
| 微博 | `RADAR_WEIBO_COOKIE`、`RADAR_WEIBO_APP_ID`、`RADAR_WEIBO_APP_SECRET` |
| 抖音 | `RADAR_DOUYIN_COOKIE`、`RADAR_DOUYIN_APP_ID`、`RADAR_DOUYIN_APP_SECRET` |
| 小红书 | `RADAR_XIAOHONGSHU_COOKIE` |
| TikHub | `RADAR_TIKHUB_TOKEN`，兼容 `TIKHUB_API_KEY` |

环境变量需提供给实际运行雷达的进程。面板保存的同名字段优先。Windows 计划任务和 cron 使用各自的进程环境，建议通过本地面板为这些任务保存凭证。

- 仪表盘默认只监听 `127.0.0.1`。本地凭证文件 `data/secrets.json` 为明文，`data/browser_profiles/` 包含网页登录状态，应限制当前用户访问并排除在共享与版本控制之外。
- Agent 接口仅返回配置状态、验证结果和完全掩码。服务使用时会把凭证发送给所选的平台端点；TikHub Key 仅用于自己的 TikHub API 请求。平台 Cookie、密钥或完整请求标头应留在本机，不要粘贴到聊天、工单、截图或插件配置中。
- 凭证过期时重新登录并保存。怀疑泄露时，从服务商控制台撤销密钥或注销相应会话，再更新本地配置。清理浏览器档案前先关闭相关窗口。
