#!/bin/sh
getent group echobook >/dev/null || groupadd --system echobook
getent passwd echobook >/dev/null || useradd --system --gid echobook --home /var/lib/echobook --shell /usr/sbin/nologin echobook
