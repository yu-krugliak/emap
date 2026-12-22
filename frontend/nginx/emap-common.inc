# Included by both HTTP and HTTPS server blocks. Keep all security headers at the server level
# and don't add any inside location blocks, otherwise nginx's add_header inheritance wipes them out.
root /usr/share/nginx/html;
index index.html;
server_tokens off;
client_max_body_size 16k;

gzip on;
gzip_types text/css application/javascript application/json application/geo+json image/svg+xml;
gzip_min_length 1024;

# Map tiles load over external https (VITE_TILE_URL), while everything else is same-origin
# (including the /hubs WebSocket). Leaflet needs 'unsafe-inline' styles for marker HTML.
add_header Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'" always;
add_header X-Content-Type-Options "nosniff" always;
add_header X-Frame-Options "DENY" always;
add_header Referrer-Policy "strict-origin-when-cross-origin" always;
add_header Permissions-Policy "geolocation=(), camera=(), microphone=()" always;

set $api_upstream api:8080;

# Overwrite X-Forwarded-For instead of appending so clients can't spoof their IP
# to get around the feedback rate limiter.
proxy_http_version 1.1;
proxy_set_header Host $host;
proxy_set_header X-Forwarded-For $remote_addr;
proxy_set_header X-Forwarded-Proto $scheme;

location /api/ {
    proxy_pass http://$api_upstream;
    proxy_read_timeout 30s;
}

location = /health {
    proxy_pass http://$api_upstream;
    proxy_read_timeout 15s;
}

# SignalR hub: WebSockets with long-polling fallback, keep idle connections open
location /hubs/ {
    proxy_pass http://$api_upstream;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
    proxy_read_timeout 1h;
    proxy_send_timeout 1h;
    proxy_buffering off;
}

# Fingerprinted Vite assets are safe to cache for a year
location /assets/ {
    try_files $uri =404;
    expires 1y;
    access_log off;
}

# SPA fallback: serve index.html uncached so new deploys take effect right away
location / {
    try_files $uri /index.html;
    expires -1;
}
