#!/bin/env python3
# -*- coding: utf-8 -*-

# Copyright: (c) SmallFlyingPigs Organization. https://github.com/small-flying-pigs
# Copyright: (c) <pigs@dnsjia.com>
# Released under the AGPL-3.0 License.


"""
# @File  : ws_auth.py
# @Author: 往事随风
# @Email: gujiwork@outlook.com
# @Date  : 2021/5/30
# @Desc  :
"""

import os
from urllib.parse import parse_qs

from channels.auth import AuthMiddlewareStack
from channels.db import database_sync_to_async

from apps.account.models import User
from utils.jwt_token import parse_payload

os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"

# Users = get_user_model()


@database_sync_to_async
def get_user(uid=None, username=None):
    try:
        if uid is not None:
            return User.objects.get(id=uid)
        if username:
            return User.objects.get(username=username)
    except User.DoesNotExist:
        return None
    return None


class QueryAuthMiddleware:
    """
    Authenticate WebSocket connections using JWT token in query string.
    """

    def __init__(self, app):
        # Store the ASGI application we were passed
        self.app = app

    async def __call__(self, scope, receive, send):
        raw_qs = scope.get('query_string', b'')
        if isinstance(raw_qs, bytes):
            raw_qs = raw_qs.decode('utf-8', errors='ignore')
        params = parse_qs(raw_qs)
        tokens = params.get('token') or []
        token = tokens[0].strip() if tokens else ''
        if not token:
            await send({'type': 'websocket.close', 'code': 4401})
            return

        result = parse_payload(token)
        if not result.get('status'):
            await send({'type': 'websocket.close', 'code': 4401})
            return

        payload = result.get('data') or {}
        user = await get_user(uid=payload.get('uid'), username=payload.get('username'))
        if user is None or not user.is_active:
            await send({'type': 'websocket.close', 'code': 4401})
            return

        token_tv = payload.get('tv')
        try:
            if token_tv is None or int(token_tv) != int(user.token_version or 1):
                await send({'type': 'websocket.close', 'code': 4401})
                return
        except (TypeError, ValueError):
            await send({'type': 'websocket.close', 'code': 4401})
            return

        scope = dict(scope)
        scope['user'] = user
        return await self.app(scope, receive, send)


TokenAuthMiddlewareStack = lambda inner: QueryAuthMiddleware(AuthMiddlewareStack(inner))
