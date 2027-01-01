#!/bin/sh
chown echobook:echobook /var/lib/echobook
systemctl daemon-reload >/dev/null 2>&1 || true
systemctl enable --now echobook-server.service >/dev/null 2>&1 || true
systemctl try-restart echobook-server.service >/dev/null 2>&1 || true
