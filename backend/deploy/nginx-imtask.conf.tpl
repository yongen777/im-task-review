# 将示例域名、证书和管理网段替换为现场值。
# 防火墙应限制直连 9013 与 9020，公网流量由此处终结 HTTPS。
server {
    listen 443 ssl;
    server_name admin.example.com;
    ssl_certificate /etc/nginx/tls/admin.example.com.pem;
    ssl_certificate_key /etc/nginx/tls/admin.example.com.key;

    client_max_body_size 100m;
    # 文档保留网段，替换为实际管理内网或 VPN 网段。
    allow 192.0.2.0/24;
    deny all;

    location / {
        proxy_pass http://127.0.0.1:9013;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}

server {
    listen 443 ssl;
    server_name tasks.example.com;
    ssl_certificate /etc/nginx/tls/tasks.example.com.pem;
    ssl_certificate_key /etc/nginx/tls/tasks.example.com.key;

    client_max_body_size 100m;

    location / {
        proxy_pass http://127.0.0.1:9020;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
