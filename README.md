# 正方抢课助手（haue-grab）

一个适配新版正方教务系统（`jwglxt`）的自动抢课工具，**自带本地网页界面**，一键填写学校、教务入口、账号和目标课程，支持查询可选课程、定点开抢和实时日志。

- 只用 **Python 标准库**，不需要 `pip install`，也没有任何第三方依赖
- 默认内置**河南工程学院**教务入口，其他学校可在网页里选择“自定义”并填写自己的入口
- 数据全部保存在本机（`config.json` / `session.cookies`），不会上传到任何服务器

> ⚠️ **合规提醒**：本工具仅用于个人学习与自己的账号选课辅助。用脚本抢课是否被允许，以所在学校的选课规定为准；可能违反选课规则或导致账号受限，请自行判断并承担风险。请合理设置轮询间隔，不要对教务系统造成压力。

## 致谢

思路参考了 [@xubin97 的 Python-skill 抢课脚本](https://github.com/xubin97/Python-skill)（使用 splinter 操作页面、Twilio 发短信）。本项目为适配新版正方教务系统完全重写，只使用 Python 标准库、去掉短信功能并新增本地网页界面，未引入原项目的第三方依赖或代码。

## 功能特性

- **本地网页界面**：学校下拉预设、入口地址、学号密码、开抢时间、目标课程都能在页面填写，无需手改 JSON
- **查询可选课程**：输入课程名/教师关键字即可列出教学班（教师、时间、地点、余量），支持一键“填为目标”
- **自动登录**：自动从登录页提取 RSA 公钥并加密密码；首次登录后保存 Cookie，下次可免登录
- **自动探测选课轮次**：自动获取 `xkkz_id`、`xkxnm`、`xkxqm` 等参数，也支持手动填写
- **开放即抢**：持续检查选课页，一旦检测到选课阶段开放立即查询课程并提交，即使早于 `start_at`；`start_at` 只决定空闲时的检查频率
- **卡顿应对**：多入口自动切换、登录/提交失败自动重试、超时后继续轮询
- **两种使用方式**：网页界面（推荐）与命令行，共用同一套抢课逻辑

## 目录结构

```
haue-grab/
├─ haue_grab.py          # 主程序：抢课引擎 + 命令行入口
├─ web_ui.py             # 本地网页服务（http.server，ThreadingHTTPServer）
├─ web/
│  └─ index.html         # 单页前端（内联 CSS/JS，无外链资源）
├─ config.example.json   # 配置模板
├─ run_web.bat           # Windows：双击启动网页界面
├─ run.bat               # Windows：命令行运行（也可用于计划任务）
├─ .gitignore
├─ LICENSE
└─ README.md
```

## 环境要求

- **Python 3.8 及以上**（Windows 安装时记得勾选 `Add python.exe to PATH`）
- 无需安装任何 pip 包
- 浏览器：Chrome / Edge / Firefox 等现代浏览器

## 快速开始（网页界面，推荐）

1. 安装 Python 3.8+，或在已有 Python 的环境（如 DeepSeek Harness 内置 Python）中直接使用。
2. 下载 / 克隆本仓库，进入 `haue-grab` 目录。
3. 启动网页服务：
   - Windows：双击 `run_web.bat`
   - 或者命令行：`python haue_grab.py --web`
4. 浏览器会自动打开 <http://127.0.0.1:8765>（没自动打开就手动访问这个地址）。
5. 在页面上按顺序填写：
   1. **学校与账号**：选择学校（选“河南工程学院”会自动填入内置入口；其他学校选“自定义”并手动填教务入口 URL），填写学号、密码；
   2. **抢课策略**：选填开抢时间（仅作等待节奏参考）、轮询间隔、超时等，一般保持默认即可；选课一开放就会立即开抢，无需卡点；
   3. **目标课程**：填写课程名或课程号，可加教师、星期、节次缩小匹配范围；
   4. **查询可选课程**：输入关键词点“查询”，在结果里点“填为目标”即可加入目标列表；
   5. 点击 **保存配置**，再点击 **开始抢课**，下方实时查看运行日志；需要停止时点“停止”。
6. 抢课期间请保持启动网页服务的命令行窗口开启。配置保存在本目录的 `config.json`，登录状态保存在 `session.cookies`。

> 网页服务只监听 `127.0.0.1`（本机回环地址），局域网内其他设备访问不到；端口从 8765 起自动尝试到 8784。

## 命令行用法

先在网页保存过配置，或把 `config.example.json` 复制为 `config.json` 并填写：

```bash
# 查询有哪些课（只列课程与教学班，不提交选课）
python haue_grab.py --list --keyword 网络

# 按 config.json 中的目标从头抢课
python haue_grab.py

# 临时指定单个目标
python haue_grab.py --keyword 网络 --teacher 张

# 启动网页界面
python haue_grab.py --web --port 8765
python haue_grab.py --web --no-browser

# 查看所有参数
python haue_grab.py --help
```

Windows 下 `run.bat --list --keyword 网络` 等价于自动寻找 Python 后执行命令。

## 配置字段说明

网页界面保存的 `config.json` 等价于下面的结构，字段含义如下：

| 字段 | 说明 | 默认 / 示例 |
|---|---|---|
| `school` | 学校预设 id（`haue` = 河南工程学院，`custom` = 自定义） | `haue` |
| `base_urls` | 教务系统入口列表，多个会自动尝试切换 | `http://106.system.haue.edu.cn/jwglxt` 等 |
| `username` | 学号 | — |
| `password` | 教务密码（**仅明文保存在本机**） | — |
| `rsa_mode` | 密码加密方式：`pkcs1`（默认，RSA/PKCS#1 v1.5）或 `raw`（明文 Base64，部分老版本） | `pkcs1` |
| `kklxdm` | 教学班类型代码 | `10` |
| `xkkz_id` | 选课轮次 id；留空自动获取，也可手动指定 | 空 |
| `xkxnm` / `xkxqm` | 学年码 / 学期码；留空自动探测 | 空 |
| `start_at` | 计划开抢时间 `YYYY-MM-DD HH:MM:SS`；也可以只写 `HH:MM:SS` 表示最近一次该时刻；用于空闲时调整检查频率，**选课阶段一开放会立即开抢，不受此时间限制**；留空 = 立即开抢 | 空 |
| `early_submit_seconds` | 旧版提前提交秒数；已只保留配置兼容，不再延迟提交 | `5` |
| `interval` | 开抢后的提交轮询间隔（秒） | `0.8` |
| `timeout` | 单次 HTTP 请求超时（秒） | `8` |
| `slow_interval` | 距离 `start_at` 超过 2 小时时检查选课页的间隔（秒） | `300` |
| `targets` | 目标课程列表，见下 | — |

`targets` 每一项：

| 字段 | 说明 |
|---|---|
| `kcmc` | 课程名关键字（与 `kch` 至少填一项） |
| `kch` | 课程号（可选） |
| `teacher` | 教师姓名关键字（可留空 = 任意老师） |
| `weekday` | 星期，如 `周五` / `星期五`（留空 = 不限） |
| `periods` | 节次，如 `1-2`（留空 = 不限） |
| `time` | 也可以用一个字段写 `周五 1-2`，替代 `weekday` + `periods` |

## 定点抢课（应对开抢前系统卡顿）

开抢前教务系统经常很卡，这几个字段专门用来扛高峰：

1. **先用 Cookie 免登录**：优先读取 `session.cookies`，失效再自动登录；登录失败（网络/高峰卡顿）会自动重试，不会退出。
2. **发现开放立即抢**：持续检查选课页，一旦 `xkkz_id` 出现（选课阶段开放）立即查询目标课程的教学班并提交，即使早于 `start_at`；未开放时按间隔检查（距开抢 >2 小时每 `slow_interval` 秒，>1 小时每 15 秒，1 小时内每 2 秒，到点后每 1 秒），保持登录。
3. **开放后提交**：查到目标课程的教学班（教师/时间/余量）后立即提交；限流/网络错误继续重试；成功后蜂鸣提示并停止该目标。
4. **提前开抢提醒**：抢课可能提前开放，不要只等 `start_at`；脚本检测到选课轮次一出现就会立刻开抢。

建议：提前 30–60 分钟启动脚本或网页任务，让程序提前登录、缓存 Cookie 并高频等待；笔记本请插电并保持联网。

## Windows 计划任务（可选）

如果希望电脑在开抢前自动启动：

1. 打开“任务计划程序” → 创建基本任务；
2. 触发器：开抢前约 55 分钟，一次性；
3. 操作：启动程序，程序填 `run.bat` 的完整路径，起始于填 `haue-grab` 文件夹路径；
4. 注意：**需要电脑开机、插电，登录用户未注销/未睡眠（锁屏可以），并已连接能访问教务系统的网络**；只靠普通计划任务，睡眠或未登录状态可能不会执行。

对应命令行示例（路径请自行替换）：

```bat
schtasks /Create /TN "HAUE-Grab" /SC ONCE /ST 17:05 /SD 2026-12-28 /TR "D:\path\to\haue-grab\run.bat"
schtasks /Delete /TN "HAUE-Grab" /F
```

## 常见问题

- **登录提示密码错误**：先确认浏览器能正常登录；如果学校改过 RSA 填充或版本不同，把 `rsa_mode` 改为 `raw` 试试。
- **没取到 `xkkz_id`**：先确认当前是否处于选课时间；也可以浏览器登录进入“自主选课”，按 F12 → Network 找到 `cxZzxkYzbPartDisplay` 请求，在 Payload 里复制 `xkkz_id` 填到配置里。
- **不在选课时间**：程序会按间隔持续检查，选课阶段开放后自动获取轮次并立即开始（即使早于计划时间），不用重启。
- **有教学班但匹配不到**：看日志里每个教学班的教师与时间，对照 `weekday` / `periods` 是否写对；也可以把 `time` 直接用原始时间文本。
- **所有教务入口都连不上**：确认在校园网内或已连 VPN，以及入口地址是否填对；学校更换域名时在网页里改“教务系统入口”即可。
- **重复提交会不会退课**：成功抢到某门课后会立刻停止对该目标的提交。
- **端口被占用**：网页服务会自动尝试 8765–8784，以启动时打印的地址为准。
- **如何适配其他学校**：在网页/配置里选择“自定义”并填该校 `jwglxt` 入口；若登录方式或接口不同，需要修改 `haue_grab.py` 中对应接口，欢迎 PR。

## 安全与隐私

- 网页服务只绑定 `127.0.0.1`，不对外网/局域网开放。
- 账号密码、Cookie、日志只保存在本机，代码里没有任何上报或遥测逻辑。
- `config.json`、`session.cookies`、`__pycache__/` 等已在 `.gitignore` 中排除，**请不要把个人配置提交到 GitHub**。
- 密码在本地 `config.json` 中以明文保存，这是命令行/定时任务免交互运行的需要；请保管好你的电脑与配置文件。

## 开源协议

本项目基于 MIT License 开源，详见 [LICENSE](LICENSE)。

## 参与贡献

- 欢迎 Issue / Pull Request；
- 新增学校适配时，优先补全 `SCHOOL_PRESETS` 或在 Issue 中提供学校名称、教务入口和登录页/选课接口差异；
- 请保持 **零第三方依赖**（仅 Python 标准库）与网页前端不引用外部 CDN。

## 发布到 GitHub

仓库目录已准备好 `.gitignore` 和 `LICENSE`，但**还没有提交到 GitHub**。在装有 Git 的电脑上执行：

```bash
cd haue-grab
git init
git add .
git status          # 确认 config.json、session.cookies 不在待提交列表里
git commit -m "Initial commit: 正方抢课助手（含本地网页界面）"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

也可以直接在 GitHub 网页上新建仓库，然后用 GitHub Desktop 或网页的 “uploading an existing file” 上传；上传前同样请排除 `config.json` 和 `session.cookies`。
