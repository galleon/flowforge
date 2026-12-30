#!/bin/sh
# Exercise the built UI with a local upstream that echoes the address the API sees.
set -eu
for peer in 127.0.0.2 127.0.0.1; do
  docker run --rm -i --network none -e FLOWFORGE_TRUSTED_PROXY="$peer" \
  --entrypoint sh "$1" -se <<'NGINX'
/docker-entrypoint.sh nginx -t
sed -i 's|http://api:8000|http://127.0.0.1:8000|' /etc/nginx/conf.d/default.conf
echo 'server { listen 8000; return 200 "$http_x_forwarded_for"; }' >/etc/nginx/conf.d/echo.conf
nginx
check() {
    actual=$(wget -qO- --header="X-Forwarded-For: 192.0.2.99, $1" "http://127.0.0.1$2")
    test "$actual" = "$3" || { echo "Expected $3, got $actual"; exit 1; }
}
path=/api/chat/demo/conversations/id/transcriptions
if [ "$FLOWFORGE_TRUSTED_PROXY" = 127.0.0.1 ]; then
    # Two visitors behind one trusted proxy retain separate addresses.
    check 192.0.2.10 "$path" 192.0.2.10
    check 192.0.2.11 "$path" 192.0.2.11
    check 192.0.2.11 /api/chat/demo/conversations 192.0.2.11
else
    # Direct requests cannot choose their address.
    check 192.0.2.10 "$path" 127.0.0.1
    # The MCP sign-in reaches the API; its consent page is the app, never framed.
    check 192.0.2.10 /.well-known/oauth-authorization-server 127.0.0.1
    check 192.0.2.10 /oauth/token 127.0.0.1
    for route in /connect /connect/ /CONNECT/; do
        headers=$(wget -qS -O /dev/null "http://127.0.0.1$route" 2>&1)
        echo "$headers" | grep -q "X-Frame-Options: DENY"
        echo "$headers" | grep -q "frame-ancestors 'none'"
    done
    headers=$(wget -qS -O /dev/null http://127.0.0.1/c/example 2>&1)
    if echo "$headers" | grep -q "X-Frame-Options: DENY"; then exit 1; fi
fi
NGINX
done
