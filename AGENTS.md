# OCS 本地题库

Windows 桌面程序从 [main.py](main.py) 启动。先用 `git status --short` 核对已有改动。用户可见行为和升级说明见 [README.md](README.md)。测试使用模拟上游、合成题目和临时目录，避免改写个人配置、日志和数据库。

## 按任务选入口和回归测试

实现位于 [ocs_proxy/](ocs_proxy/)，测试位于 [tests/](tests/)。先跑相关文件，跨模块改动再跑完整回归和资源自检。

| 任务 | 实现入口 | 优先验证 |
| --- | --- | --- |
| 题库导出、切换上游后旧配置失效 | `template.py`、`bridge.py`、`proxy.py` | `test_native_ocs.py`、`test_ocs_flow.py` |
| 题图丢失、编号或选项归属错误 | `question_images.py`、`question_layout.py`、`images.py` | `test_ocs_images.py`、`test_question_layout.py` |
| 选项字母、填空顺序或单框长答案异常 | `questions.py`、`question_layout.py` | `test_completion.py`、`test_ocs_flow.py` |
| 超时、重试、并发合并 | `proxy.py`、`transport.py` | `test_ocs_runtime.py`、`test_retry_concurrency.py`、`test_retry_http.py` |
| 服务商切换、表单与列表 | `settings.py`、`ui.py`、`ui_providers.py` | `test_settings.py`、`test_campus_ui.py`、`test_proxy.py` |
| 逐题报告、历史、退出 | `report.py`、`history.py`、`ui_history.py` | `test_log_archive.py`、`test_local_history_window.py`、`test_exit_preference.py` |
| 用量、价格、刷新后选中项丢失 | `tokens.py`、`usage.py`、`pricing.py`、`ui_usage.py` | `test_usage_capture.py`、`test_pricing_rates.py`、`test_usage_window.py` |

## 跟踪一道题

1. 从 [Handler._forward](ocs_proxy/proxy.py) 区分题库和普通 API。题库进入 `_forward_ocs`。先核对导出模板生成的 `ocs_context` 和图文内容，检查原始编号。中间一张图失败时，后续图片不得向前补位。缺图策略拒绝请求时返回 422，不调用模型。
2. `make_request` 按当前上游协议组装请求。开启合并后，`_ocs_reply` 只复用进行中的调用，配置快照、入口协议、原始请求体和上游请求体都要相同。`_attempts` 只重试 OCS 上游传输，复用请求体与截止时间。不要重复下载图片或因答案格式错误再请求模型。
3. `format_reply` 按原入口协议返回。对照模型原文、规范化结果和模板提取值。填空保留顺序、重复项和单框长文本。明确传入的框数不符时拒绝返回答案，仅与估算值不符时提示核对。若 OCS 已拿到完整答案但编辑器未更新，再检查页面接收框。
4. 每个客户端各留一份报告，用量按实际发出的上游尝试计数。区分上游 HTTP 成功与本地答案校验成功，区分字段缺失与显式零值。

## 改协议或模型参数

- 新协议从 [协议定义](ocs_proxy/__init__.py) 的 `PROTOCOLS`、`CONTENT_FIELDS` 开始。核对 `Provider.endpoint` 和 `Provider.request_info`、`route` 与 `local_url`、模板生成、请求与回复转换、模型参数和用量提取。同步扩充 `test_native_ocs.py` 的 `ROUTES`、`reply`，再验证 `test_ocs_flow.py` 中各入口与上游的组合。
- OCS 只支持非流式。普通 API 跨协议仅接受 Chat 和 Responses 入口，流式转发要求入口和上游协议一致。`model_params.py` 的 `apply_model_params` 对 OCS 和连接测试优先用面板值，对普通 API 只补缺失值。用 `test_model_params.py` 覆盖客户端显式传零的情况。
- 服务只监听 `127.0.0.1`。导出模板仅使用本地令牌。上游密钥和自定义认证头只用于请求指定服务商，不写入模板、日志或报告。不要提交 `settings.dpapi`、真实题目、凭据、个人数据库或导出报告。

## 改界面和持久化

- 编辑、筛选、保存备用项均不改变当前启用项。切换服务商不会启动已停的服务。删除当前项时，持久化成功后才停服。
- 运行中保存走 `App._save` 和 `Proxy.apply(persist=save)`。换端口时先确认能绑定，保存成功后再接收新请求。用端口占用、写入失败、请求处理中切换三个场景验证旧服务和在途配置。
- 后台线程通过 `App.events` 交给 `_drain_events`，或由 Tk 主线程用 `after` 轮询结果。切换服务商、筛选条件或选中项后，旧结果不能覆盖新界面。
- 切换日志目录或保存模式前，先处理已入队的事件。历史库与用量库独立，清空一方不应影响另一方。旧历史库在写入时升级，迁移测试使用临时副本。

## 在仓库根目录验证

使用含 Tk 的 Python 3.12。单文件测试替换 `-p` 后的文件名即可，保留 `-s tests` 以便加载同级测试模块。改请求合并时，完整运行 `test_ocs_runtime.py`，覆盖并发共享、失败后重新请求、配置或载荷不同不合并三种情况。

```powershell
python -B -m unittest discover -s tests -p "test_completion.py" -v
python -B -m unittest discover -s tests -p "test_ocs_runtime.py" -v
python -B -m unittest discover -s tests -v
python -B main.py --self-test
```

检查跳过项。部分图片测试需要 Pillow，脚本集成测试使用 Node.js 24，部分还要读取同级 `../ocsjs` 当前工作区的源码。自检使用空配置。普通启动会读取个人配置并联网更新定价，界面的「测试连接」可能产生费用。

## 打包与发布

1. 在 PowerShell 7 中运行 `.\build.ps1 -TestOnly`，用打包环境执行完整回归和源码自检。首次准备依赖需联网，之后复用 `.build/packages.zip`。
2. 在干净目录从目标提交运行 `.\build.ps1`。它直接生成 `OCS本地题库.exe`，不执行测试。`-SideBySide` 改用 `OCS本地题库-优化版.exe`。两种方式都会替换各自的同名文件。
3. 把待发程序复制到独立发布目录，命名为 `OCS-Local-Question-Bank-Windows-x64.exe`。在该目录验证打包后的资源和退出码。

```powershell
$exe = (Get-Item -LiteralPath '.\OCS-Local-Question-Bank-Windows-x64.exe').FullName
$process = Start-Process -FilePath $exe -ArgumentList '--self-test' -WindowStyle Hidden -Wait -PassThru
if ($process.ExitCode -ne 0) { throw "独立版自检失败，退出码 $($process.ExitCode)" }
Get-FileHash -LiteralPath $exe -Algorithm SHA256
```

4. 按 EXE 文件版本生成 `vyyyy.MM.dd.HHmm` 标签，指向构建所用的提交。核对依赖版本及 `LICENSES.txt`，将最终文件名和摘要写入 `SHA256SUMS.txt`。发布后复核这三份附件与 [README 的固定下载链接](README.md)。将缺少 EXE 的版本设为最新会导致下载链接失效。
