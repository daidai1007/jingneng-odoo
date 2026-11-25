# Docker 开发与测试

独立项目：`jingneng-sales-dev`。默认地址：`http://127.0.0.1:8090`。
数据库：`jn_sales_dev`。独立网络：`10.239.71.0/28`。
两个独立数据卷均以该项目名开头。现有 8069、8079 环境保持独立。

在 PowerShell 中进入仓库后执行：

```powershell
./scripts/jingneng.ps1 init
./scripts/jingneng.ps1 init-db
./scripts/jingneng.ps1 up
./scripts/jingneng.ps1 check
```

本地配置与随机密码保存在被 Git 忽略的 `.env`、`jingneng/local/`。
账号为 `admin`，密码查看本机 `jingneng/local/development.json`。
`init` 拒绝覆盖已有配置，`init-db` 拒绝覆盖已有库。

如果本机已有同版本兼容镜像，可在初始化时使用 `-Image` 指定；
例如本次验证复用了本机已有的 `nodo-odoo:20.0-20261112-p0` 镜像作为运行环境，
Odoo 实际源码仍来自本仓库恢复后的上游源码，不加载 NODO 的 addons。
默认镜像为 `odoo:20.0-20261112`，依赖版本应固定后再交付。

## 安装、升级和测试

```powershell
./scripts/jingneng.ps1 install -Module jn_sale_ui
./scripts/jingneng.ps1 update -Module jn_sale_ui
./scripts/jingneng.ps1 test -Module jn_sale_catalog
./scripts/jingneng.ps1 test -Module jn_sale_cabinet
./scripts/jingneng.ps1 test -Module jn_sale_ui
```

测试命令使用新建的 `jn_sales_test_*` 数据库，不使用业务数据库；测试结束保留库供核对。
停止本项目使用 `./scripts/jingneng.ps1 stop`。不要使用 Docker 全局清理命令。

## 原报价与识图依赖

原报价服务凭据不放入仓库。容器适配器通过 `JN_QUOTE_CLIENT_CONFIG` 读取只读私有文件。
计价还需原软件规则源码的只读挂载，以及 `sale.drawing_recognition.client` 等本库参数。
服务返回校验、分项折扣和成本快照继续沿用原逻辑，连接未配置时保留当前金额并明确报错。
只读挂载示例见 `config/compose.integrations.example.yaml`；不要将真实配置文件提交到 Git。
挂载后把本测试库的 `sale.drawing_recognition.client` 指向 `/mnt/quote-rules`，
先核对默认参数和目录读取，再进行实际计价联调。

Windows 的 OCR、Qt DLL、ODA 转换器与 Windows 路径不能直接放进 Linux 容器运行。
这部分需要 Windows 工作服务或 Linux 兼容组件的适配；仅安装销售模块不代表 OCR 已完成跨平台联调。
原生版继续保留原识图运行环境。测试环境默认关闭定时任务，也不配置真实外发邮箱。
