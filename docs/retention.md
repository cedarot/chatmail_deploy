# Chatmail 账号保留期维护

本项目新部署显式配置 `delete_inactive_users_after = 365`：账号连续 365 天未登录后，才符合未登录账号清理条件。这个设置适用于该部署的所有账号。

账号保留期和邮件保留期是不同的设置。延长账号保留期不会延长邮件正文或大邮件的保存时间，也不会自动恢复已经删除的账号或邮件。

## 新部署

在完整仓库目录中运行安装器。正式域名和 Mock/IP-only 两个入口的默认值均为 365 天：

```sh
sudo ./install.sh --domain chat.example.org --inactive-user-days 365
sudo ./mock_install.sh --ip 192.168.10.20 --inactive-user-days 365
```

也支持 `INACTIVE_USER_DAYS` 环境变量，命令行参数优先。天数必须是 `1..999999999` 的整数，不接受零、负数、小数或前导零。

新生成的配置会覆盖上游模板中的默认值。已有配置包含明确的保留期时，未提供覆盖参数的安装器保留该值；没有这个键时补入默认 365 天。`--no-start` 只准备配置，不启动邮件服务。

现有服务的日常调整使用下面的维护工具，避免重新运行全量安装器。

## 已有部署：审计和更新

在运行 Docker daemon 的 Linux 主机上，以 root 执行。需要 Python 3.9+、Docker CLI 和正常运行的 Chatmail 容器。

```sh
sudo python3 account_retention.py audit
sudo python3 account_retention.py set --days 365
sudo python3 account_retention.py audit
```

容器名不是 `chatmail` 时，把参数放在子命令前：

```sh
sudo python3 account_retention.py --container my-chatmail audit
sudo python3 account_retention.py --container my-chatmail set --days 365
```

工具从实际容器挂载和 `chatmail-expire.service` 的启动命令发现配置位置，兼容宿主机 `config/chatmail.ini` 和旧版根目录 `chatmail.ini` 两种布局。它分别检查：

| 配置视图 | 作用 |
|---|---|
| 宿主机持久文件 | 后续容器启动时使用的安装配置 |
| 容器当前挂载文件 | 运行中容器看到的 `/etc/chatmail/chatmail.ini` |
| 清理任务运行配置 | `chatmail-expire.service` 实际读取的生成配置 |

宿主机上的编辑器或 `sed -i` 可能用新文件替换旧文件，而 Docker 的单文件绑定挂载继续引用旧 inode。即使挂载文件已更新，生成的清理配置也可能仍保留旧值。因此审计和更新必须覆盖这三个视图。

`audit` 只读取配置，输出路径、天数和同步状态。退出码 `0` 表示天数一致，`2` 表示存在差异，`1` 表示检查失败。`0` 不代表值一定为 365，应同时阅读各视图的 `days`。

`set` 的行为：

1. 确认容器位于当前 Linux Docker 主机，找到持久的配置绑定挂载和受支持的清理命令。
2. 清理任务正在运行时拒绝修改，请等该次任务结束后重试。
3. 锁定实际配置文件，把不同视图分别备份到安装目录的 `backups/inactive-retention-*` 下。备份目录权限为 `0700`，备份文件为 `0600`。
4. 仅更新 `[params]` 中的 `delete_inactive_users_after`，原地写入，保留文件 inode、权限、所有权和其他参数。
5. 使用清理命令所属 Python 环境和已安装的 Chatmail 配置解析器，核对实际天数、挂载可见内容和邮件保留设置。
6. 失败时恢复本次已写入的配置。成功后输出 `changed`、`backup` 和各视图的生效值；重复执行相同设置不会新增键或备份。

维护时避免其他进程同时编辑这些配置。工具会检测配置锁、路径替换和容器重启，检测失败时报告错误，不宣称更新成功。对于非本机 Docker daemon、缺失或不支持的清理服务定义，工具明确失败。

这项设置由清理任务在下次运行时读取，维护命令不执行真实清理，不重建或重启邮件容器。只读配置挂载可审计，更新前需要管理员为配置挂载提供写权限。

## 回滚

保留成功更新输出的备份目录。例如：

```sh
sudo python3 account_retention.py rollback \
  --backup /srv/chatmail-relay/backups/inactive-retention-YYYYMMDDTHHMMSSZ-ID
sudo python3 account_retention.py audit
```

回滚要求容器镜像、配置路径及当前文件内容与该备份记录匹配。更新后若已有其他配置编辑，工具拒绝覆盖，应由管理员核对后处理。回滚本身也会备份执行前的配置。

回滚恢复每个视图原来的内容；如果更新前就存在配置差异，回滚后审计可能再次返回 `2`。备份中的配置可能含受限信息，请按服务器备份策略保存，不提交到仓库或工单。

## 排查 `550 5.1.1 User doesn't exist`

先核对完整收件人地址，再进行只读账号查询：

```sh
sudo docker exec chatmail doveadm user user12345@chat.example.org
sudo docker exec chatmail journalctl --since '7 days ago' --no-pager \
  -g 'user12345@chat.example.org' -n 50
sudo python3 account_retention.py audit
```

若同一封邮件的其他收件人投递成功，而这个地址查不到，优先检查该账号是否被删除、从未注册或地址是否错误。清理任务和备份可帮助定位历史状态；没有删除日志时，不应仅凭当前账号缺失断言删除时间。

地址持有人可在原 Delta Chat 客户端中使用原账号重新连接；允许自动注册且符合账号规则时，登录可重新创建缺失账号。管理员也可以从可信备份恢复原认证记录及加密设置，并更新活跃时间，避免马上再次过期。恢复前应确认账号归属和备份版本，避免用旧凭据覆盖已有账号。认证记录恢复不代表历史邮件也已恢复。

已经产生永久退信的邮件通常不再留在待投递队列中。账号恢复后，需要发件人重新发送那些邮件。
