# Android 部署与开源依赖

## 安装独立 APK

把 `dist/AI-Radar-0.5.0.apk` 传到手机，在系统文件管理器中打开并点击 **安装**。如果系统询问是否允许从该来源安装应用，按提示为当前文件管理器开启权限，再回到安装界面。支持 Android 8.0 及以上的 ARM64 手机和 x86‑64 模拟器。APK 已包含 Python 3.11、SQLite 支持、HTTPS 证书和时区数据，手机可独立完成发现、采集、归档和可选的 QQ 推送。

1. 打开 **AI 热点雷达**，勾选来源，点 **立即发现热点**。关注词可留空，也可以填最多 3 个词。**补充回访链接**是可选项，每站最多 5 个完整 HTTPS 作品链接，用空格分隔。
2. 在 **每日采集时间** 选择时间，点 **保存并启动**。按手机本地日期采集一次，手动补采可更新当天报告。切换关键词会切到对应的采样历史。旧版升级后需重新勾选来源并开启每日采集。
3. 选中 **推送每日简报到 QQ** 才发送。先完成 Qmsg 个人绑定并填 Key，发群还需绑定并填写群号，最后保存。推送发送事件标题，详情保存在手机。同一手机每天最多一次成功受理。手动采集只写本机文件。

| 来源 | 采集能力 |
| --- | --- |
| B 站 | 直连热门和综合排行，带关注词时额外尝试按发布时间查视频。关键词搜索不可用时仍读取可用榜单。自动回访近期采到的作品，记录评论和播放变化。 |
| 微博 | 凭证可选；未填凭证时自动读取公开热榜快照。可选私信微博龙虾助手发送「连接龙虾」获取 App ID 和 App Secret，以直连微博主榜并按词取智搜摘要与原帖评论数。 [微博凭证说明](https://github.com/wecode-ai/openclaw-weibo) |
| 抖音 | 凭证可选；未填凭证时自动读取公开热榜快照。可选自填已获批 `hotsearch` 的 Client Key 和 Client Secret，以读取上升词、热点榜及相关视频指标。 [抖音热点视频能力](https://developer.open-douyin.com/capacity-center-page/capacity-detail/7180573594794065975) |
| 小红书 | 尝试读取公开发现页的候选和可用计数；公开发现页要求登录时自动回退读取公开热榜快照。 |

日报把实际的昨日增量与新作品「发布后平均评论数」分开。榜位和热度只在同一平台、同一榜内比较。事件归组会保留各原帖和可识别的最大作者贡献。

应用通过 AlarmManager 唤醒每日任务，让 Android JobScheduler 在有网络时采集。Android 12 及以上可选择 **允许按所选分钟唤醒**；系统休眠和省电策略仍可能导致延迟。重启解锁后恢复调度。微博和 QQ 凭证分别使用 Android Keystore 密钥加密，可在应用中单独清除。日报保存为 `每日采集/YYYY-MM-DD.md` 与同名 JSON，JSON 中事件的 `evidence_groups` 按组引用 `works` 的下标。文件位于应用私有目录，卸载会移除本机历史。[Android 闹钟](https://developer.android.com/develop/background-work/services/alarms) · [Android Keystore](https://developer.android.com/privacy-and-security/keystore)

## 从源码构建独立 APK

Android 工程在 `android/`。准备 JDK 17、Android SDK Platform 35、Build Tools 35.0.0 和构建机 Python 3.11。设置 `ANDROID_HOME` 指向 SDK，需要指定 Python 时将 `RADAR_BUILD_PYTHON` 设为解释器完整路径。在 `android/` 运行 `gradlew.bat assembleDebug`（macOS/Linux 用 `sh gradlew assembleDebug`）。首次构建需要联网取得 Gradle、插件与运行时。默认构建只纳入根目录的指定雷达源文件和默认配置，时区 wheel 已随源码提供。

调试签名包输出到 `android/build/outputs/apk/debug/`。正式版本可运行 `assembleRelease` 后用自己的发布签名签署。此次提供的安装包使用 release 构建和本机测试签名，未开启调试；对外发布时应使用自己长期管理的签名。APK 内的 **第三方许可** 包含此次运行时的版权文本。[Android 应用签名](https://developer.android.com/studio/publish/app-signing)

## 使用 Termux 在手机运行脚本

在 Android 手机上从 F-Droid 安装 Termux。需要重启后自动采集时，从同一个来源安装 Termux:Boot，打开一次。两者须使用同一签名来源。把本项目提供的 `ai-radar-termux.zip` 保存到手机下载目录。[Termux 安装说明](https://github.com/termux/termux-app#installation) · [Termux:Boot](https://github.com/termux/termux-boot)

在 Termux 中执行以下命令。系统提示存储权限时允许读取下载目录。程序、密钥和 SQLite 数据库随后都在 Termux 私有目录。

```sh
termux-setup-storage
pkg install python unzip util-linux
mkdir -p ~/ai-radar
cd ~/ai-radar
unzip ~/storage/downloads/ai-radar-termux.zip
python radar.py set-time 08:35 --timezone Asia/Shanghai
python radar.py setup-qq
python radar.py once
sh termux-start.sh
```

首次运行 `once` 会生成 `data/最新简报.md`。最后一条命令持续运行，按 Ctrl+C 停止；在另一个 Termux 会话使用 `tail -f ~/ai-radar/data/watch.log` 查看运行情况。选择 ntfy 时可跳过 QQ 配置，在默认配置下执行 `python radar.py subscribe`，用手机 ntfy 客户端订阅返回的主题。不要公开这个地址。

需要随手机重启恢复时，在 Termux 中执行：

```sh
mkdir -p ~/.termux/boot
cp ~/ai-radar/termux-start.sh ~/.termux/boot/ai-radar
chmod 700 ~/.termux/boot/ai-radar
```

启动脚本对同一项目加锁，并在运行期间申请唤醒锁，会增加耗电。Android 或手机厂商的省电策略仍可能推迟网络访问或终止进程；按需要在系统设置中允许 Termux 后台活动。强行停止后需要重新启动。采集、排序和存储都在手机完成，QQ 投递仍要联网访问 Qmsg。新手机从第一轮建立自己的样本历史。[Android Doze 和 App Standby](https://developer.android.com/training/monitoring-device-state/doze-standby)

## 类似项目和独立 APK 路径

| 项目 | 能解决什么 | 本项目如何使用 |
| --- | --- | --- |
| [TrendRadar](https://github.com/sansan0/TrendRadar) | 已有热榜聚合、定时报告和多渠道推送；上游采用 [GPLv3](https://github.com/sansan0/TrendRadar/blob/master/LICENSE) | 作为功能参考，本项目独立实现 QQ 适配和时间调度 |
| [Termux](https://github.com/termux/termux-app) 与 [Termux:Boot](https://github.com/termux/termux-boot) | 手机上运行 Python；开机启动脚本 | 用户从上游安装这两个应用，按各自上游的 GPLv3 条款分发 |
| [Chaquopy](https://github.com/chaquo/chaquopy) | Android Gradle 插件可将 Python 解释器、标准库和所需 Python 包随 APK 分发，支持 arm64-v8a | 单 APK 可复用现有采集、排序、SQLite 和 QQ 代码；SDK 项目使用 MIT 许可证 |
| [AndroidX WorkManager](https://developer.android.com/develop/background-work/background-tasks/persistent/getting-started/define-work) | Android 管理有网络约束的周期工作，跨应用重启调度 | 调研参考。当前 APK 直接使用系统 JobScheduler 与 AlarmManager，分别安排采集和每日提醒 |

APK 使用的 SDK 是 Chaquopy 17.2.0，Python 解释器为 3.11.17，Gradle Wrapper 固定 8.9 并设置发行包的 SHA-256。[Chaquopy 打包说明](https://chaquo.com/chaquopy/doc/current/android.html)

## 发布协议

本项目尚未指定面向公众的代码许可证，发布前由权利人选择。手机 ZIP 随附 tzdata 2026.6，完整保留官方 wheel 的文件、版权声明和 Apache 2.0 全文，首次启动即可识别 IANA 时区。复现打包可从 PyPI 下载该版本的通用 wheel，运行 `python package_termux.py <wheel路径>`；脚本验证 SHA-256 后写入 `dist/ai-radar-termux.zip`。本次 APK 随包附带 Chaquopy、CPython、证书数据、时区和相关原生库的许可说明。更新运行时或新增库时，应重新核对实际分发的版本和适用的 NOTICE。[tzdata 发行文件](https://pypi.org/project/tzdata/2026.6/#files) · [Chaquopy 许可](https://chaquo.com/chaquopy/license/) · [CPython 许可](https://docs.python.org/3/license.html)

Qmsg 是第三方托管服务，调用受其使用协议、配额和内容规则约束。腾讯官方机器人文档注明主动推送自 2025 年 4 月 21 日停止提供。热榜快照项目的 MIT 许可证覆盖其软件，平台内容、历史样本及第三方服务分别受各自条款约束。手机包中的雷达文件按白名单选择，用户配置和采样历史只保存在本地。[Qmsg 服务协议](https://qmsg.zendee.cn/docs) · [腾讯机器人发送说明](https://github.com/tencent-connect/bot-docs/blob/main/docs/develop/api-v2/server-inter/message/send-receive/send.md) · [热榜快照项目许可](https://github.com/solarhell/hot-search-crawler/blob/main/LICENSE)
