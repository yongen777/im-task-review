# 安装前创建 imtask 服务账户，并授予 .env 读取及 data 写入权限。
# 自定义日志目录时在 ReadWritePaths 追加该目录并预先授权。
[Unit]
Description=IMTask 定时任务派发服务
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=imtask
Group=imtask
WorkingDirectory=/opt/imtask
EnvironmentFile=/opt/imtask/.env
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStart=/opt/imtask/.venv/bin/python -m app.main
Restart=on-failure
RestartSec=5
TimeoutStopSec=45

# 限制提权、隔离临时目录，并仅放行持久化数据目录写入。
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths=/opt/imtask/data
UMask=0077

[Install]
WantedBy=multi-user.target
